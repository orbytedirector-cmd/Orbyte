"""
Orbyte Ingesta — «Te falta»: álbumes esenciales y artistas relevantes que no están en la biblioteca, por género.

Pedido de Niko (29-11-2026): una herramienta genera el listado, Claude lo depura (exportar → revisar → importar) y el
resultado procesado se ve en la Ingesta, con «Buscar en Tidal», «Ya lo tengo», «Descartar» y «Conseguido» solo.

  Generacion   hilo que, para los géneros elegidos:
               1. toma los artistas de la biblioteca de esos géneros (género principal, o ≥ 35 % de sus pistas)
                  con su peso (escuchas en Orbyte y álbumes que tienes);
               2. álbumes que faltan: los más escuchados de cada artista en Last.fm (artist.gettopalbums) que no
                  tienes en ninguna edición (Remastered, Deluxe… cuentan como el mismo), sin recopilatorios; el tipo
                  (estudio / en vivo / EP) se confirma en MusicBrainz. Solo estudio; en vivo y EP muy escuchados van
                  aparte como «candidatos a joyita»;
               3. artistas que faltan: los similares en Last.fm (artist.getsimilar) de tus artistas de más peso que
                  no están en la biblioteca, puntuados por cuántos de tus artistas los recomiendan; se confirma el
                  género con sus etiquetas de Last.fm y se sugieren sus discos más escuchados.
               Solo lee music.db; el resultado va a <datos>/huecos.json (se puede continuar si se corta).
  exportar()   el listado para la revisión de Claude (JSON)
  importar()   la revisión de Claude: qué se queda, prioridad, nota y lo que agregue
  lista()      lo revisado (o, sin revisión, lo generado) con el estado de cada fila: pendiente / conseguido (ya está
               en la biblioteca) / ya lo tengo / descartado. Lo descartado no vuelve en las próximas corridas.
"""
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from collections import Counter, defaultdict

from . import analisis, edicion
from . import generos as _generos

LFM = 'https://ws.audioscrobbler.com/2.0/?'
FORMATO_EXPORT = 'orbyte-huecos-1'
FORMATO_REVISION = 'orbyte-huecos-revision-1'

# Umbrales (decididos al armar la herramienta; la revisión de Claude afina caso a caso)
CUOTA_GENERO = 0.35            # parte de las pistas de un artista en los géneros elegidos para que cuente
TOP_LFM = 12                   # álbumes de Last.fm que se miran por artista
REL_ESTUDIO = 0.10             # escuchas del álbum / las del más escuchado del artista
REL_JOYITA = 0.25              # en vivo y EP: más exigente
MAX_POR_ARTISTA = 4            # candidatos de estudio por artista
FUENTES_SIMILARES = 120        # tus artistas de más peso que se usan para buscar similares
MAX_ARTISTAS = 60              # artistas nuevos que se proponen
OYENTES_MIN = 20000            # Last.fm: menos oyentes que esto no se propone
ESCUCHAS_MIN = 15000           # un álbum con menos escuchas en Last.fm suele ser de otro artista con el mismo nombre
                               # (primera revisión, 29-11-2026: Samson, Vixen, Stoney, vertigo…)

_RECOPILATORIO = re.compile(
    r"\b(best of|the best|greatest hits|grandes [eé]xitos|lo mejor|hits|gold|collection|colecci[oó]n|anthology|"
    r"antolog[ií]a|essential|essentials|the very best|singles|definitive|platinum|20th century masters|icon|"
    r"playlist|box set|boxset|the complete|complete studio|studio albums|discography|retrospective|"
    r"the platinum|millennium collection|introducing|the story of|en concierto|ultimate|portrait|"
    r"soundtrack|motion picture|from the netflix|[eé]xitos|classics|flashback|lo esencial|ten years of|songs of|"
    r"track by track|digital 45|showcasing)\b|\(disc \d+\)|\b(?:19|20)\d{2}\s*[-–]\s*(?:19|20)\d{2}\b", re.I)
