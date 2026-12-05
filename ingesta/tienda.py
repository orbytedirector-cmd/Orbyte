"""
Orbyte Ingesta — buscar música en Tidal y Qobuz y descargarla a la carpeta de entrada.

Usa tus herramientas tal como están configuradas (sesión, calidad máxima y carpeta de destino):
  · Tidal → tidal-dl-ng (sesión en ~/.config/tidal_dl_ng[-dev]/token.json)
  · Qobuz → streamrip «rip» (sesión en ~/.config/streamrip/config.toml)
La búsqueda habla directo con las APIs con esas mismas sesiones (solo lectura). Lo descargado cae en la carpeta de
entrada y sigue el flujo normal de la Bandeja (manual o desatendido, según los Ajustes).

- Tidal no informa la frecuencia exacta en la búsqueda: se pide la de una pista («resolución», sin descargar).
- «Medir master»: baja la misma pista de cada servicio a una carpeta temporal de Ingesta (fuera de la entrada),
  mide LUFS/LRA/pico real y la borra; el resultado queda guardado.
- Descargas: de a una, con pausa entre álbumes; mientras baja, el vigilante no revisa esa carpeta.
"""
import base64
import io
import json
import logging
import os
import random
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import analisis

log = logging.getLogger('ingesta')
UA = 'OrbyteIngesta/1.0'
EXT_AUDIO = ('.flac', '.m4a', '.mp3', '.wav', '.aiff', '.aif', '.dsf', '.dff', '.alac', '.ogg', '.opus')
PAUSA_ENTRE_ALBUMES = (20, 40)          # segundos, al azar: que no parezca una descarga masiva
VERSION_CACHE = 'v2'          # v2: lo medido con la sesión de dispositivo (solo AAC) no sirve


class FalloTienda(Exception):
    pass


# ─────────────────────────── utilidades ───────────────────────────

def _http(url, cabeceras=None, datos=None, timeout=25):
    req = urllib.request.Request(url, data=datos, headers=dict({'User-Agent': UA, 'Accept': 'application/json'},
                                                               **(cabeceras or {})))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _home(*p):
    return os.path.join(os.path.expanduser('~'), *p)


def _entorno(extra=None):
    """PATH con ~/.local/bin (systemd no lo trae) y sin colores ni barras de progreso."""
    env = dict(os.environ)
    env['PATH'] = _home('.local', 'bin') + os.pathsep + env.get('PATH', '/usr/bin:/bin')
    env.update({'TERM': 'dumb', 'NO_COLOR': '1', 'COLUMNS': '160', 'PYTHONUNBUFFERED': '1'})
    env.update(extra or {})
    return env


def herramienta(nombre):
    for c in (shutil.which(nombre), _home('.local', 'bin', nombre)):
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|\r')


def _norm(s):
    return analisis._norm(s or '')


def _con_version(titulo, version):
    """«Rock in Rio (Live) [2015 Remaster]» + «Live; 2015 Remaster» → sin repetir lo que el título ya dice."""
    partes = [p.strip() for p in re.split(r'[;,/]', version or '') if p.strip()]
    nuevas = [p for p in partes if _norm(p) not in _norm(titulo)]
    return f'{titulo} ({"; ".join(nuevas)})' if nuevas else titulo


def _audios(carpeta):
    out = []
    for raiz, _d, archivos in os.walk(carpeta):
        out += [os.path.join(raiz, a) for a in archivos
                if a.lower().endswith(EXT_AUDIO) and not a.startswith('._')]
    return out


PKCE_TIDAL = os.path.join(os.path.expanduser('~'), '.config', 'orbyte', 'tidal_pkce.json')
QOBUZ_ORBYTE = os.path.join(os.path.expanduser('~'), '.config', 'orbyte', 'qobuz.json')
SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tools', 'metadata')
CODECS_CON_PERDIDA = ('aac', 'mp3', 'opus', 'vorbis', 'eac3', 'ac3', 'mp2', 'wmav1', 'wmav2')


def python_tidal():
    """El Python de tidal-dl-ng (primera línea de su ejecutable): es el que tiene tidalapi."""
    exe = herramienta('tidal-dl-ng')
    if exe:
        try:
            with open(exe, encoding='utf-8', errors='replace') as f:
                linea = f.readline().strip()
            if linea.startswith('#!'):
                partes = linea[2:].split()
                return partes[1] if partes and os.path.basename(partes[0]) == 'env' and len(partes) > 1 else partes[0]
        except (OSError, IndexError):
            pass
    return 'python3'


def preparar_tidal(album_id=None, pistas=None):
    """
    Antes de bajar de Tidal:
      · deja en el token.json de tidal-dl-ng la sesión PKCE recién renovada (tools/metadata/tidal_pkce.py): la de
        «tidal-dl-ng login» (código de dispositivo) Tidal la limita a AAC 320
      · saca del historial de tidal-dl-ng las pistas de ese álbum, para que no las salte si ya se bajaron antes
    Devuelve cuántas pistas sacó del historial.
    """
    try:
        r = subprocess.run([python_tidal(), os.path.join(SCRIPTS, 'tidal_pkce.py'), 'renovar'], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=60, env=_entorno())
        d = json.loads((r.stdout or '{}').strip().splitlines()[-1] or '{}')
    except Exception as e:  # noqa: BLE001
        raise FalloTienda(f'Tidal: no se pudo renovar la sesión PKCE ({type(e).__name__})') from e
    if not d.get('ok'):
        err = d.get('error') or 'no se pudo renovar la sesión PKCE'
        raise FalloTienda(f'Tidal: {err}' + ('' if 'Cuentas de tiendas' in err else
                          '. Conéctala en Ajustes → Cuentas de tiendas'))
    olvidar('tidal')                                  # el cliente de búsqueda toma el token nuevo
    if not album_id and not pistas:
        return 0
    if pistas is None:
        pistas = [p['id'] for p in cliente('tidal').pistas(album_id)]
    ruta = os.path.join(dir_tidal() or '', 'downloaded_history.json')
    if not os.path.isfile(ruta):
        return 0
    with open(ruta, encoding='utf-8') as f:
        h = json.load(f)
    tabla = h.get('tracks') if isinstance(h.get('tracks'), dict) else h
    quitar = [k for k in list(tabla) if k in {str(x) for x in pistas}]
    if quitar:
        for k in quitar:
            tabla.pop(k)
        tmp = ruta + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(h, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, ruta)
    return len(quitar)


def codec(ruta):
    try:
        r = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_entries', 'stream=codec_name',
                            '-of', 'csv=p=0', ruta], capture_output=True, text=True, timeout=60)
        return r.stdout.strip().strip(',').lower() or None
    except Exception:  # noqa: BLE001
        return None


# ─────────────────────────── configuración de las herramientas ───────────────────────────

def dir_tidal():
    for n in ('tidal_dl_ng-dev', 'tidal_dl_ng'):
        d = _home('.config', n)
        if os.path.isfile(os.path.join(d, 'settings.json')) or os.path.isfile(os.path.join(d, 'token.json')):
            return d
    return None


def ajustes_tidal():
    d = dir_tidal()
    if not d or not os.path.isfile(os.path.join(d, 'settings.json')):
        return {}
    with open(os.path.join(d, 'settings.json'), encoding='utf-8') as f:
        return json.load(f)


