"""
Listas curadas (11-12-2026): tops por género, estilo o tema que se arman en conversación y se guardan como
listas/<slug>.json en el repo. Este módulo las lee, revisa contra music.db qué canciones hay y cuáles faltan,
y elige la mejor versión de cada una para armar la playlist.

Lo usan el servidor (editor de Descubrir del admin), la Ingesta (página «Listas», para buscar lo que falta) y
tools/lista_curada.py (terminal). Solo lee la base.

Formato de listas/<slug>.json:
  {"titulo": "...", "descripcion": "...", "etiquetas": ["Rock", ...],
   "items": [{"artista": "...", "titulo": "...", "album": "...", "anio": 1987,
              "alias": ["otro nombre del artista"], "otros_titulos": ["otra forma del título"]}, ...]}

Una canción cuenta como encontrada si hay una pista con ese título (sin «Remastered», paréntesis, « - Live»…)
cuyo artista (de la pista, del álbum o de la carpeta) es el de la lista o uno de sus alias, como palabra completa.
"""
import json
import os
import re
import threading
import time
import unicodedata

CARPETA = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'listas')
_SLUG = re.compile(r'^[a-z0-9][a-z0-9-]{0,80}$')

# Pistas que no son la versión de estudio (en el título de la pista o del álbum).
_VARIANTE = re.compile(r'\b(live|en vivo|en directo|unplugged|acoustic|acustic|acústic|demo|remix|mix|karaoke|'
                       r'instrumental|acapella|a cappella|edit|version|versión|rehearsal|session|bbc)\b', re.I)
# Álbumes recopilatorios.
_RECOPILATORIO = re.compile(r'\b(greatest|best of|the best|hits|collection|essential|anthology|gold|masters|'
                            r'definitive|ultimate|platinum|singles|love songs|ballads|power ballads|various|'
                            r'compilation|grandes exitos|lo mejor)\b', re.I)


def norm(s):
    """minúsculas, sin tildes, sin puntuación, & → and, sin «the» inicial."""
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    s = s.replace('&', ' and ').replace("'", '').replace('’', '')
    s = re.sub(r'[^a-z0-9]+', ' ', s).strip()
    return re.sub(r'^the ', '', s)


def titulo_base(s):
    """Quita paréntesis/corchetes y colas « - Remastered 2011», « - Live»…"""
    s = re.sub(r'[\(\[][^\)\]]*[\)\]]', ' ', s or '')
    s = re.split(r'\s+[-–—/]\s+', s)[0]
    return norm(s)


def _variantes_titulo(item):
    vs = set()
    for t in [item.get('titulo')] + list(item.get('otros_titulos') or []):
        vs |= {titulo_base(t), norm(t)}
    return {v for v in vs if v}


# ─────────────────────────── listas ───────────────────────────

def slugs():
    try:
        return sorted(f[:-5] for f in os.listdir(CARPETA) if f.endswith('.json') and _SLUG.match(f[:-5]))
    except FileNotFoundError:
        return []


def leer(slug):
    """La lista o None. Valida lo mínimo para no romper si un archivo viene mal."""
    if not _SLUG.match(slug or ''):
        return None
    try:
        with open(os.path.join(CARPETA, slug + '.json'), encoding='utf-8') as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    items = [i for i in (d.get('items') or []) if isinstance(i, dict) and i.get('artista') and i.get('titulo')]
    return {'slug': slug, 'titulo': d.get('titulo') or slug, 'descripcion': d.get('descripcion') or '',
            'etiquetas': [str(e) for e in (d.get('etiquetas') or [])][:8], 'items': items}


# ─────────────────────────── cobertura ───────────────────────────

_cache = {}               # clave → (hora, resultado)
_lock = threading.Lock()
VIGENCIA = 60             # segundos: la Ingesta y el editor ven lo nuevo casi al tiro


def _indice(conn):
    """título normalizado → [pistas]. Se arma una vez por consulta (o por minuto, con la caché)."""
    filas = conn.execute(
        'SELECT t.id, t.title, t.artist, t.album_artist, ar.name, al.name, al.id, '
        'COALESCE(t.sample_rate, 0), COALESCE(t.bit_depth, 0), COALESCE(t.duration, 0) '
        'FROM tracks t LEFT JOIN albums al ON al.id = t.album_id LEFT JOIN artists ar ON ar.id = al.artist_id'
    ).fetchall()
    por_titulo = {}
    for tid, titulo, art_p, art_a, art_c, album, album_id, sr, bd, dur in filas:
        p = {'track_id': tid, 'titulo': titulo or '', 'album': album or '', 'album_id': album_id,
             'artistas': ' / '.join(x for x in dict.fromkeys([art_p, art_a, art_c]) if x),
             'sample_rate': sr or 0, 'bit_depth': bd or 0, 'duracion': dur or 0}
        for clave in {titulo_base(titulo), norm(titulo)}:
            if clave:
                por_titulo.setdefault(clave, []).append(p)
    return por_titulo