_EN_VIVO = re.compile(r"\b(live|en vivo|en directo|unplugged|in concert|concert|alive|bootleg|"
                      r"at the|budokan|royal albert hall|madison square|wembley)\b", re.I)
_EP = re.compile(r"\b(ep|e\.p\.|single|maxi)\b", re.I)
_SUFIJO = re.compile(r"\s+[-–:]\s+.*\b(remaster\w*|deluxe|edition|edición|version|versión|mix|anniversary|expanded|"
                     r"bonus|mono|stereo|reissue)\b.*$", re.I)


def _norm(s):
    return analisis._norm(s or '')


def _norm_album(s):
    s = _SUFIJO.sub('', s or '')
    s = re.sub(r'\((?:[^)]*(?:remaster|deluxe|edition|edición|version|versión|expanded|anniversary|bonus|mono|'
               r'stereo|reissue|mix|\d{4})[^)]*)\)', ' ', s, flags=re.I)
    return analisis._norm_album(s)


def _parecidos(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    corto, largo = sorted((a, b), key=len)
    return len(corto) >= 6 and largo.startswith(corto + ' ')


def id_album(artista, titulo):
    return f'al|{_norm(artista)}|{_norm_album(titulo)}'


def id_artista(nombre):
    return f'ar|{_norm(nombre)}'


def _con(db):
    c = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=60)
    c.row_factory = sqlite3.Row
    return c


# ─────────────────────────── lo que hay en la biblioteca ───────────────────────────

def generos_disponibles(db):
    """[(género, artistas que lo tienen como principal)] para elegir en la pantalla."""
    con = _con(db)
    try:
        filas = con.execute(
            "SELECT al.artist_id AS a, t.genre AS g, COUNT(*) AS n FROM tracks t JOIN albums al ON al.id = t.album_id "
            "WHERE t.genre IS NOT NULL AND t.genre != '' GROUP BY al.artist_id, t.genre").fetchall()
    finally:
        con.close()
    por_artista = defaultdict(Counter)
    for f in filas:
        por_artista[f['a']][f['g']] += f['n']
    cuenta = Counter(c.most_common(1)[0][0] for c in por_artista.values() if c)
    return sorted(cuenta.items(), key=lambda x: (-x[1], x[0]))


def _biblioteca(con):
    """Artistas (id → nombre, álbumes, géneros por pistas), nombres normalizados presentes y escuchas por artista."""
    artistas = {r['id']: {'id': r['id'], 'nombre': r['name'], 'albumes': [], 'generos': Counter(), 'escuchas': 0}
                for r in con.execute('SELECT id, name FROM artists')}
    for r in con.execute('SELECT id, artist_id, name, year FROM albums'):
        a = artistas.get(r['artist_id'])
        if a is not None:
            a['albumes'].append({'id': r['id'], 'nombre': r['name'] or '', 'norm': _norm_album(r['name'])})
    for r in con.execute("SELECT al.artist_id AS a, t.genre AS g, COUNT(*) AS n FROM tracks t "
                         "JOIN albums al ON al.id = t.album_id WHERE t.genre IS NOT NULL AND t.genre != '' "
                         "GROUP BY al.artist_id, t.genre"):
        if r['a'] in artistas:
            artistas[r['a']]['generos'][r['g']] += r['n']
    try:
        for r in con.execute('SELECT al.artist_id AS a, COUNT(*) AS n FROM listening_events le '
                             'JOIN tracks t ON t.id = le.track_id JOIN albums al ON al.id = t.album_id '
                             'GROUP BY al.artist_id'):
            if r['a'] in artistas:
                artistas[r['a']]['escuchas'] = r['n']
    except sqlite3.Error:
        pass                                   # base sin historial de escuchas: el peso sale solo de los álbumes
    sueltos = Counter()                        # intérpretes que solo aparecen en pistas (recopilatorios, invitados)
    for r in con.execute("SELECT artist, COUNT(*) AS n FROM tracks WHERE artist IS NOT NULL AND artist != '' "
                         "GROUP BY artist"):
        sueltos[_norm(r['artist'])] += r['n']
    return artistas, sueltos


