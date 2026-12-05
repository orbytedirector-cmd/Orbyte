"""
Orbyte Ingesta — cuentas de Tidal y Qobuz desde Ajustes (05-12-2026).

  · Tidal: inicio de sesión PKCE por navegador en dos pasos (tools/metadata/tidal_cuenta.py, con el Python de
    tidal-dl-ng). La sesión queda en ~/.config/orbyte/tidal_pkce.json, la misma que usan la búsqueda y las descargas.
  · Qobuz: solo para buscar y comparar versiones. Se guarda en ~/.config/orbyte/qobuz.json (0600), por correo y
    contraseña (se guarda el MD5, como pide la API) o por ID de usuario y token de la sesión web. No se toca la
    configuración de streamrip.

Nada de esto devuelve ni registra tokens o contraseñas. Un hilo revisa las dos sesiones cada 30 minutos: si una
configurada deja de funcionar, avisa una vez (Avisos) y la Bandeja muestra un aviso hasta que vuelva.
"""
import hashlib
import json
import logging
import os
import subprocess
import threading
import time

from . import tienda

log = logging.getLogger('ingesta')
INTERVALO = 30 * 60
_estado = {}                     # servicio → {'configurada', 'conectada', 'error', 'ts', ...}
_lock = threading.Lock()


# ─────────────────────────── Tidal ───────────────────────────

def _tidal(accion, entrada=None, timeout=90):
    try:
        r = subprocess.run([tienda.python_tidal(), os.path.join(tienda.SCRIPTS, 'tidal_cuenta.py'), accion],
                           input=entrada if entrada is not None else '', capture_output=True, text=True,
                           timeout=timeout, env=tienda._entorno())
        lineas = (r.stdout or '').strip().splitlines()
        return json.loads(lineas[-1]) if lineas else {'ok': False, 'error': 'tidal_cuenta.py no respondió'}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'Tidal no respondió a tiempo'}
    except Exception as e:  # noqa: BLE001
        return {'ok': False, 'error': type(e).__name__}


def tidal_inicio():
    return _tidal('inicio')


def tidal_terminar(url_oops):
    d = _tidal('terminar', entrada=(url_oops or '').strip() + '\n', timeout=120)
    if d.get('ok'):
        _aplicar_tidal()
        _guardar('tidal', {'configurada': True, 'conectada': True, 'error': None})
    return d


def _aplicar_tidal():
    """Deja la sesión nueva en el token.json de tidal-dl-ng (descargas) y rehace el cliente de búsqueda."""
    try:
        subprocess.run([tienda.python_tidal(), os.path.join(tienda.SCRIPTS, 'tidal_pkce.py'), 'renovar'],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, env=tienda._entorno())
    except Exception as e:  # noqa: BLE001 — se reintenta antes de cada descarga
        log.warning('Tidal: no se pudo pasar la sesión nueva a tidal-dl-ng (%s)', type(e).__name__)
    tienda.olvidar('tidal')


def tidal_estado():
    d = _tidal('estado')
    if d.get('ok'):
        _guardar('tidal', {'configurada': bool(d.get('configurada')), 'conectada': bool(d.get('conectada')),
                           'error': d.get('error')})
    return d


def tidal_desconectar():
    d = _tidal('desconectar')
    tienda.olvidar('tidal')
    _guardar('tidal', {'configurada': False, 'conectada': False, 'error': None})
    return d


# ─────────────────────────── Qobuz ───────────────────────────

def _escribir_privado(ruta, datos):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    tmp = ruta + '.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(datos, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, ruta)