def _toml(ruta):
    with open(ruta, 'rb') as f:
        crudo = f.read()
    try:
        import tomllib
        return tomllib.loads(crudo.decode('utf-8'))
    except ImportError:            # Python < 3.11: lo justo para las claves que se usan
        datos, seccion = {}, None
        for linea in crudo.decode('utf-8').splitlines():
            linea = linea.strip()
            m = re.match(r'^\[([^\]]+)\]$', linea)
            if m:
                seccion = datos.setdefault(m.group(1), {})
                continue
            m = re.match(r'^(\w+)\s*=\s*(.+)$', linea)
            if m and seccion is not None:
                v = m.group(2).strip()
                if v.startswith('"'):
                    v = v.strip('"')
                elif v in ('true', 'false'):
                    v = v == 'true'
                elif re.fullmatch(r'-?\d+', v):
                    v = int(v)
                seccion[m.group(1)] = v
        return datos


def config_rip():
    ruta = _home('.config', 'streamrip', 'config.toml')
    return _toml(ruta) if os.path.isfile(ruta) else {}


def carpeta_destino(servicio):
    """Carpeta (dentro de la entrada) donde la herramienta deja los álbumes."""
    if servicio == 'tidal':
        aj = ajustes_tidal()
        base = aj.get('download_base_path') or _home('download')
        primero = (aj.get('format_album') or 'Albums/').split('/')[0]
        return os.path.join(os.path.expanduser(base), primero if '{' not in primero else '')
    return os.path.expanduser((config_rip().get('downloads') or {}).get('folder') or _home('StreamripDownloads'))


# ─────────────────────────── Qobuz ───────────────────────────

def cuenta_qobuz():
    """La cuenta de Qobuz guardada desde Ajustes ({'modo': 'correo'|'token', 'usuario', 'secreto'}) o None."""
    try:
        with open(QOBUZ_ORBYTE, encoding='utf-8') as f:
            d = json.load(f)
        return d if d.get('secreto') else None
    except (OSError, ValueError):
        return None


def _info_qobuz(u):
    """Cuenta, país y plan de la respuesta de user/login (sin tokens)."""
    u = u or {}
    cred = u.get('credential') or {}
    return {'email': u.get('email') or u.get('login'), 'pais': u.get('country_code') or u.get('country'),
            'plan': (cred.get('parameters') or {}).get('short_label') or cred.get('label') or cred.get('description')}


class Qobuz:
    BASE = 'https://www.qobuz.com/api.json/0.2/'

    def __init__(self):
        cfg = config_rip()
        q = dict(cfg.get('qobuz') or {})
        # 05-12-2026: la cuenta guardada desde Ajustes → Cuentas de tiendas (solo para buscar y comparar versiones)
        # manda sobre la de streamrip; el app_id sigue saliendo de streamrip.
        propia = cuenta_qobuz()
        if propia:
            q.update(email_or_userid=propia.get('usuario') or '', password_or_token=propia.get('secreto') or '',
                     use_auth_token=propia.get('modo') == 'token')
        if not q.get('app_id'):
            raise FalloTienda('Qobuz: falta el app_id en ~/.config/streamrip/config.toml '
                              '(ejecuta «rip search qobuz album prueba» una vez para que streamrip lo traiga)')
        if not q.get('password_or_token'):
            raise FalloTienda('Qobuz: no hay cuenta; guárdala en Ajustes → Cuentas de tiendas')
        self.app_id = str(q['app_id'])
        self.info = {}
        if q.get('use_auth_token'):
            self.token = self._canjear(str(q.get('email_or_userid') or ''), q['password_or_token'])
        else:
            try:
                d = self._get('user/login', token=False, email=q.get('email_or_userid'),
                              password=q['password_or_token'])
            except FalloTienda as e:
                raise FalloTienda('Qobuz rechazó el correo y la contraseña (desde abril de 2026 suele aceptar solo '
                                  'el token de la sesión web): prueba con «Token» en Ajustes → Cuentas de tiendas') from e
            self.token = d['user_auth_token']
            self.info = _info_qobuz(d.get('user'))

    _sesiones = {}                 # (app_id, token de la web) → (token de sesión, hora, cuenta): el canje dura 30 min

    def _canjear(self, user_id, token_web):
        """Como streamrip: el token de la sesión web (play.qobuz.com → localuser) se canjea en user/login por el
        token de sesión de la API; mandarlo tal cual a catalog/search da 401 (Niko, 28-11-2026). Si el canje no
        responde, se usa el de la web."""
        clave = (self.app_id, token_web)
        guardado = Qobuz._sesiones.get(clave)
        if guardado and time.time() - guardado[1] < 1800:
            self.info = guardado[2]
            return guardado[0]
        try:
            d = self._get('user/login', token=False, user_id=user_id, user_auth_token=token_web)
            sesion = d.get('user_auth_token') or token_web
            self.info = _info_qobuz(d.get('user'))
        except Exception as e:  # noqa: BLE001 - sin canje se prueba con el token de la web
            log.warning('Qobuz: el canje del token en user/login falló (%s); se usa el de la web', type(e).__name__)
            sesion = token_web
        Qobuz._sesiones = {clave: (sesion, time.time(), self.info)}
        return sesion

    def _get(self, ep, token=True, **params):
        params['app_id'] = self.app_id
        cab = {'X-App-Id': self.app_id}
        if token:
            cab['X-User-Auth-Token'] = self.token
        try:
            return _http(self.BASE + ep + '?' + urllib.parse.urlencode(params), cab)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                try:
                    cuerpo = e.read().decode(errors='replace')[:200]
                except Exception:  # noqa: BLE001
                    cuerpo = ''
                log.warning('Qobuz %s → HTTP %s %s', ep, e.code, cuerpo)
                Qobuz._sesiones = {}
                # Qobuz ya no acepta correo y contraseña (abril de 2026): solo el token de la sesión web, que vence
                raise FalloTienda('Qobuz rechazó la sesión (el token venció o los datos no son válidos): '
                                  'actualízala en Ajustes → Cuentas de tiendas') from e
            raise

    @staticmethod
    def _tipo(a):
        rt = (a.get('release_type') or a.get('product_type') or '').lower()
        titulo = (a.get('title') or '') + ' ' + (a.get('version') or '')
        if 'live' in rt or re.search(r'\blive\b|en vivo|en directo', titulo, re.I):
            return 'en_vivo'
        if 'compil' in rt or 'best of' in titulo.lower() or 'greatest hits' in titulo.lower():
            return 'recopilatorio'
        if 'single' in rt or rt in ('ep', 'epmini', 'epsingle') or (a.get('tracks_count') or 9) <= 4:
            return 'ep'
        return 'album'

    def _album(self, a):
        sr = a.get('maximum_sampling_rate')
        titulo = a.get('title') or ''
        titulo = _con_version(titulo, a.get('version'))
        img = a.get('image') or {}
        return {'servicio': 'qobuz', 'id': str(a['id']), 'titulo': titulo,
                'artista': (a.get('artist') or {}).get('name') or '',
                'anio': (a.get('release_date_original') or '')[:4] or None,
                'n_pistas': a.get('tracks_count'), 'duracion': a.get('duration'),
                'bits': a.get('maximum_bit_depth'), 'sr': int(round(float(sr) * 1000)) if sr else None,
                'upc': a.get('upc'), 'sello': (a.get('label') or {}).get('name'),
                'portada': img.get('small') or img.get('thumbnail'), 'tipo': self._tipo(a),
                'explicito': bool(a.get('parental_warning')), 'url': f'https://open.qobuz.com/album/{a["id"]}',
                'disponible': a.get('streamable', True) is not False, 'resolucion_exacta': True}

    def buscar_albumes(self, q, limite=30):
        d = self._get('catalog/search', query=q, type='albums', limit=limite)
        return [self._album(a) for a in (d.get('albums') or {}).get('items', [])]

    def buscar_artista(self, q):
        d = self._get('catalog/search', query=q, type='artists', limit=5)
        artistas = (d.get('artists') or {}).get('items', [])
        if not artistas:
            return None, []
        art = max(artistas, key=lambda a: (_norm(a.get('name')) == _norm(q), a.get('albums_count') or 0))
        d = self._get('artist/get', artist_id=art['id'], extra='albums', limit=500)
        return art.get('name'), [self._album(a) for a in (d.get('albums') or {}).get('items', [])]

    def calidad_real(self, album_id):
        """Lo que esta sesión recibe de verdad (no lo que dice el catálogo): 'HI_RES_LOSSLESS'|'LOSSLESS'|'HIGH'…"""
        if getattr(self, '_calidad_real', None) is None:
            pistas = self._get(f'albums/{album_id}/tracks', limit=1).get('items', [])
            if not pistas:
                return None
            p = self._get(f'tracks/{pistas[0]["id"]}/playbackinfopostpaywall', audioquality='LOSSLESS',
                          playbackmode='STREAM', assetpresentation='FULL')
            self._calidad_real = p.get('audioQuality') or ''
        return self._calidad_real

    def pistas(self, album_id):
        d = self._get('album/get', album_id=album_id)
        return [{'id': str(t['id']), 'titulo': t.get('title') or '', 'numero': t.get('track_number'),
                 'disco': t.get('media_number') or 1, 'duracion': t.get('duration')}
                for t in (d.get('tracks') or {}).get('items', [])]