def _peso(a):
    return math.log1p(a['escuchas']) + 0.6 * math.log1p(len(a['albumes']))


def _en_generos(a, elegidos):
    total = sum(a['generos'].values())
    if not total:
        return False
    principal = a['generos'].most_common(1)[0][0]
    parte = sum(n for g, n in a['generos'].items() if _norm(g) in elegidos) / total
    return _norm(principal) in elegidos or parte >= CUOTA_GENERO


def tienes(album_norm, albumes):
    return any(_parecidos(album_norm, x['norm']) for x in albumes)


# ─────────────────────────── consultas ───────────────────────────

def _lfm(cliente, metodo, **params):
    clave = os.environ.get('LASTFM_API_KEY', '').strip()
    if not clave:
        raise RuntimeError('Falta LASTFM_API_KEY en el .env del servidor')
    url = LFM + urllib.parse.urlencode(dict(params, method=metodo, api_key=clave, format='json', autocorrect=1))
    try:
        return cliente.get(url, cachear=True, pausa=0.25) or {}
    except edicion.SinRed:
        raise
    except Exception:  # noqa: BLE001 - un artista que Last.fm no conoce no corta la corrida
        return {}


def _lista(x):
    if not x:
        return []
    return x if isinstance(x, list) else [x]


def _tipo_mb(cliente, artista, titulo):
    """('estudio' | 'en_vivo' | 'ep' | 'recopilatorio' | 'otro' | None, año) según MusicBrainz."""
    q = 'releasegroup:"{}" AND artist:"{}"'.format(titulo.replace('"', ' '), artista.replace('"', ' '))
    try:
        d = cliente.mb('release-group/', query=q, limit=5) or {}
    except edicion.SinRed:
        raise
    except Exception:  # noqa: BLE001
        return None, None
    objetivo = _norm_album(titulo)
    vistos = []
    for g in d.get('release-groups') or []:
        if (g.get('score') or 0) < 80 or not _parecidos(_norm_album(g.get('title')), objetivo):
            continue
        prim = (g.get('primary-type') or '').lower()
        sec = {s.lower() for s in g.get('secondary-types') or []}
        anio = (g.get('first-release-date') or '')[:4] or None
        if 'live' in sec:
            tipo = 'en_vivo'
        elif sec & {'compilation', 'soundtrack', 'remix', 'dj-mix', 'mixtape/street', 'demo', 'interview',
                    'spokenword', 'audiobook'}:
            tipo = 'recopilatorio'
        elif prim == 'album':
            tipo = 'estudio'
        elif prim in ('ep', 'single'):
            tipo = 'ep'
        else:
            tipo = 'otro'
        vistos.append((tipo, anio))
    # un álbum y su sencillo homónimo comparten título (Joyride, Fisherman's Blues…): manda el álbum
    for preferido in ('estudio', 'en_vivo', 'recopilatorio', 'ep', 'otro'):
        for tipo, anio in vistos:
            if tipo == preferido:
                return tipo, anio
    return None, None


# ─────────────────────────── la generación ───────────────────────────