def qobuz_guardar(modo, usuario, secreto):
    """Guarda la cuenta y la prueba. Si Qobuz la rechaza, deja la anterior como estaba."""
    modo = 'token' if modo == 'token' else 'correo'
    usuario, secreto = (usuario or '').strip(), (secreto or '').strip()
    if not usuario or not secreto:
        return {'ok': False, 'error': 'Faltan datos: ' + ('ID de usuario y token' if modo == 'token'
                                                          else 'correo y contraseña')}
    if modo == 'correo':
        secreto = hashlib.md5(secreto.encode('utf-8')).hexdigest()      # la API de Qobuz pide el MD5
    anterior = tienda.cuenta_qobuz()
    _escribir_privado(tienda.QOBUZ_ORBYTE, {'modo': modo, 'usuario': usuario, 'secreto': secreto,
                                            'guardado': time.time()})
    d = qobuz_estado(probar=True, avisar=False)          # un dato mal escrito no es una sesión caída
    if not d.get('conectada'):
        if anterior:
            _escribir_privado(tienda.QOBUZ_ORBYTE, anterior)
        else:
            os.remove(tienda.QOBUZ_ORBYTE)
        tienda.olvidar('qobuz')
        tienda.Qobuz._sesiones = {}
        error = (d.get('error') or 'Qobuz no aceptó los datos').split(': actualízala en Ajustes')[0]
        qobuz_estado(probar=bool(anterior), avisar=False)          # el estado vuelve a ser el de la cuenta que quedó
        d = {'ok': False, 'error': error + (' (no se guardó; queda la cuenta anterior)' if anterior else ' (no se guardó)')}
    return d


def qobuz_estado(probar=False, avisar=True):
    propia = tienda.cuenta_qobuz()
    configurada = bool(propia or (tienda.config_rip().get('qobuz') or {}).get('password_or_token'))
    out = {'ok': True, 'configurada': configurada, 'origen': 'ajustes' if propia else ('streamrip' if configurada else None),
           'modo': (propia or {}).get('modo'), 'usuario': (propia or {}).get('usuario')}   # correo o ID de usuario: no son secretos
    if not configurada:
        out['conectada'] = False
        _guardar('qobuz', {'configurada': False, 'conectada': False, 'error': None}, avisar)
        return out
    if probar:
        tienda.olvidar('qobuz')
        tienda.Qobuz._sesiones = {}
    try:
        c = tienda.cliente('qobuz')
        if probar:
            c.buscar_albumes('Kind of Blue', limite=1)
        out.update(conectada=True, **{k: v for k, v in (getattr(c, 'info', None) or {}).items() if v})
    except Exception as e:  # noqa: BLE001
        tienda.olvidar('qobuz')
        out.update(conectada=False, error=str(e) if isinstance(e, tienda.FalloTienda) else
                   f'Qobuz no respondió ({type(e).__name__})')
    _guardar('qobuz', {'configurada': True, 'conectada': out['conectada'], 'error': out.get('error')}, avisar)
    return out


def qobuz_borrar():
    try:
        os.remove(tienda.QOBUZ_ORBYTE)
    except FileNotFoundError:
        pass
    tienda.olvidar('qobuz')
    tienda.Qobuz._sesiones = {}
    return qobuz_estado()


# ─────────────────────────── vigilancia y avisos ───────────────────────────

NOMBRES = {'tidal': 'Tidal', 'qobuz': 'Qobuz'}
_avisar = None


def _guardar(servicio, nuevo, avisar=True):
    with _lock:
        previo = _estado.get(servicio) or {}
        nuevo = dict(nuevo, ts=time.time())
        caida = nuevo.get('configurada') and not nuevo.get('conectada')
        if caida and avisar and not previo.get('avisada') and _avisar:
            try:
                _avisar('error', f'La sesión de {NOMBRES[servicio]} dejó de funcionar',
                        (nuevo.get('error') or '') + ' · Revísala en Ajustes → Cuentas de tiendas.')
            except Exception:  # noqa: BLE001
                pass
        nuevo['avisada'] = bool(caida and (previo.get('avisada') or (avisar and _avisar)))
        _estado[servicio] = nuevo


def caidas():
    """Servicios configurados cuya sesión falló en la última revisión (para el aviso de la Bandeja)."""
    with _lock:
        return [{'servicio': s, 'nombre': NOMBRES[s], 'error': e.get('error')}
                for s, e in _estado.items() if e.get('configurada') and not e.get('conectada')]


def _bucle():
    time.sleep(90)                      # que el servicio termine de arrancar
    while True:
        for nombre, revisar in (('tidal', tidal_estado), ('qobuz', lambda: qobuz_estado(probar=True))):
            try:
                revisar()
            except Exception as e:  # noqa: BLE001
                log.warning('Cuentas: la revisión de %s falló (%s)', nombre, type(e).__name__)
        time.sleep(INTERVALO)


def iniciar(avisar_fn):
    global _avisar
    _avisar = avisar_fn
    threading.Thread(target=_bucle, name='cuentas', daemon=True).start()