def _puntaje(item, p):
    """Menor es mejor: álbum original → estudio → recopilatorio → en vivo/variante; luego mejor calidad."""
    alb = norm(p['album'])
    original = titulo_base(item.get('album') or '')
    if _VARIANTE.search(p['titulo']) or _VARIANTE.search(p['album']):
        nivel = 3
    elif original and (alb == original or alb.startswith(original + ' ') or original in alb) and not _RECOPILATORIO.search(p['album']):
        nivel = 0
    elif _RECOPILATORIO.search(p['album']):
        nivel = 2
    else:
        nivel = 1
    return (nivel, -(p['bit_depth'] or 0), -(p['sample_rate'] or 0), p['track_id'])


def _artista_coincide(item, artistas):
    texto = f' {norm(artistas)} '
    return any(n and f' {n} ' in texto for n in (norm(x) for x in [item['artista']] + list(item.get('alias') or [])))


def cobertura(conn, slug, indice=None):
    """{'lista', 'total', 'tienes': [...], 'faltan': [...]} con la versión elegida de cada encontrada.

    tienes[i] = {pos, artista, titulo, album_original, anio, track_id, album, album_id, otras}
    faltan[i] = {pos, artista, titulo, album_original, anio, solo_otros: [«artista — álbum»]}
    """
    lista = leer(slug)
    if not lista:
        return None
    try:
        mtime = os.path.getmtime(os.path.join(CARPETA, slug + '.json'))
    except OSError:
        mtime = 0
    with _lock:
        hit = _cache.get((slug, mtime))
        if hit and time.time() - hit[0] < VIGENCIA:
            return hit[1]
    por_titulo = indice if indice is not None else _indice(conn)
    tienes, faltan = [], []
    for pos, item in enumerate(lista['items']):
        candidatos, vistos = [], set()
        for v in _variantes_titulo(item):
            for p in por_titulo.get(v, []):
                if p['track_id'] not in vistos:
                    vistos.add(p['track_id'])
                    candidatos.append(p)
        propios = [p for p in candidatos if _artista_coincide(item, p['artistas'])]
        base = {'pos': pos, 'artista': item['artista'], 'titulo': item['titulo'],
                'album_original': item.get('album') or '', 'anio': item.get('anio')}
        if propios:
            propios.sort(key=lambda p: _puntaje(item, p))
            mejor = propios[0]
            tienes.append(dict(base, track_id=mejor['track_id'], album=mejor['album'], album_id=mejor['album_id'],
                               duracion=mejor['duracion'], otras=len(propios) - 1))
        else:
            faltan.append(dict(base, solo_otros=sorted({f"{p['artistas']} — {p['album']}" for p in candidatos})[:3]))
    res = {'lista': {k: lista[k] for k in ('slug', 'titulo', 'descripcion', 'etiquetas')},
           'total': len(lista['items']), 'tienes': tienes, 'faltan': faltan}
    with _lock:
        _cache[(slug, mtime)] = (time.time(), res)
    return res


def resumen_todas(conn):
    """[{slug, titulo, descripcion, etiquetas, total, tienes, faltan}] de todas las listas (un solo índice)."""
    indice = None
    out = []
    for s in slugs():
        lista = leer(s)
        if not lista:
            continue
        try:
            mtime = os.path.getmtime(os.path.join(CARPETA, s + '.json'))
        except OSError:
            mtime = 0
        with _lock:
            hit = _cache.get((s, mtime))
        if hit and time.time() - hit[0] < VIGENCIA:
            c = hit[1]
        else:
            if indice is None:
                indice = _indice(conn)
            c = cobertura(conn, s, indice=indice)
        out.append(dict(c['lista'], total=c['total'], tienes=len(c['tienes']), faltan=len(c['faltan'])))
    return out


def olvidar():
    """Vacía la caché (después de agregar música, para ver lo nuevo sin esperar el minuto)."""
    with _lock:
        _cache.clear()