class Generacion:
    def __init__(self, ruta_json, ruta_revision, ruta_marcas):
        self.ruta = ruta_json
        self.ruta_revision = ruta_revision
        self.ruta_marcas = ruta_marcas
        self.lock = threading.Lock()
        self.detener = threading.Event()
        self.hilo = None
        self.d = self._vacio()
        try:
            with open(self.ruta) as f:
                self.d.update(json.load(f))
            if self.d.get('estado') == 'corriendo':
                self.d['estado'] = 'interrumpido'
        except (OSError, ValueError):
            pass

    @staticmethod
    def _vacio():
        return {'estado': None, 'generos': [], 'fase': None, 'total': 0, 'hechos': 0, 'actual': None,
                'inicio': None, 'fin': None, 'error': None, 'albumes': [], 'joyitas': [], 'artistas': [],
                'artistas_revisados': []}

    def _guardar(self):
        tmp = self.ruta + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.d, f, ensure_ascii=False)
        os.replace(tmp, self.ruta)

    def estado(self):
        with self.lock:
            d = {k: v for k, v in self.d.items() if k not in ('albumes', 'joyitas', 'artistas', 'artistas_revisados')}
            d.update(n_albumes=len(self.d['albumes']), n_joyitas=len(self.d['joyitas']),
                     n_artistas=len(self.d['artistas']))
        d['corriendo'] = self.corriendo()
        return d

    def corriendo(self):
        return bool(self.hilo and self.hilo.is_alive())

    def iniciar(self, db, cliente, generos, continuar=False):
        if self.corriendo():
            return False
        self.detener.clear()
        with self.lock:
            if not continuar or self.d.get('generos') != generos:
                self.d = self._vacio()
            self.d.update(estado='corriendo', generos=generos, inicio=self.d.get('inicio') or time.time(),
                          fin=None, error=None, actual=None)
        self.hilo = threading.Thread(target=self._correr, args=(db, cliente, generos), daemon=True, name='huecos')
        self.hilo.start()
        return True

    def parar(self):
        self.detener.set()

    def _avance(self, fase, hechos, total, actual=None):
        with self.lock:
            self.d.update(fase=fase, hechos=hechos, total=total, actual=actual)

    def _correr(self, db, cliente, generos):
        try:
            elegidos = {_norm(g) for g in generos}
            marcas = leer_marcas(self.ruta_marcas)
            con = _con(db)
            artistas, sueltos = _biblioteca(con)
            con.close()
            nombres = {_norm(a['nombre']) for a in artistas.values()}
            mios = [a for a in artistas.values()
                    if a['albumes'] and _norm(a['nombre']) not in ('various artists', 'varios artistas', 'va')
                    and ';' not in a['nombre']                    # «Journey;Steve Perry»: varios intérpretes
                    and _en_generos(a, elegidos)]
            mios.sort(key=_peso, reverse=True)
            self._albumes(cliente, mios, marcas)
            if not self.detener.is_set():
                self._artistas(cliente, mios, nombres, sueltos, elegidos, marcas)
            with self.lock:
                self.d.update(estado='detenido' if self.detener.is_set() else 'listo', fin=time.time(),
                              actual=None, fase=None)
                self._guardar()
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.d.update(estado='error', error=f'{type(e).__name__}: {e}', fin=time.time(), actual=None)
                self._guardar()

    # ---------------------------------------------------------------- álbumes de tus artistas
    def _albumes(self, cliente, mios, marcas):
        hechos = {f['artist_id'] for f in self.d['albumes'] + self.d['joyitas']} | set(self.d.get('artistas_revisados') or [])
        for i, a in enumerate(mios):
            if self.detener.is_set():
                return
            if a['id'] in hechos:
                continue
            self._avance('albumes', i, len(mios), a['nombre'])
            d = _lfm(cliente, 'artist.gettopalbums', artist=a['nombre'], limit=TOP_LFM + 8)
            tops = [x for x in _lista((d.get('topalbums') or {}).get('album'))
                    if (x.get('name') or '').strip() and x.get('name') != '(null)']
            tops = [x for x in tops if not _RECOPILATORIO.search(x['name'])][:TOP_LFM]
            if not tops:
                with self.lock:
                    self.d['artistas_revisados'].append(a['id'])
                continue
            maximo = max(int(x.get('playcount') or 0) for x in tops) or 1
            vistos, estudio = set(), 0
            for rango, x in enumerate(tops, 1):
                titulo = x['name'].strip()
                n = _norm_album(titulo)
                if not n or any(_parecidos(n, v) for v in vistos) or tienes(n, a['albumes']):
                    vistos.add(n)
                    continue
                vistos.add(n)
                escuchas = int(x.get('playcount') or 0)
                rel = escuchas / maximo
                fid = id_album(a['nombre'], titulo)
                if (marcas.get(fid) or {}).get('estado') == 'descartado':
                    continue
                por_titulo = 'en_vivo' if _EN_VIVO.search(titulo) else ('ep' if _EP.search(titulo) else None)
                if rel < REL_ESTUDIO or escuchas < ESCUCHAS_MIN or (por_titulo and rel < REL_JOYITA):
                    continue
                if not por_titulo and estudio >= MAX_POR_ARTISTA:
                    continue
                tipo, anio = _tipo_mb(cliente, a['nombre'], titulo)
                tipo = tipo or por_titulo or 'sin_confirmar'
                if tipo in ('recopilatorio', 'otro'):
                    continue
                fila = {'id': fid, 'artist_id': a['id'], 'artista': a['nombre'], 'titulo': titulo, 'anio': anio,
                        'tipo': tipo, 'escuchas_lfm': escuchas, 'rel': round(rel, 3), 'rango': rango,
                        'tus_albumes': len(a['albumes']), 'tus_escuchas': a['escuchas'],
                        'genero': a['generos'].most_common(1)[0][0] if a['generos'] else None,
                        'puntaje': round(rel * (1 + math.log1p(a['escuchas']) / 3) *
                                         (1 + min(len(a['albumes']), 10) / 10), 4),
                        'motivo': f'#{rango} más escuchado de {a["nombre"]} en Last.fm ({round(rel * 100)} % del primero)'}
                with self.lock:
                    if tipo in ('estudio', 'sin_confirmar'):
                        if rel >= REL_ESTUDIO:
                            estudio += 1
                            self.d['albumes'].append(fila)
                    elif rel >= REL_JOYITA:
                        self.d['joyitas'].append(fila)
            with self.lock:
                self.d['artistas_revisados'].append(a['id'])
                if i % 10 == 0:
                    self._guardar()
        with self.lock:
            self.d['albumes'].sort(key=lambda f: -f['puntaje'])
            self.d['joyitas'].sort(key=lambda f: -f['puntaje'])
            self._guardar()

    # ---------------------------------------------------------------- artistas que no tienes
    def _artistas(self, cliente, mios, nombres, sueltos, elegidos, marcas):
        fuentes = mios[:FUENTES_SIMILARES]
        maximo = max((_peso(a) for a in fuentes), default=1) or 1
        votos = defaultdict(lambda: {'puntaje': 0.0, 'porque': [], 'nombre': None})
        for i, a in enumerate(fuentes):
            if self.detener.is_set():
                return
            self._avance('similares', i, len(fuentes), a['nombre'])
            d = _lfm(cliente, 'artist.getsimilar', artist=a['nombre'], limit=30)
            for s in _lista((d.get('similarartists') or {}).get('artist')):
                nombre = (s.get('name') or '').strip()
                n = _norm(nombre)
                if not n or n in nombres:
                    continue
                v = votos[n]
                v['nombre'] = v['nombre'] or nombre
                v['puntaje'] += float(s.get('match') or 0) * (0.4 + 0.6 * _peso(a) / maximo)
                if len(v['porque']) < 6:
                    v['porque'].append(a['nombre'])
        candidatos = sorted(votos.items(), key=lambda kv: -kv[1]['puntaje'])[:MAX_ARTISTAS * 3]
        fuera = []
        for i, (n, v) in enumerate(candidatos):
            if self.detener.is_set() or len(fuera) >= MAX_ARTISTAS:
                break
            fid = id_artista(v['nombre'])
            if (marcas.get(fid) or {}).get('estado') == 'descartado':
                continue
            self._avance('artistas', i, len(candidatos), v['nombre'])
            info = (_lfm(cliente, 'artist.getinfo', artist=v['nombre']) or {}).get('artist') or {}
            oyentes = int((info.get('stats') or {}).get('listeners') or 0)
            if oyentes < OYENTES_MIN:
                continue
            etiquetas = [t.get('name') for t in _lista((info.get('tags') or {}).get('tag')) if t.get('name')]
            canonicas = []
            for t in etiquetas:
                for g in _generos.separar(t):
                    if g not in canonicas:
                        canonicas.append(g)
            if not any(_norm(g) in elegidos for g in canonicas):
                continue
            top = _lfm(cliente, 'artist.gettopalbums', artist=v['nombre'], limit=10)
            discos = [{'titulo': x['name'], 'escuchas_lfm': int(x.get('playcount') or 0)}
                      for x in _lista((top.get('topalbums') or {}).get('album'))
                      if (x.get('name') or '').strip() and x.get('name') != '(null)'
                      and not _RECOPILATORIO.search(x['name'])][:3]
            fuera.append({'id': fid, 'nombre': info.get('name') or v['nombre'], 'puntaje': round(v['puntaje'], 3),
                          'porque': v['porque'], 'oyentes': oyentes, 'generos': canonicas[:4],
                          'genero': next((g for g in canonicas if _norm(g) in elegidos), None),
                          'pistas_sueltas': sueltos.get(n, 0), 'discos': discos})
            with self.lock:
                self.d['artistas'] = list(fuera)
        with self.lock:
            self.d['artistas'] = fuera
            self._guardar()

    # ---------------------------------------------------------------- exportar / importar
    def exportar(self):
        with self.lock:
            d = json.loads(json.dumps(self.d))
        return {'formato': FORMATO_EXPORT, 'generado': d.get('fin'), 'generos': d.get('generos'),
                'umbrales': {'rel_estudio': REL_ESTUDIO, 'rel_joyita': REL_JOYITA, 'oyentes_min': OYENTES_MIN},
                'albumes': d['albumes'], 'joyitas': d['joyitas'], 'artistas': d['artistas']}