# ─────────────────────────── Tidal ───────────────────────────

class Tidal:
    API = 'https://api.tidal.com/v1/'

    def __init__(self):
        self.dir = dir_tidal()
        if not self.dir or not os.path.isfile(os.path.join(self.dir, 'token.json')):
            if not os.path.isfile(PKCE_TIDAL):
                raise FalloTienda('Tidal: no hay sesión; conéctala en Ajustes → Cuentas de tiendas')
            self.token, self.pais = None, None          # solo la sesión de Ajustes: se pide el token vigente
            self._refrescar()
            return
        self._leer_token()
        self.pais = None

    def _leer_token(self):
        with open(os.path.join(self.dir, 'token.json'), encoding='utf-8') as f:
            t = json.load(f)
        self.token = t.get('access_token') or (t.get('session') or {}).get('access_token')
        if not self.token:
            raise FalloTienda('Tidal: la sesión guardada no es válida; vuelve a conectarla en Ajustes → Cuentas de tiendas')

    def _refrescar(self):
        """Token vigente con la lógica de tidal-dl-ng (tools/metadata/tidal_sesion.py): el de token.json puede
        estar vencido aunque tidal-dl-ng diga que la sesión está bien (renueva solo en memoria)."""
        py = python_tidal()
        script = os.path.join(SCRIPTS, 'tidal_sesion.py')
        try:
            r = subprocess.run([py, script, os.path.join(self.dir, 'token.json') if self.dir else ''], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=45, env=_entorno())
            d = json.loads((r.stdout or '{}').strip().splitlines()[-1] or '{}')
        except Exception as e:  # noqa: BLE001
            raise FalloTienda(f'Tidal: no se pudo renovar la sesión ({type(e).__name__})') from e
        if not d.get('access_token'):
            raise FalloTienda('La sesión de Tidal expiró: vuelve a conectarla en Ajustes → Cuentas de tiendas '
                              f'({d.get("error") or "sin respuesta"})')
        self.token = d['access_token']
        self.pais = d.get('country_code') or self.pais

    def _get(self, ep, reintento=True, **params):
        if ep != 'sessions':
            params.setdefault('countryCode', self._pais())
        url = (ep if ep.startswith('http') else self.API + ep) + ('?' + urllib.parse.urlencode(params) if params else '')
        try:
            return _http(url, {'Authorization': f'Bearer {self.token}'})
        except urllib.error.HTTPError as e:
            if e.code == 401 and reintento:
                self._refrescar()
                return self._get(ep, reintento=False, **params)
            if e.code in (401, 403):
                raise FalloTienda('Tidal rechazó la sesión: vuelve a conectarla en Ajustes → Cuentas de tiendas') from e
            raise

    def _pais(self):
        if not self.pais:
            self.pais = self._get('sessions').get('countryCode') or 'US'
        return self.pais

    @staticmethod
    def _tipo(a):
        t = (a.get('type') or '').upper()
        titulo = (a.get('title') or '') + ' ' + (a.get('version') or '')
        if re.search(r'\blive\b|en vivo|en directo', titulo, re.I):
            return 'en_vivo'
        if t in ('EP', 'SINGLE'):
            return 'ep'
        if t == 'COMPILATION' or 'greatest hits' in titulo.lower() or 'best of' in titulo.lower():
            return 'recopilatorio'
        return 'album'

    def _album(self, a):
        tags = (a.get('mediaMetadata') or {}).get('tags') or []
        hires = 'HIRES_LOSSLESS' in tags or a.get('audioQuality') == 'HI_RES_LOSSLESS'
        lossless = hires or 'LOSSLESS' in tags or a.get('audioQuality') in ('LOSSLESS', 'HI_RES')
        # Tidal todavía marca algunos álbumes como MQA («HI_RES» antiguo o etiqueta MQA); se informa aparte
        mqa = 'MQA' in tags or a.get('audioQuality') == 'HI_RES'
        titulo = a.get('title') or ''
        titulo = _con_version(titulo, a.get('version'))
        cover = a.get('cover')
        artista = (a.get('artist') or {}).get('name') or ', '.join(x.get('name', '') for x in a.get('artists') or [])
        return {'servicio': 'tidal', 'id': str(a['id']), 'titulo': titulo, 'artista': artista,
                'anio': (a.get('releaseDate') or '')[:4] or None, 'n_pistas': a.get('numberOfTracks'),
                'duracion': a.get('duration'),
                # sin Hi-Res, Tidal entrega 16/44.1; con Hi-Res, la frecuencia se averigua aparte (resolucion())
                'bits': None if hires else (16 if lossless else None), 'sr': None if hires else (44100 if lossless else None),
                'hires': hires, 'lossless': lossless, 'mqa': mqa, 'upc': a.get('upc'), 'sello': a.get('copyright'),
                'portada': f'https://resources.tidal.com/images/{cover.replace("-", "/")}/320x320.jpg' if cover else None,
                'tipo': self._tipo(a), 'explicito': bool(a.get('explicit')),
                'popularidad': a.get('popularity'),
                'url': f'https://tidal.com/browse/album/{a["id"]}',
                # solo Dolby Atmos (sin versión estéreo sin pérdida): no se ofrece
                'disponible': a.get('streamReady', True) is not False and not (tags and set(tags) <= {'DOLBY_ATMOS'}),
                'resolucion_exacta': not hires}

    def buscar_albumes(self, q, limite=30):
        d = self._get('search', query=q, types='ALBUMS', limit=limite)
        return [self._album(a) for a in (d.get('albums') or {}).get('items', [])]

    @staticmethod
    def _pista(t):
        """Una pista suelta de Tidal (búsqueda por pista de Reparar, 13-11-2026), con su álbum de origen."""
        tags = (t.get('mediaMetadata') or {}).get('tags') or []
        al = t.get('album') or {}
        cover = al.get('cover')
        hires = 'HIRES_LOSSLESS' in tags or t.get('audioQuality') == 'HI_RES_LOSSLESS'
        return {'id': str(t['id']), 'titulo': _con_version(t.get('title') or '', t.get('version')),
                'artista': (t.get('artist') or {}).get('name') or ', '.join(x.get('name', '') for x in t.get('artists') or []),
                'album': al.get('title') or '', 'album_id': str(al.get('id') or ''), 'numero': t.get('trackNumber'),
                'disco': t.get('volumeNumber') or 1, 'duracion': t.get('duration'), 'isrc': t.get('isrc'),
                'hires': hires, 'mqa': 'MQA' in tags or t.get('audioQuality') == 'HI_RES',
                'lossless': hires or 'LOSSLESS' in tags or t.get('audioQuality') in ('LOSSLESS', 'HI_RES'),
                'disponible': t.get('streamReady', True) is not False and not (tags and set(tags) <= {'DOLBY_ATMOS'}),
                'portada': f'https://resources.tidal.com/images/{cover.replace("-", "/")}/160x160.jpg' if cover else None,
                'url': f'https://tidal.com/browse/track/{t["id"]}'}

    def buscar_pistas(self, q, limite=25):
        d = self._get('search', query=q, types='TRACKS', limit=limite)
        return [self._pista(t) for t in (d.get('tracks') or {}).get('items', [])]

    def pista(self, pista_id):
        return self._pista(self._get(f'tracks/{pista_id}'))

    # ── por código: catálogo v2 (openapi.tidal.com), con la misma sesión; si no responde, la búsqueda v1 ──
    OPENAPI = 'https://openapi.tidal.com/v2/'

    def _get_v2(self, ep, **params):
        params.setdefault('countryCode', self._pais())
        url = self.OPENAPI + ep + '?' + urllib.parse.urlencode(params)
        try:
            return _http(url, {'Authorization': f'Bearer {self.token}', 'Accept': 'application/vnd.api+json'})
        except urllib.error.HTTPError as e:
            if e.code == 401:
                self._refrescar()
                return _http(url, {'Authorization': f'Bearer {self.token}', 'Accept': 'application/vnd.api+json'})
            raise

    @staticmethod
    def _variantes_upc(upc):
        d = re.sub(r'\D', '', str(upc or ''))
        if not d:
            return []
        base = d.lstrip('0') or '0'
        return list(dict.fromkeys([d] + [base.zfill(n) for n in (12, 13, 14) if len(base) <= n]))

    def albumes_por_upc(self, upc):
        """Ediciones de Tidal con ese código de barras (UPC/EAN, con o sin ceros a la izquierda)."""
        ids = []
        for v in self._variantes_upc(upc):
            try:
                d = self._get_v2('albums', **{'filter[barcodeId]': v})
            except (urllib.error.HTTPError, urllib.error.URLError, ValueError):
                continue
            ids += [str(x['id']) for x in d.get('data') or [] if str(x.get('id')) not in ids]
            if ids:
                break
        out = []
        for i in ids[:6]:
            try:
                out.append(self._album(self._get(f'albums/{i}')))
            except urllib.error.HTTPError:
                continue
        if not out:                                      # sin catálogo v2: la búsqueda v1, solo los del mismo código
            base = re.sub(r'\D', '', str(upc or '')).lstrip('0')
            try:
                out = [v for v in self.buscar_albumes(base, limite=20)
                       if re.sub(r'\D', '', str(v.get('upc') or '')).lstrip('0') == base]
            except urllib.error.HTTPError:
                pass
        return out

    def pistas_por_isrc(self, isrc):
        """[(id de pista, álbum)] de Tidal con ese ISRC (la misma grabación; puede estar en varias ediciones)."""
        isrc = re.sub(r'[^A-Za-z0-9]', '', str(isrc or '')).upper()
        if len(isrc) != 12:
            return []
        ids = []
        try:
            d = self._get_v2('tracks', **{'filter[isrc]': isrc})
            ids = [str(x['id']) for x in d.get('data') or []]
        except (urllib.error.HTTPError, urllib.error.URLError, ValueError):
            pass
        if not ids:                                      # la búsqueda v1 también encuentra por ISRC
            try:
                d = self._get('search', query=isrc, types='TRACKS', limit=10)
                ids = [str(t['id']) for t in (d.get('tracks') or {}).get('items', [])
                       if (t.get('isrc') or '').upper() == isrc]
            except urllib.error.HTTPError:
                pass
        out, vistos = [], set()
        for i in ids[:8]:
            try:
                t = self._get(f'tracks/{i}')
                aid = str((t.get('album') or {}).get('id') or '')
                if not aid or aid in vistos:
                    continue
                vistos.add(aid)
                out.append((str(t['id']), self._album(self._get(f'albums/{aid}'))))
            except urllib.error.HTTPError:
                continue
        return out

    def buscar_artista(self, q):
        d = self._get('search', query=q, types='ARTISTS', limit=5)
        artistas = (d.get('artists') or {}).get('items', [])
        if not artistas:
            return None, []
        art = max(artistas, key=lambda a: (_norm(a.get('name')) == _norm(q), a.get('popularity') or 0))
        self.artista_id = art['id']                    # para la popularidad (sus pistas más escuchadas)
        out, vistos = [], set()
        for filtro in (None, 'EPSANDSINGLES', 'COMPILATIONS'):
            params = {'limit': 100}
            if filtro:
                params['filter'] = filtro
            try:
                items = self._get(f'artists/{art["id"]}/albums', **params).get('items', [])
            except urllib.error.HTTPError:
                continue
            for a in items:
                if a['id'] not in vistos:
                    vistos.add(a['id'])
                    out.append(self._album(a))
        return art.get('name'), out

    def pistas(self, album_id):
        d = self._get(f'albums/{album_id}/tracks', limit=200)
        return [{'id': str(t['id']), 'titulo': t.get('title') or '', 'numero': t.get('trackNumber'),
                 'disco': t.get('volumeNumber') or 1, 'duracion': t.get('duration')} for t in d.get('items', [])]

    def resolucion(self, album_id):
        """(bits, frecuencia) que entregaría Tidal, de una pista del álbum — sin descargar nada."""
        pistas = self._get(f'albums/{album_id}/tracks', limit=1).get('items', [])
        if not pistas:
            return None, None
        p = self._get(f'tracks/{pistas[0]["id"]}/playbackinfopostpaywall', audioquality='HI_RES_LOSSLESS',
                      playbackmode='STREAM', assetpresentation='FULL')
        bits, sr = p.get('bitDepth'), p.get('sampleRate')
        if not sr and p.get('manifest'):
            try:
                mpd = base64.b64decode(p['manifest']).decode('utf-8', 'replace')
                m = re.search(r'audioSamplingRate="(\d+)"', mpd)
                sr = int(m.group(1)) if m else None
            except Exception:
                pass
        if not bits:
            bits = 24 if p.get('audioQuality') == 'HI_RES_LOSSLESS' else 16
        return bits, sr


