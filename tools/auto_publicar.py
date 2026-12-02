#!/usr/bin/env python3
"""Publicación automática de las apps (01-12-2026).

Lo corre cada 15 minutos el temporizador orbyte-autopublicar.timer (ver
tools/systemd/). En cada vuelta:

  1. iPhone: si la release ipa-main de Orbyte-iOS trae un build más nuevo
     que el publicado, baja Orbyte.ipa y lo publica (publicar_ipa.py).
  2. Windows / Linux: lo mismo con las releases dev-windows / dev-linux de
     Orbyte-Desktop (publicar_desktop.py).
  3. Android: si Orbyte-Android tiene commits nuevos en main, git pull,
     compila (./gradlew :app:assembleDebug) y publica (publicar_apk.py).
     Se compila aquí, con la llave de siempre (~/.android/debug.keystore).

Las notas de cada versión salen del título del commit (o del PR, si es un
merge). Todo queda en logs/auto_publicar.log.

Uso a mano:
  python3 tools/auto_publicar.py            # una vuelta
  python3 tools/auto_publicar.py --estado   # qué publicaría ahora, sin hacer nada
  python3 tools/auto_publicar.py --solo ios|windows|linux|android

Configuración opcional en ~/.config/orbyte/autopublicar.env (KEY=valor):
  ANDROID_DIR   (por defecto ~/dev/Orbyte-Android-Root/Orbyte-Android)
  ARTIFACT_DIR  (por defecto ~/orbyte-artifact)
  JAVA_HOME     (si gradle no encuentra Java)
GitHub: usa la sesión de `gh` de este usuario. Si `gh` guarda la sesión en
el llavero del escritorio (no disponible para un servicio), el registro lo
dice y hay que iniciar sesión con `gh auth login --insecure-storage`.
"""
import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(RAIZ, 'tools')
LOG = os.path.join(RAIZ, 'logs', 'auto_publicar.log')
ESTADO = os.path.expanduser('~/.config/orbyte/autopublicar.json')
CONFIG = os.path.expanduser('~/.config/orbyte/autopublicar.env')
OWNER = 'orbytedirector-cmd'


def log(msg):
    linea = f'{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}'
    print(linea, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, 'a', encoding='utf-8') as fh:
            fh.write(linea + '\n')
    except OSError:
        pass


def cargar_config():
    if not os.path.exists(CONFIG):
        return
    for linea in open(CONFIG, encoding='utf-8', errors='replace'):
        linea = linea.strip()
        if linea and not linea.startswith('#') and '=' in linea:
            k, v = linea.split('=', 1)
            os.environ.setdefault(k.strip(), os.path.expanduser(v.strip().strip('"').strip("'")))