# ─────────────────────────── revisión y marcas ───────────────────────────

def leer_marcas(ruta):
    try:
        with open(ruta) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def marcar(ruta, fid, estado):
    m = leer_marcas(ruta)
    if estado in ('tengo', 'descartado'):
        m[fid] = {'estado': estado, 'ts': time.time()}
    else:
        m.pop(fid, None)
    tmp = ruta + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(m, f, ensure_ascii=False)
    os.replace(tmp, ruta)


_CAMPOS_FILA = ('artist_id', 'artista', 'nombre', 'titulo', 'anio', 'tipo', 'escuchas_lfm', 'rel', 'rango',
                'tus_albumes', 'tus_escuchas', 'genero', 'generos', 'puntaje', 'motivo', 'porque', 'oyentes',
                'pistas_sueltas', 'discos')


def _filas_de(gen):
    """Las filas de la última generación, por id, con su grupo (album / joyita / artista)."""
    with gen.lock:
        d = json.loads(json.dumps(gen.d))
    base = {}
    for f in d['albumes']:
        base[f['id']] = dict(f, tipo_fila='album', grupo='album')
    for f in d['joyitas']:
        base[f['id']] = dict(f, tipo_fila='album', grupo='joyita')
    for f in d['artistas']:
        base[f['id']] = dict(f, tipo_fila='artista', grupo='artista', artista=f['nombre'])
    return base