# ─────────────────────────── clientes (una vez por proceso, se rehacen si fallan) ───────────────────────────

_clientes = {}
_lock_clientes = threading.Lock()


def cliente(servicio):
    with _lock_clientes:
        if servicio not in _clientes:
            _clientes[servicio] = (Tidal if servicio == 'tidal' else Qobuz)()
        return _clientes[servicio]


def olvidar(servicio):
    with _lock_clientes:
        _clientes.pop(servicio, None)


def estado():
    out = {}
    for s, exe in (('tidal', 'tidal-dl-ng'), ('qobuz', 'rip')):
        e = {'herramienta': bool(herramienta(exe)), 'destino': carpeta_destino(s)}
        try:
            cliente(s)
            e['sesion'] = True
        except Exception as ex:
            olvidar(s)
            e['sesion'], e['error'] = False, str(ex)
        out[s] = e
    return out


# ─────────────────────────── búsqueda: agrupar versiones y comparar con la biblioteca ───────────────────────────

def _rango(v):
    """Para comparar calidad: lossless primero, luego bits y frecuencia; a igual resolución, la marcada MQA (pedido de
    Niko, 11-11-2026: sobre 48 kHz Tidal entrega FLAC estándar, así que ahí la marca no cuenta)."""
    return (1 if (v.get('bits') or v.get('lossless') or v['servicio'] == 'qobuz') else 0,
            v.get('bits') or 0, v.get('sr') or 0, 1 if _marca_mqa(v) else 0)