def leer_estado():
    try:
        with open(ESTADO, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def guardar_estado(e):
    os.makedirs(os.path.dirname(ESTADO), exist_ok=True)
    with open(ESTADO + '.tmp', 'w', encoding='utf-8') as fh:
        json.dump(e, fh, indent=2)
    os.replace(ESTADO + '.tmp', ESTADO)


def modulo(nombre):
    spec = importlib.util.spec_from_file_location(nombre, os.path.join(TOOLS, nombre + '.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def correr(cmd, cwd=None, timeout=900):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout or '') + (r.stderr or '')


def gh_json(ruta):
    code, out = correr(['gh', 'api', ruta], timeout=60)
    if code != 0:
        raise RuntimeError(out.strip()[-300:])
    return json.loads(out)


def notas_de_commit(repo, sha):
    """Título del commit; si es un merge de PR, el título del PR (2.ª línea)."""
    try:
        msg = gh_json(f'repos/{OWNER}/{repo}/commits/{sha}')['commit']['message']
    except Exception:  # noqa: BLE001 - sin notas no se deja de publicar
        return ''
    lineas = [l.strip() for l in msg.splitlines() if l.strip()]
    if not lineas:
        return ''
    if lineas[0].startswith('Merge pull request') and len(lineas) > 1:
        return lineas[1][:200]
    return lineas[0][:200]


def bajar(repo, tag, asset, destino_dir):
    os.makedirs(destino_dir, exist_ok=True)
    code, out = correr(['gh', 'release', 'download', tag, '-R', f'{OWNER}/{repo}', '-p', asset,
                        '-D', destino_dir, '--clobber'], timeout=900)
    if code != 0:
        raise RuntimeError(out.strip()[-300:])
    return os.path.join(destino_dir, asset)


def publicar(script, archivo, notas):
    code, out = correr([sys.executable, os.path.join(TOOLS, script), archivo, notas], cwd=RAIZ, timeout=600)
    for l in out.strip().splitlines()[-3:]:
        log('   ' + l)
    return code == 0


# ------------------------------------------------------------------ iPhone

def revisar_ios(solo_mirar, artefactos):
    rel = gh_json(f'repos/{OWNER}/Orbyte-iOS/releases/tags/ipa-main')
    m = re.search(r'Build (\d+)(?: de ([0-9a-f]{7,40}))?', rel.get('body') or '')
    if not m:
        log('iPhone: la release ipa-main no dice «Build N»; se salta')
        return
    build, sha = int(m.group(1)), m.group(2)
    ipa = modulo('publicar_ipa')
    actual = ipa.leer_ficha()
    pub = ipa.numero(actual['build']) if actual else 0
    if build <= pub:
        return
    log(f'iPhone: build {build} disponible (publicado: {pub or "ninguno"})')
    if solo_mirar:
        return
    archivo = bajar('Orbyte-iOS', 'ipa-main', 'Orbyte.ipa', artefactos)
    notas = notas_de_commit('Orbyte-iOS', sha) if sha else ''
    log('iPhone: ' + ('publicado' if publicar('publicar_ipa.py', archivo, notas) else 'NO se pudo publicar'))


# ------------------------------------------------------------------ Desktop

def revisar_desktop(plataforma, solo_mirar, artefactos):
    rel = gh_json(f'repos/{OWNER}/Orbyte-Desktop/releases/tags/dev-{plataforma}')
    patron = r'Orbyte-Setup-.*\.exe$' if plataforma == 'windows' else r'Orbyte-.*-x86_64\.AppImage$'
    asset = next((a['name'] for a in rel.get('assets') or [] if re.search(patron, a['name'])), None)
    if not asset:
        log(f'{plataforma}: la release no trae el instalador; se salta')
        return
    desk = modulo('publicar_desktop')
    nueva = desk.numero(asset)
    actual = desk.leer_ficha(plataforma)
    pub = desk.numero(actual['version']) if actual else None
    if not nueva or (pub and nueva <= pub):
        return
    log(f'{plataforma}: {asset} disponible (publicada: {actual["version"] if actual else "ninguna"})')
    if solo_mirar:
        return
    archivo = bajar('Orbyte-Desktop', f'dev-{plataforma}', asset, artefactos)
    m = re.search(r'\(([0-9a-f]{40})\)', rel.get('body') or '')
    notas = notas_de_commit('Orbyte-Desktop', m.group(1)) if m else ''
    log(f'{plataforma}: ' + ('publicada' if publicar('publicar_desktop.py', archivo, notas) else 'NO se pudo publicar'))


# ------------------------------------------------------------------ Android

def _sdk_valido(ruta):
    return bool(ruta) and os.path.isdir(os.path.join(ruta, 'platforms')) or \
        bool(ruta) and os.path.isdir(os.path.join(ruta, 'build-tools'))


def asegurar_sdk(repo):
    """El servicio no carga la configuración de la terminal (fish/bash), así
    que ANDROID_HOME puede no estar: se busca el SDK donde suele quedar o en
    esa configuración. True si gradle va a encontrarlo."""
    props = os.path.join(repo, 'local.properties')
    if os.path.exists(props) and 'sdk.dir' in open(props, encoding='utf-8', errors='replace').read():
        return True
    for var in ('ANDROID_HOME', 'ANDROID_SDK_ROOT'):
        if _sdk_valido(os.environ.get(var)):
            os.environ['ANDROID_HOME'] = os.environ[var]
            return True
    candidatos = []
    for conf in ('~/.config/fish/config.fish', '~/.bashrc', '~/.profile', '~/.bash_profile', '~/.zshrc'):
        ruta = os.path.expanduser(conf)
        if os.path.exists(ruta):
            for linea in open(ruta, encoding='utf-8', errors='replace'):
                m = re.search(r'ANDROID_(?:HOME|SDK_ROOT)[=\s]+["\']?([^"\'\s;]+)', linea)
                if m:
                    candidatos.append(m.group(1).replace('$HOME', os.path.expanduser('~')))
    candidatos += ['~/Android/Sdk', '~/Android/sdk', '~/android-sdk', '~/Android', '/opt/android-sdk',
                   '/usr/lib/android-sdk', '/opt/android-sdk-linux']
    for c in candidatos:
        c = os.path.expanduser(c)
        if _sdk_valido(c):
            os.environ['ANDROID_HOME'] = c
            log(f'Android: SDK encontrado en {c}')
            return True
    log('Android: no encuentro el SDK de Android. Agrega ANDROID_HOME=<ruta del SDK> a ' + CONFIG)
    return False


def revisar_android(solo_mirar, estado, reintentar=False):
    repo = os.environ.get('ANDROID_DIR') or os.path.expanduser('~/dev/Orbyte-Android-Root/Orbyte-Android')
    if not os.path.isdir(os.path.join(repo, '.git')):
        log(f'Android: no encuentro el repo en {repo} (ANDROID_DIR); se salta')
        return
    code, out = correr(['git', 'fetch', '-q', 'origin', 'main'], cwd=repo, timeout=180)
    if code != 0:
        log('Android: git fetch falló: ' + out.strip()[-200:])
        return
    _, remoto = correr(['git', 'rev-parse', 'origin/main'], cwd=repo)
    remoto = remoto.strip()
    if remoto == estado.get('android_publicado'):
        return
    if remoto == estado.get('android_fallido') and not reintentar:
        return   # ya falló con este commit: no se recompila cada 15 min (se reintenta con el siguiente)
    # Versión = 100 + commits (app/build.gradle.kts): si ya está publicada, nada que hacer.
    _, n = correr(['git', 'rev-list', '--count', remoto], cwd=repo)
    actual = modulo('publicar_apk').leer_ficha()
    if n.strip().isdigit() and actual and 100 + int(n.strip()) <= int(actual['version_code']):
        estado['android_publicado'] = remoto
        return
    log(f'Android: commit nuevo {remoto[:7]}')
    if solo_mirar:
        return
    code, out = correr(['git', 'pull', '-q', '--ff-only', 'origin', 'main'], cwd=repo, timeout=180)
    if code != 0:
        log('Android: git pull falló (¿cambios locales en el repo?): ' + out.strip()[-200:])
        estado['android_fallido'] = remoto
        return
    if not asegurar_sdk(repo):
        estado['android_fallido'] = remoto
        return
    log('Android: compilando…')
    code, out = correr(['./gradlew', '--no-daemon', ':app:assembleDebug'], cwd=repo, timeout=3600)
    if code != 0:
        log('Android: la compilación falló:')
        for l in out.strip().splitlines()[-15:]:
            log('   ' + l)
        estado['android_fallido'] = remoto
        return
    apk = os.path.join(repo, 'app', 'build', 'outputs', 'apk', 'debug', 'app-debug.apk')
    _, msg = correr(['git', 'log', '-1', '--format=%B', remoto], cwd=repo)
    lineas = [l.strip() for l in msg.splitlines() if l.strip()]
    notas = (lineas[1] if lineas and lineas[0].startswith('Merge pull request') and len(lineas) > 1
             else (lineas[0] if lineas else ''))[:200]
    if publicar('publicar_apk.py', apk, notas):
        log('Android: publicada')
        estado['android_publicado'] = remoto
        estado.pop('android_fallido', None)
    else:
        log('Android: NO se pudo publicar')
        estado['android_fallido'] = remoto


def main():
    ap = argparse.ArgumentParser(description='Publicación automática de las apps de Orbyte')
    ap.add_argument('--estado', action='store_true', help='solo mostrar qué hay para publicar')
    ap.add_argument('--solo', choices=['ios', 'windows', 'linux', 'android'])
    ap.add_argument('--reintentar', action='store_true', help='Android: volver a compilar aunque ya haya fallado con ese commit')
    a = ap.parse_args()
    cargar_config()
    artefactos = os.environ.get('ARTIFACT_DIR') or os.path.expanduser('~/orbyte-artifact')

    code, out = correr(['gh', 'api', 'rate_limit'], timeout=30)
    if code != 0:
        log('GitHub: `gh` no tiene sesión utilizable desde aquí. Si la sesión está en el llavero del '
            'escritorio, ejecuta: gh auth login --insecure-storage')
        if out.strip():
            log('   ' + out.strip().splitlines()[-1])
        sys.exit(1)

    estado = leer_estado()
    tareas = [('ios', lambda: revisar_ios(a.estado, artefactos)),
              ('windows', lambda: revisar_desktop('windows', a.estado, artefactos)),
              ('linux', lambda: revisar_desktop('linux', a.estado, artefactos)),
              ('android', lambda: revisar_android(a.estado, estado, a.reintentar))]
    for nombre, tarea in tareas:
        if a.solo and a.solo != nombre:
            continue
        try:
            tarea()
        except Exception as e:  # noqa: BLE001 - una plataforma que falla no frena a las demás
            log(f'{nombre}: error: {type(e).__name__}: {str(e)[:300]}')
    if not a.estado:
        guardar_estado(estado)


if __name__ == '__main__':
    main()