def _fila_limpia(fid, f):
    if not isinstance(f, dict):
        return None
    out = {k: f[k] for k in _CAMPOS_FILA if k in f}
    for k, v in list(out.items()):
        if isinstance(v, str):
            out[k] = v[:400]
    tipo_fila = 'artista' if fid.startswith('ar|') else 'album'
    grupo = f.get('grupo') if f.get('grupo') in ('album', 'joyita', 'artista') else (
        'artista' if tipo_fila == 'artista' else ('joyita' if f.get('tipo') in ('en_vivo', 'ep') else 'album'))
    out.update(id=fid, tipo_fila=tipo_fila, grupo=grupo)
    if tipo_fila == 'artista':
        out.setdefault('artista', out.get('nombre'))
        out.setdefault('nombre', out.get('artista'))
    if not out.get('artista') or (tipo_fila == 'album' and not out.get('titulo')):
        return None
    return out


def leer_revision(ruta):
    """La revisión acumulada: {'revisiones': [...], 'items': {id: …}, 'extras': {id: …}}. Las revisiones de cada
    género se suman (antes la última reemplazaba a la anterior: Niko perdió la de Rock al generar Glam, 30-11-2026)."""
    try:
        with open(ruta) as f:
            r = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(r.get('items'), list):                    # formato del 29-11-2026: una sola revisión
        r = {'revisiones': [{'importado': r.get('importado'), 'generos': r.get('generos'), 'resumen': r.get('resumen')}],
             'items': {it['id']: it for it in r.get('items') or []},
             'extras': {ex['id']: ex for ex in r.get('extras') or []}}
    r.setdefault('revisiones', [])
    r.setdefault('items', {})
    r.setdefault('extras', {})
    return r