def _marca_mqa(v):
    return bool(v.get('mqa')) and v['servicio'] == 'tidal' and (v.get('sr') or 0) <= 48000


def _clave(v):
    upc = re.sub(r'\D', '', v.get('upc') or '').lstrip('0')
    if upc:
        return 'upc:' + upc
    return 'n:' + '|'.join([_norm(v['artista']), _norm(v['titulo']), v.get('anio') or '', str(v.get('n_pistas') or '')])


def _tag_lib(g):
    return g.get('tag') or ''


def _en_biblioteca(bib, artista, titulo):
    """Las ediciones que ya tienes de ese álbum (la más parecida primero), con su calidad y, si es MQA, su tipo."""
    if not bib:
        return []
    out = []
    for d in analisis.buscar_duplicados(bib, artista, titulo)[:4]:
        g = next((x for x in bib['grupos'] if x['ruta'] == d['ruta']), {})
        out.append({'ruta': d['ruta'], 'album': d['album'], 'tag': d.get('tag'), 'formato': d.get('formato'),
                    'pistas': d.get('pistas'), 'sr': g.get('sr') or None, 'bits': g.get('bits') or None,
                    'mqa': g.get('mqa'), 'similitud': d.get('similitud')})
    return out


def agrupar(versiones, bib):
    grupos = {}
    for v in versiones:
        if not v.get('disponible', True):
            continue
        k = _clave(v)
        g = grupos.get(k)
        if not g:
            # segundo intento: mismo artista, título y año (los UPC a veces difieren entre servicios)
            alt = 'n:' + '|'.join([_norm(v['artista']), _norm(v['titulo']), v.get('anio') or ''])
            g = next((x for x in grupos.values() if x['_alt'] == alt and v['servicio'] not in x['servicios']), None)
            if g is None:
                g = grupos[k] = {'clave': k, '_alt': alt, 'artista': v['artista'], 'titulo': v['titulo'],
                                 'anio': v.get('anio'), 'n_pistas': v.get('n_pistas'), 'tipo': v['tipo'],
                                 'portada': v.get('portada'), 'versiones': [], 'servicios': []}
        g['versiones'].append(v)
        g['servicios'].append(v['servicio'])
        g['n_pistas'] = max(g['n_pistas'] or 0, v.get('n_pistas') or 0) or None
        g['portada'] = g['portada'] or v.get('portada')
    out = []
    for g in grupos.values():
        g.pop('_alt')
        g['versiones'].sort(key=lambda v: v['servicio'] != 'qobuz')
        g['biblioteca_todas'] = _en_biblioteca(bib, g['artista'], g['titulo'])
        g['biblioteca'] = g['biblioteca_todas'][0] if g['biblioteca_todas'] else None
        sugerir(g)
        out.append(g)
    return out


def sugerir(g):
    """Marca la versión de mejor calidad (si hay una sola mejor) y si mejora lo que ya tienes."""
    vs = g['versiones']
    pendientes = [v for v in vs if not v.get('resolucion_exacta')]
    for v in vs:
        v['sugerida'] = False
        v['misma_calidad'] = False
    g['sugerencia'] = None
    if pendientes:
        g['sugerencia'] = 'Averiguando la resolución exacta de Tidal…'
    else:
        mejor = max(_rango(v) for v in vs)
        top = [v for v in vs if _rango(v) == mejor]
        if len(top) == 1 and len(vs) > 1:
            top[0]['sugerida'] = True
            g['sugerencia'] = f'Mejor calidad en {top[0]["servicio"].capitalize()}' + \
                (' (marcada MQA)' if _marca_mqa(top[0]) else '')
        elif len(top) > 1:
            for v in top:
                v['misma_calidad'] = True
            g['sugerencia'] = 'Misma resolución en ambos: «Medir master» dice si el master es el mismo'
        elif len(vs) == 1:
            vs[0]['sugerida'] = True
    libs = g.get('biblioteca_todas') or ([g['biblioteca']] if g.get('biblioteca') else [])
    for v in vs:
        v['mejora'] = mejora_frente_a(v, libs) if v.get('sr') else None
    return g


def _mejora_una(v, lib):
    tag = _tag_lib(lib)
    if tag == 'DSD':
        return 'no'
    if tag == 'Lossy':
        return 'si'
    if lib.get('sr'):
        # MQA: por la resolución del archivo (un FLAC 24/96 mejora un MQA 24/44,1); el detalle se muestra aparte
        return comparar_resolucion(v.get('bits'), v['sr'], lib.get('bits'), lib['sr'])
    return None


def mejora_frente_a(v, libs):
    """'si' si mejora todas las ediciones que ya tienes; 'igual' si iguala la mejor; 'no' si alguna es mejor."""
    rs = [r for r in (_mejora_una(v, l) for l in libs) if r]
    if not rs:
        return None
    if 'no' in rs:
        return 'no'
    return 'igual' if 'igual' in rs else 'si'


def comparar_resolucion(bits, sr, bits_lib, sr_lib):
    """'si' si mejora en bits o en frecuencia sin empeorar la otra; 'igual'; 'no'. Sin bits conocidos: 16."""
    b, bl = bits or 16, bits_lib or 16
    if (b, sr) == (bl, sr_lib):
        return 'igual'
    if b >= bl and sr >= sr_lib:
        return 'si'
    return 'no'


