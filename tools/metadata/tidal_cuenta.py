#!/usr/bin/env python3
"""
Cuenta de Tidal de la Ingesta (Ajustes → Cuentas de tiendas), en dos pasos y sin terminal.

Hace lo mismo que «tidal_calidad.py ALBUM --login-pkce», pero partido para la interfaz web:

  python3 tidal_cuenta.py inicio        → {"ok": true, "url": "https://login.tidal.com/…"}
                                          guarda el verificador PKCE en ~/.config/orbyte/tidal_pkce_pendiente.json
  python3 tidal_cuenta.py terminar      ← la dirección de la página «Oops» por stdin (no por argumento: así no
                                          queda a la vista en la lista de procesos)
                                        → {"ok": true, "email": …, "pais": …, "plan": …, "calidad": …, "prueba": …}
                                          guarda la sesión en ~/.config/orbyte/tidal_pkce.json (la misma que usan
                                          tidal_pkce.py y tidal_sesion.py)
  python3 tidal_cuenta.py estado        → {"ok": true, "conectada": …, "email": …, "pais": …, "plan": …, …}
  python3 tidal_cuenta.py desconectar   → borra la sesión PKCE

Se corre con el Python de tidal-dl-ng (el que tiene tidalapi). Nunca imprime tokens. Siempre responde una
línea JSON, también si falla.
"""
import json
import os
import sys
import time
from pathlib import Path

PKCE = Path(os.path.expanduser('~/.config/orbyte/tidal_pkce.json'))
PENDIENTE = Path(os.path.expanduser('~/.config/orbyte/tidal_pkce_pendiente.json'))
VIGENCIA_PENDIENTE = 15 * 60          # segundos para completar el inicio de sesión en el navegador


def responder(**d):
    print(json.dumps(d, ensure_ascii=False))
    return 0 if d.get('ok') else 1


def _privado(ruta):
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.touch(mode=0o600, exist_ok=True)
    os.chmod(ruta, 0o600)


def _info(s, prueba=False):
    """Cuenta, país, plan y mejor calidad de la sesión (sin tokens)."""
    out = {'pais': getattr(s, 'country_code', None), 'pkce': bool(getattr(s, 'is_pkce', False))}
    u = getattr(s, 'user', None)
    out['email'] = getattr(u, 'email', None) or getattr(u, 'username', None)
    try:
        sub = s.request.request('GET', f'users/{u.id}/subscription').json()
        out['plan'] = (sub.get('subscription') or {}).get('type')
        out['calidad'] = sub.get('highestSoundQuality')
    except Exception:  # noqa: BLE001 — el plan es informativo
        pass
    if prueba:
        out['prueba'] = _prueba(s)
    return out


def _prueba(s):
    """Lo que Tidal entrega de verdad a esta sesión, con la primera pista de un álbum conocido en Hi-Res."""
    try:
        import tidalapi
        res = s.search('Random Access Memories Daft Punk', models=[tidalapi.album.Album], limit=1)
        albumes = res.get('albums') if isinstance(res, dict) else getattr(res, 'albums', None)
        pista = albumes[0].tracks(limit=1)[0]
        st = pista.get_stream()
        return {'calidad': str(getattr(st, 'audio_quality', '') or ''), 'bits': getattr(st, 'bit_depth', None),
                'frecuencia': getattr(st, 'sample_rate', None)}
    except Exception as e:  # noqa: BLE001
        return {'error': type(e).__name__}


def inicio(tidalapi):
    s = tidalapi.Session()
    url = s.pkce_login_url()
    _privado(PENDIENTE)
    with PENDIENTE.open('w', encoding='utf-8') as f:
        json.dump({'code_verifier': s.config.code_verifier, 'client_unique_key': s.config.client_unique_key,
                   'creado': time.time()}, f)
    return responder(ok=True, url=url, vigencia_min=VIGENCIA_PENDIENTE // 60)


def terminar(tidalapi):
    url = (sys.stdin.read() or '').strip()
    if not url.startswith('https://') or 'code=' not in url:
        return responder(ok=False, error='Esa no parece la dirección de la página de error de Tidal: debe empezar '
                                         'con https:// y traer «code=». Cópiala completa desde la barra del navegador.')
    try:
        with PENDIENTE.open(encoding='utf-8') as f:
            p = json.load(f)
    except Exception:  # noqa: BLE001
        return responder(ok=False, error='No hay un inicio de sesión en curso: vuelve a tocar «Conectar».')
    if time.time() - (p.get('creado') or 0) > VIGENCIA_PENDIENTE:
        PENDIENTE.unlink(missing_ok=True)
        return responder(ok=False, error='El inicio de sesión venció (15 min): vuelve a tocar «Conectar».')
    s = tidalapi.Session()
    s.config.code_verifier = p['code_verifier']
    s.config.client_unique_key = p['client_unique_key']
    try:
        token = s.pkce_get_auth_token(url)
        s.process_auth_token(token, is_pkce_token=True)
    except Exception as e:  # noqa: BLE001
        return responder(ok=False, error='Tidal no aceptó el código (cada enlace sirve una sola vez y por pocos '
                                         f'minutos): vuelve a tocar «Conectar». Detalle: {type(e).__name__}')
    _privado(PKCE)
    s.save_session_to_file(PKCE)
    os.chmod(PKCE, 0o600)
    PENDIENTE.unlink(missing_ok=True)
    return responder(ok=True, conectada=True, **_info(s, prueba=True))


def estado(tidalapi):
    if not PKCE.is_file():
        dispositivo = any(Path(os.path.expanduser(f'~/.config/{d}/token.json')).is_file()
                          for d in ('tidal_dl_ng-dev', 'tidal_dl_ng'))
        return responder(ok=True, conectada=False, configurada=False, dispositivo=dispositivo)
    s = tidalapi.Session()
    try:
        ok = s.load_session_from_file(PKCE)
    except Exception as e:  # noqa: BLE001
        return responder(ok=True, conectada=False, configurada=True, error=f'{type(e).__name__}')
    if not ok:
        return responder(ok=True, conectada=False, configurada=True,
                         error='Tidal rechazó la sesión guardada (venció o se cerró desde otra parte)')
    s.save_session_to_file(PKCE)              # deja guardado el token renovado, como tidal_sesion.py
    os.chmod(PKCE, 0o600)
    return responder(ok=True, conectada=True, configurada=True, **_info(s))


def desconectar(_tidalapi):
    PKCE.unlink(missing_ok=True)
    PENDIENTE.unlink(missing_ok=True)
    return responder(ok=True, conectada=False)


def main():
    accion = sys.argv[1] if len(sys.argv) > 1 else ''
    acciones = {'inicio': inicio, 'terminar': terminar, 'estado': estado, 'desconectar': desconectar}
    if accion not in acciones:
        return responder(ok=False, error='uso: tidal_cuenta.py inicio|terminar|estado|desconectar')
    try:
        import tidalapi
    except ImportError:
        return responder(ok=False, error='Este Python no tiene tidalapi: usa el de tidal-dl-ng')
    try:
        return acciones[accion](tidalapi)
    except Exception as e:  # noqa: BLE001 — siempre una línea JSON, sin tokens
        return responder(ok=False, error=f'{type(e).__name__}: {str(e)[:200]}')


if __name__ == '__main__':
    sys.exit(main())