def importar(ruta_revision, datos, gen=None):
    """Suma la revisión de Claude a lo ya revisado. Cada decisión guarda los datos de su fila (de la revisión o de
    la última generación), así no depende del listado que esté generado en ese momento. → (n_items, n_extras)."""
    if not isinstance(datos, dict) or datos.get('formato') != FORMATO_REVISION:
        raise ValueError(f'No es una revisión de «Te falta» (falta "formato": "{FORMATO_REVISION}")')
    base = _filas_de(gen) if gen is not None else {}
    items, extras = {}, {}
    for it in datos.get('items') or []:
        fid = str((it or {}).get('id') or '') if isinstance(it, dict) else ''
        if not fid.startswith(('al|', 'ar|')) or it.get('decision') not in ('mantener', 'descartar'):
            continue
        fila = _fila_limpia(fid, it.get('fila')) or _fila_limpia(fid, base.get(fid))
        items[fid] = {'id': fid, 'decision': it['decision'], 'prioridad': int(it.get('prioridad') or 2),
                      'nota': str(it.get('nota') or '')[:300], 'fila': fila}
    for ex in datos.get('extras') or []:
        if not isinstance(ex, dict) or ex.get('tipo') not in ('album', 'artista') or not ex.get('artista'):
            continue
        if ex['tipo'] == 'album' and not ex.get('titulo'):
            continue
        fid = id_album(ex['artista'], ex['titulo']) if ex['tipo'] == 'album' else id_artista(ex['artista'])
        extras[fid] = {'id': fid, 'tipo': ex['tipo'], 'artista': str(ex['artista'])[:200],
                       'titulo': str(ex.get('titulo') or '')[:200], 'anio': str(ex.get('anio') or '')[:4] or None,
                       'subtipo': ex.get('subtipo') if ex.get('subtipo') in ('estudio', 'en_vivo', 'ep') else 'estudio',
                       'genero': str(ex.get('genero') or '')[:60] or None,
                       'prioridad': int(ex.get('prioridad') or 2), 'nota': str(ex.get('nota') or '')[:300]}
    if not items and not extras:
        raise ValueError('La revisión no trae decisiones')
    r = leer_revision(ruta_revision) or {'revisiones': [], 'items': {}, 'extras': {}}
    r['formato'] = FORMATO_REVISION
    r['revisiones'].append({'importado': time.time(), 'generos': datos.get('generos'),
                            'resumen': str(datos.get('resumen') or '')[:2000]})
    for fid, it in items.items():
        viejo = r['items'].get(fid)
        if it['fila'] is None and viejo:
            it['fila'] = viejo.get('fila')
        r['items'][fid] = it
    r['extras'].update(extras)
    tmp = ruta_revision + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(r, f, ensure_ascii=False)
    os.replace(tmp, ruta_revision)
    return len(items), len(extras)



_cache_bib = {}