def buscar(texto, modo, bib):
    """{'artista': nombre|None, 'grupos': [...], 'errores': {servicio: texto}}"""
    versiones, errores, nombre, tidal_artista = [], {}, None, None
    for s in ('qobuz', 'tidal'):
        try:
            c = cliente(s)
            if modo == 'artista':
                n, vs = c.buscar_artista(texto)
                nombre = nombre or n
                if s == 'tidal':
                    tidal_artista = getattr(c, 'artista_id', None)
            else:
                vs = []
                q = (texto or '').strip().replace(' ', '')
                if s == 'tidal' and re.fullmatch(r'[A-Za-z]{2}-?[A-Za-z0-9]{3}-?\d{2}-?\d{5}', q):
                    vs = [a for _t, a in c.pistas_por_isrc(q.replace('-', ''))]          # ISRC de una pista
                elif s == 'tidal' and re.fullmatch(r'\d{8,14}', q):
                    vs = c.albumes_por_upc(q)                                           # código de barras
                vs = vs or c.buscar_albumes(texto)
            versiones += vs
        except FalloTienda as e:
            olvidar(s)
            errores[s] = str(e)
        except Exception as e:  # noqa: BLE001
            olvidar(s)
            errores[s] = f'{type(e).__name__}: {e}'
            log.warning('Buscar en %s: %s', s, e)
    # la sesión de Tidal puede estar limitada a AAC aunque el catálogo diga sin pérdida: se pregunta una vez
    sin_perdida_tidal = next((v for v in versiones if v['servicio'] == 'tidal' and v.get('lossless')), None)
    if sin_perdida_tidal and 'tidal' not in errores:
        try:
            real = cliente('tidal').calidad_real(sin_perdida_tidal['id'])
        except Exception as e:  # noqa: BLE001
            real = None
            log.warning('Calidad real de Tidal: %s', e)
        if real in ('HIGH', 'LOW'):
            errores['tidal'] = ('tu sesión solo recibe AAC 320 (con pérdida), aunque el disco exista sin pérdida. '
                                'Conecta tu cuenta en Ajustes → Cuentas de tiendas (inicio por navegador)')
            for v in versiones:
                if v['servicio'] == 'tidal':
                    v.update(lossless=False, hires=False, bits=None, sr=None, resolucion_exacta=True, aac=True)
    if modo == 'artista' and nombre:
        versiones = [v for v in versiones if _norm(nombre) in _norm(v['artista']) or _norm(v['artista']) in _norm(nombre)]
    grupos = agrupar(versiones, bib)
    if modo == 'artista':
        orden = {'album': 0, 'ep': 1, 'recopilatorio': 2, 'en_vivo': 3}
        grupos.sort(key=lambda g: (orden.get(g['tipo'], 9), -(int(g['anio'] or 0))))
    return {'artista': nombre, 'grupos': grupos, 'errores': errores, 'tidal_artista': tidal_artista}


def resolucion_tidal(almacen, ids):
    """{id: {'bits', 'sr'}} con caché (el dato no cambia)."""
    out, faltan = {}, []
    for i in ids:
        c = almacen.sugerencia(f'tienda:res:tidal:{i}', VERSION_CACHE)
        if c:
            out[i] = c
        else:
            faltan.append(i)
    if faltan:
        t = cliente('tidal')
        from concurrent.futures import ThreadPoolExecutor
        def una(i):
            try:
                bits, sr = t.resolucion(i)
                return i, {'bits': bits, 'sr': sr}
            except Exception as e:  # noqa: BLE001
                return i, {'error': str(e)}
        with ThreadPoolExecutor(max_workers=3) as ex:
            for i, r in ex.map(una, faltan[:40]):
                out[i] = r
                if 'error' not in r and r.get('sr'):
                    almacen.guardar_sugerencia(f'tienda:res:tidal:{i}', VERSION_CACHE, r)
    return out


# ─────────────────────────── «Medir master»: la misma pista de cada servicio ───────────────────────────

_mediciones = {}            # clave → {'estado', 'texto', 'resultado'}
_lock_medir = threading.Lock()


def clave_medicion(tidal_id, qobuz_id):
    return f'tienda:medir:{tidal_id}:{qobuz_id}'


def _correr(cmd, env=None, timeout=900, cwd=None):
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace',
                       timeout=timeout, env=env or _entorno(), cwd=cwd)
    return r.returncode, ANSI.sub('', (r.stdout or '') + (r.stderr or ''))


def _bajar_tidal_a(url, carpeta, casa, letras=False):
    """tidal-dl-ng con una copia de su configuración que descarga a `carpeta` (la sesión es la tuya, enlazada)."""
    origen = dir_tidal()
    exe = herramienta('tidal-dl-ng')
    if not origen or not exe:
        raise FalloTienda('No se encontró tidal-dl-ng o su configuración')
    cfg = os.path.join(casa, '.config', os.path.basename(origen))
    os.makedirs(cfg, exist_ok=True)
    aj = ajustes_tidal()
    aj.update({'download_base_path': carpeta, 'format_track': 'Tracks/{track_title}', 'skip_existing': False,
               'downloads_concurrent_max': 1, 'lyrics_embed': bool(letras and aj.get('lyrics_embed', True)),
               'video_download': False})
    with open(os.path.join(cfg, 'settings.json'), 'w', encoding='utf-8') as f:
        json.dump(aj, f)
    os.symlink(os.path.join(origen, 'token.json'), os.path.join(cfg, 'token.json'))
    # HOME apunta a la casa temporal (su configuración y su historial, no los tuyos), pero Python debe seguir
    # encontrando tidal-dl-ng instalado con «pip --user» en tu ~/.local
    env = _entorno({'HOME': casa, 'XDG_CONFIG_HOME': os.path.join(casa, '.config'),
                    'PYTHONUSERBASE': os.environ.get('PYTHONUSERBASE') or _home('.local')})
    return _correr([exe, 'dl', url], env=env,
                   timeout=600, cwd=casa)


def _bajar_qobuz_a(url, carpeta):
    exe = herramienta('rip')
    if not exe:
        raise FalloTienda('No se encontró rip (streamrip)')
    return _correr([exe, '--no-db', '--no-progress', '--folder', carpeta, 'url', url], timeout=600)


def _medir_archivo(ruta):
    from . import repetidos
    lufs, lra, pico = repetidos._medir_pista(ruta)
    bits = sr = None
    try:
        import mutagen
        f = mutagen.File(ruta)
        sr = getattr(f.info, 'sample_rate', None)
        bits = getattr(f.info, 'bits_per_sample', None)
    except Exception:
        pass
    return {'lufs': round(lufs, 1) if lufs is not None else None, 'lra': lra, 'pico': pico,
            'plr': round(pico - lufs, 1) if (pico is not None and lufs is not None) else None,
            'bits': bits, 'sr': sr}


def _veredicto(t, q):
    """Por compresión (PLR = pico real − volumen): menos de 0,5 dB de diferencia = mismo master."""
    if t.get('plr') is None or q.get('plr') is None:
        return None, 'No se pudo medir una de las dos'
    dplr, dlufs = q['plr'] - t['plr'], q['lufs'] - t['lufs']
    res_t, res_q = (t.get('bits') or 0, t.get('sr') or 0), (q.get('bits') or 0, q.get('sr') or 0)
    if abs(dplr) < 0.5:
        base = 'Mismo master' if abs(dlufs) < 0.5 else \
            f'Misma compresión con {abs(dlufs):.1f} dB de diferencia de volumen (probablemente el mismo master)'
        if res_t != res_q:
            mejor = 'tidal' if res_t > res_q else 'qobuz'
            return mejor, f'{base}; {mejor.capitalize()} tiene más resolución'
        return None, f'{base} y misma resolución: da igual cuál'
    mejor = 'qobuz' if dplr > 0 else 'tidal'
    grado = 'claramente menos comprimido' if abs(dplr) >= 1.5 else 'algo menos comprimido'
    return mejor, (f'Masters distintos: {mejor.capitalize()} está {grado} '
                   f'(PLR {max(t["plr"], q["plr"])} vs {min(t["plr"], q["plr"])} dB)')