def _biblioteca_cacheada(db):
    """La pantalla consulta cada pocos segundos mientras corre: la biblioteca se relee si music.db cambió o cada 30 s."""
    try:
        clave = (db, os.path.getmtime(db))
    except OSError:
        clave = (db, None)
    if _cache_bib.get('clave') == clave and time.time() - _cache_bib.get('ts', 0) < 30:
        return _cache_bib['artistas']
    con = _con(db)
    try:
        artistas, _sueltos = _biblioteca(con)
    finally:
        con.close()
    _cache_bib.update(clave=clave, ts=time.time(), artistas=artistas)
    return artistas


def lista(db, gen, ruta_revision, ruta_marcas):
    """Filas para la pantalla: todo lo revisado (de todos los géneros) y lo de la última generación que aún no tiene
    decisión, con su estado actual."""
    base = _filas_de(gen)
    rev = leer_revision(ruta_revision)
    marcas = leer_marcas(ruta_marcas)
    artistas = _biblioteca_cacheada(db)
    por_nombre = {_norm(a['nombre']): a for a in artistas.values()}

    def estado(f):
        m = (marcas.get(f['id']) or {}).get('estado')
        if f['tipo_fila'] == 'album':
            a = por_nombre.get(_norm(f['artista']))
            if a and tienes(_norm_album(f['titulo']), a['albumes']):
                return 'conseguido'
        elif _norm(f.get('nombre') or f['artista']) in por_nombre:
            return 'conseguido'
        return m or 'pendiente'

    revisadas, decididos = [], set()
    if rev:
        for fid, it in rev['items'].items():
            decididos.add(fid)
            f = it.get('fila') or base.get(fid)
            if f is None or it['decision'] != 'mantener':
                continue
            revisadas.append(dict(f, prioridad=it['prioridad'], nota=it['nota'], de_claude=False))
        for ex in rev['extras'].values():
            decididos.add(ex['id'])
            if ex['tipo'] == 'album':
                revisadas.append({'id': ex['id'], 'tipo_fila': 'album', 'grupo': 'joyita' if ex['subtipo'] != 'estudio' else 'album',
                                  'artista': ex['artista'], 'titulo': ex['titulo'], 'anio': ex['anio'],
                                  'tipo': ex['subtipo'], 'genero': ex['genero'], 'prioridad': ex['prioridad'],
                                  'nota': ex['nota'], 'de_claude': True})
            else:
                revisadas.append({'id': ex['id'], 'tipo_fila': 'artista', 'grupo': 'artista', 'artista': ex['artista'],
                                  'nombre': ex['artista'], 'genero': ex['genero'], 'prioridad': ex['prioridad'],
                                  'nota': ex['nota'], 'de_claude': True, 'discos': [], 'porque': []})
        revisadas.sort(key=lambda f: (f['prioridad'], -(f.get('puntaje') or 0)))
    for f in revisadas:
        f['estado'] = estado(f)
    sin_revisar = [f for fid, f in base.items() if fid not in decididos]
    for f in sin_revisar:
        f['estado'] = estado(f)

    avance = defaultdict(lambda: [0, 0])
    for f in revisadas:
        if f['estado'] == 'descartado':
            continue
        g = f.get('genero') or 'Sin género'
        avance[g][1] += 1
        if f['estado'] in ('conseguido', 'tengo'):
            avance[g][0] += 1
    resumen_rev = None
    if rev and rev['revisiones']:
        ultima = rev['revisiones'][-1]
        generos = []
        for r in rev['revisiones']:
            for g in r.get('generos') or []:
                if g not in generos:
                    generos.append(g)
        resumen_rev = {'importado': ultima.get('importado'), 'resumen': ultima.get('resumen'), 'generos': generos}
    return {'revision': resumen_rev, 'revisadas': revisadas, 'sin_revisar': sin_revisar,
            'avance': [{'genero': g, 'conseguidos': v[0], 'total': v[1]} for g, v in sorted(avance.items())]}