def medir(almacen, datos, tidal_id, qobuz_id):
    """Arranca (en segundo plano) o devuelve la medición de la misma pista en Tidal y en Qobuz."""
    clave = clave_medicion(tidal_id, qobuz_id)
    guardada = almacen.sugerencia(clave, VERSION_CACHE)
    if guardada:
        return dict(guardada, estado='listo')
    with _lock_medir:
        st = _mediciones.get(clave)
        if st and st['estado'] in ('midiendo', 'error'):
            return st
        st = _mediciones[clave] = {'estado': 'midiendo', 'texto': 'Eligiendo una pista…'}

    def trabajo():
        tmp = os.path.join(datos, 'medir', f'{int(time.time())}-{tidal_id}-{qobuz_id}')
        try:
            pt, pq = cliente('tidal').pistas(tidal_id), cliente('qobuz').pistas(qobuz_id)
            pares = [(a, b) for a, b in zip(pt, pq) if _norm(a['titulo'])[:20] == _norm(b['titulo'])[:20]] \
                or list(zip(pt, pq))
            if not pares:
                raise FalloTienda('No hay pistas para comparar')
            a, b = random.choice(pares)
            st['texto'] = f'Descargando «{a["titulo"]}» de Tidal…'
            preparar_tidal()
            os.makedirs(os.path.join(tmp, 't'), exist_ok=True)
            rc, sal = _bajar_tidal_a(f'https://tidal.com/browse/track/{a["id"]}', os.path.join(tmp, 't'), os.path.join(tmp, 'casa'))
            ft = _audios(os.path.join(tmp, 't'))
            if not ft:
                raise FalloTienda('Tidal no descargó la pista de prueba: ' + (sal.strip().splitlines() or ['sin salida'])[-1])
            st['texto'] = f'Descargando «{b["titulo"]}» de Qobuz…'
            os.makedirs(os.path.join(tmp, 'q'), exist_ok=True)
            rc, sal = _bajar_qobuz_a(f'https://open.qobuz.com/track/{b["id"]}', os.path.join(tmp, 'q'))
            fq = _audios(os.path.join(tmp, 'q'))
            if not fq:
                raise FalloTienda('Qobuz no descargó la pista de prueba: ' + (sal.strip().splitlines() or ['sin salida'])[-1])
            st['texto'] = 'Midiendo…'
            mt, mq = _medir_archivo(ft[0]), _medir_archivo(fq[0])
            mejor, texto = _veredicto(mt, mq)
            res = {'pista': a['titulo'], 'tidal': mt, 'qobuz': mq, 'mejor': mejor, 'texto': texto, 'ts': time.time()}
            almacen.guardar_sugerencia(clave, VERSION_CACHE, res)
            st.update(estado='listo', **res)
        except Exception as e:  # noqa: BLE001
            log.warning('Medir master %s: %s', clave, e)
            st.update(estado='error', texto=str(e) if isinstance(e, FalloTienda) else f'{type(e).__name__}: {e}')
        finally:
            shutil.rmtree(tmp, ignore_errors=True)          # las pistas de prueba no quedan en ningún lado

    threading.Thread(target=trabajo, daemon=True, name='medir-master').start()
    return st


def olvidar_error_medicion(tidal_id, qobuz_id):
    with _lock_medir:
        st = _mediciones.get(clave_medicion(tidal_id, qobuz_id))
        if st and st['estado'] == 'error':
            _mediciones.pop(clave_medicion(tidal_id, qobuz_id), None)


# ─────────────────────────── cola de descargas ───────────────────────────

class Descargador(threading.Thread):
    """Una descarga a la vez. Mientras baja, el vigilante no revisa la carpeta destino (pausa_rutas)."""

    def __init__(self, almacen, vigilante, datos=None):
        super().__init__(daemon=True, name='descargas')
        self.almacen = almacen
        self.vigilante = vigilante
        self.datos = datos or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ingesta_datos')
        self.despertar = threading.Event()
        self.proc = None
        self.actual = None
        self.cancelar = False

    def ya(self):
        self.despertar.set()

    def cancelar_actual(self, did):
        if self.actual == did and self.proc:
            self.cancelar = True
            try:
                self.proc.terminate()
            except Exception:
                pass
            return True
        return False

    def _pausar_pendientes(self, extra=()):
        self.vigilante.pausa_rutas = set(extra) | self.almacen.rutas_en_decision()

    def run(self):
        self.almacen.reiniciar_descargas()
        self._pausar_pendientes()
        while True:
            d = self.almacen.siguiente_descarga()
            if not d:
                self.despertar.wait(30)
                self.despertar.clear()
                continue
            try:
                self._una(d)
            except Exception as e:  # noqa: BLE001
                log.error('Descarga %s: %s', d['id'], e)
                self.almacen.actualizar_descarga(d['id'], estado='error', progreso=None, fin=time.time(),
                                                 error=str(e) if isinstance(e, FalloTienda) else f'{type(e).__name__}: {e}')
            finally:
                self.actual, self.proc, self.cancelar = None, None, False
                self._pausar_pendientes()
                self.vigilante.ya()
            if self.almacen.siguiente_descarga():
                time.sleep(random.uniform(*PAUSA_ENTRE_ALBUMES))

    @staticmethod
    def _foto(base):
        out = {}
        try:
            for n in os.listdir(base):
                p = os.path.join(base, n)
                if os.path.isdir(p):
                    out[p] = os.path.getmtime(p)
        except OSError:
            pass
        return out

    def _una_pista(self, d):
        """Una pista suelta (22-11-2026): se baja con una copia de la configuración de tidal-dl-ng a una carpeta
        temporal y se deja en «<entrada>/Pistas sueltas/<Artista> - <Título> [tidal <id>]/» con su marca."""
        import tempfile
        from . import pistas as pistas_mod
        did = d['id']
        info = json.loads(d.get('datos') or '{}')
        entrada = (self.almacen.ajustes().get('carpeta_entrada') or '').rstrip('/')
        if not entrada or not os.path.isdir(entrada):
            raise FalloTienda('No está configurada la carpeta de entrada')
        carpeta = os.path.join(entrada, pistas_mod.CARPETA, pistas_mod.nombre_seguro(
            f'{info.get("artista") or d.get("artista") or "?"} - {info.get("titulo") or "?"} [tidal {d["item_id"]}]'))
        self.actual, self.cancelar = did, False
        self._pausar_pendientes({carpeta, os.path.dirname(carpeta)})
        self.almacen.actualizar_descarga(did, estado='descargando', inicio=time.time(), error=None,
                                         progreso='Renovando la sesión de Tidal…')
        preparar_tidal()
        casa = tempfile.mkdtemp(prefix='pista-', dir=self.datos)
        try:
            self.almacen.actualizar_descarga(did, progreso='Descargando la pista…')
            rc, salida = _bajar_tidal_a(d['url'], os.path.join(casa, 'bajada'), casa, letras=True)
            lineas = [x for x in salida.splitlines() if x.strip()][-60:]
            archivos = _audios(os.path.join(casa, 'bajada'))
            if rc != 0 or not archivos:
                ultima = next((x for x in reversed(lineas) if x.strip()), f'código {rc}')
                raise FalloTienda(f'No se descargó la pista: {ultima}')
            f = archivos[0]
            cod = codec(f)
            if cod in CODECS_CON_PERDIDA:
                raise FalloTienda(f'La pista llegó con pérdida ({cod}): no se guardó')
            os.makedirs(carpeta, exist_ok=True)
            # primero la marca y después el audio: el vigilante nunca ve la carpeta a medias
            pistas_mod.escribir_marca(carpeta, dict(info, tidal_id=d['item_id'], url=d['url'], codec=cod))
            destino = os.path.join(carpeta, os.path.basename(f))
            shutil.move(f, destino)
        finally:
            shutil.rmtree(casa, ignore_errors=True)
        self.almacen.actualizar_descarga(did, estado='terminada', fin=time.time(), carpetas=json.dumps([carpeta]),
                                         progreso='1 pista descargada', registro='\n'.join(lineas))
        self.almacen.avisar('ok', f'Pista descargada: {d["artista"]} — {info.get("titulo") or d["album"]}',
                            'Pasa a la Bandeja: ahí eliges a qué álbum agregarla (o la ubicas como sencillo)')

    def _una(self, d):
        if (d.get('tipo') or 'album') == 'pista':
            return self._una_pista(d)
        did = d['id']
        self.actual, self.cancelar = did, False
        base = carpeta_destino(d['servicio'])
        exe = herramienta('tidal-dl-ng' if d['servicio'] == 'tidal' else 'rip')
        if not exe:
            raise FalloTienda('No se encontró ' + ('tidal-dl-ng' if d['servicio'] == 'tidal' else 'rip'))
        os.makedirs(base, exist_ok=True)
        self._pausar_pendientes({base.rstrip('/')})
        antes = self._foto(base)
        inicio = time.time()
        self.almacen.actualizar_descarga(did, estado='descargando', inicio=inicio, progreso='Empezando…', error=None)
        lineas = []
        if d['servicio'] == 'tidal':
            self.almacen.actualizar_descarga(did, progreso='Renovando la sesión de Tidal…')
            n_hist = preparar_tidal(d.get('item_id'))
            lineas.append('Sesión PKCE renovada' + (f' · {n_hist} pista(s) quitadas del historial de tidal-dl-ng'
                                                    if n_hist else ''))
        cmd = [exe, 'dl', d['url']] if d['servicio'] == 'tidal' else [exe, '--no-db', '--no-progress', 'url', d['url']]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True, errors='replace', env=_entorno(), cwd=base)

        def leer():
            for linea in self.proc.stdout:
                linea = ANSI.sub('', linea).strip()
                if linea:
                    lineas.append(linea)
                    del lineas[:-300]
        hilo = threading.Thread(target=leer, daemon=True)
        hilo.start()

        def nuevas():
            ahora = self._foto(base)
            return [p for p, m in ahora.items() if p not in antes or m > antes[p] + 1 or m >= inicio - 1]

        while self.proc.poll() is None:
            time.sleep(2)
            n = sum(len(_audios(p)) for p in nuevas())
            total = d.get('n_pistas') or 0
            self.almacen.actualizar_descarga(did, progreso=f'Descargando · pista {n} de {total}' if total else
                                             f'Descargando · {n} pista(s)', registro='\n'.join(lineas[-80:]))
        hilo.join(timeout=5)
        rc = self.proc.returncode
        carpetas = [p for p in nuevas() if _audios(p)]
        recien = [p for p in nuevas() if p not in antes]
        if self.cancelar:
            for p in recien:                         # lo que alcanzó a bajar no debe revisarse como álbum incompleto
                shutil.rmtree(p, ignore_errors=True)
            self.almacen.actualizar_descarga(did, estado='cancelada', progreso=None, fin=time.time(),
                                             registro='\n'.join(lineas[-80:]))
            return
        if rc != 0:
            for p in recien:
                shutil.rmtree(p, ignore_errors=True)
            ultima = next((x for x in reversed(lineas) if x), f'código {rc}')
            raise FalloTienda(f'La herramienta terminó con error: {ultima}')
        if not carpetas:
            pista = ('¿ya estaba en el historial de tidal-dl-ng?' if d['servicio'] == 'tidal'
                     else 'revisa la sesión de Qobuz')
            # tidal-dl-ng no reescribe archivos que ya existen: si en la entrada quedó otra descarga del mismo álbum
            # (p. ej. la versión CD), con los mismos nombres, salta todas las pistas
            # (la consola corta las líneas largas: el nombre puede venir partido en dos líneas)
            ya = {os.path.dirname(m.group(1).replace('\n', ' ')) for m in
                  re.finditer(r"since file exists: '([^']+)'", '\n'.join(lineas))}
            if ya:
                pista = ('ya hay una descarga de este álbum en la entrada con los mismos nombres: «'
                         + '», «'.join(os.path.basename(c) for c in sorted(ya)) + '». Bórrala desde la Bandeja '
                         '(«Borrar de la entrada») o ubícala primero, y presiona Reintentar')
            self.almacen.actualizar_descarga(did, estado='error', progreso=None, fin=time.time(),
                                             error=f'No se descargó nada ({pista})', registro='\n'.join(lineas[-80:]))
            return
        pedida_con_perdida = bool(re.search(r'lossy|aac|mp3', d.get('calidad') or '', re.I))
        if not pedida_con_perdida:
            from . import rescate

            def nota(t):
                lineas.append(t)
                self.almacen.actualizar_descarga(did, progreso=t[:160], registro='\n'.join(lineas[-120:]))
            self.almacen.actualizar_descarga(did, progreso='Revisando el formato de cada pista…')
            tmp = os.path.join(self.datos, 'rescate')
            os.makedirs(tmp, exist_ok=True)
            pendientes, notas = rescate.rescatar(d, carpetas, tmp, nota)
            if pendientes:
                lista = [{'archivo': os.path.basename(f['ruta']), 'ruta': f['ruta'], 'codec': f['codec'],
                          'danada': bool(f.get('danada'))} for f in pendientes]
                nota(f'{len(lista)} pista(s) siguen con pérdida: esperan tu decisión en Descargas')
                self.almacen.actualizar_descarga(did, estado='decision', fin=time.time(), carpetas=json.dumps(carpetas),
                                                 pendientes=json.dumps(lista, ensure_ascii=False),
                                                 progreso=f'{len(lista)} pista(s) sin versión sin pérdida',
                                                 registro='\n'.join(lineas[-120:]))
                self.almacen.avisar('aviso', f'Descarga en espera: {d["artista"]} — {d["album"]}',
                                    (f'{len(lista)} pista(s) llegaron dañadas y no se pudieron volver a bajar: '
                                     'descarta el disco en Descargas o reintenta más tarde')
                                    if any(x['danada'] for x in lista) else
                                    (f'{len(lista)} pista(s) no existen sin pérdida ni en Tidal ni en Qobuz: '
                                     'elige en Descargas si convertirlas o descartar el disco'))
                return
            if notas:
                self.almacen.avisar('ok', f'Pistas recuperadas sin pérdida: {d["artista"]} — {d["album"]}',
                                    '; '.join(f'{n["archivo"]}: {n["como"]}' for n in notas))
            nota('Formato verificado: todas las pistas sin pérdida')
        n = sum(len(_audios(p)) for p in carpetas)
        self.almacen.actualizar_descarga(did, estado='terminada', fin=time.time(), carpetas=json.dumps(carpetas),
                                         progreso=f'{n} pista(s) descargadas', registro='\n'.join(lineas[-80:]))
        self.almacen.avisar('ok', f'Descargado: {d["artista"]} — {d["album"]}',
                            f'{n} pista(s) desde {d["servicio"].capitalize()}; pasa a la Bandeja')
