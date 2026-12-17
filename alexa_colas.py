"""Colas de reproducción de Alexa guardadas en el servidor (17-12-2026).

Hasta ahora la cola viajaba dentro del token de AudioPlayer (máx. 40 pistas, sin aleatorio a mitad de camino,
sin repetir). Ahora cada pedido crea una cola acá y el token solo lleva {cola, posición, pista}: la Lambda le
pregunta al servidor cuál sigue. Eso permite:

- aleatorio / repetir cola / repetir canción / modo infinito, cambiables mientras suena;
- búsqueda directa en la biblioteca (artista, disco o canción, sin IA);
- «más de este artista».

Las funciones reciben la conexión y devuelven dicts listos para jsonify; las rutas viven en app.py.
"""

import difflib
import json
import random
import re
import time
import unicodedata
from datetime import datetime, timezone

from listas_curadas import norm, titulo_base

MAX_COLAS_POR_USUARIO = 30
REPETIR = ('no', 'cola', 'una')

_TABLA = '''
CREATE TABLE IF NOT EXISTS alexa_colas (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL,
    origen         TEXT NOT NULL,
    titulo         TEXT,
    ids_orig       TEXT NOT NULL,
    ids            TEXT NOT NULL,
    aleatorio      INTEGER NOT NULL DEFAULT 0,
    repetir        TEXT NOT NULL DEFAULT 'cola',
    infinito       INTEGER NOT NULL DEFAULT 0,
    creada_at      TEXT NOT NULL,
    actualizada_at TEXT NOT NULL
)'''


def _ahora():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def asegurar_tabla(conn):
    conn.execute(_TABLA)
    conn.execute('CREATE INDEX IF NOT EXISTS idx_alexa_colas_user ON alexa_colas (user_id, id)')


def _existe(conn, tabla):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tabla,)).fetchone() is not None


# ── Pistas ────────────────────────────────────────────────────────────────

_SQL_PISTA = '''SELECT t.id, t.title, CASE WHEN LENGTH(TRIM(t.artist)) > 0 THEN TRIM(t.artist) ELSE ar.name END AS artist_name,
                       a.name AS album_name, a.cover_path
                FROM tracks t LEFT JOIN albums a ON t.album_id = a.id LEFT JOIN artists ar ON a.artist_id = ar.id
                WHERE t.id = ?'''


def pista(conn, track_id, cover_fn):
    r = conn.execute(_SQL_PISTA, (track_id,)).fetchone()
    if not r:
        return {'id': track_id}
    return {'id': r['id'], 'title': r['title'], 'artist_name': r['artist_name'], 'album_name': r['album_name'],
            'cover_url': cover_fn(r['cover_path']) if r['cover_path'] else ''}


def _sin_repetidos(ids):
    vistos, out = set(), []
    for i in ids:
        if i not in vistos:
            vistos.add(i)
            out.append(i)
    return out


# ── Colas ─────────────────────────────────────────────────────────────────

def _leer(conn, uid, cola_id):
    r = conn.execute('SELECT * FROM alexa_colas WHERE id = ? AND user_id = ?', (cola_id, uid)).fetchone()
    if not r:
        return None
    c = dict(r)
    c['ids'] = json.loads(c['ids'])
    c['ids_orig'] = json.loads(c['ids_orig'])
    return c


def _guardar(conn, c):
    conn.execute('UPDATE alexa_colas SET ids = ?, ids_orig = ?, aleatorio = ?, repetir = ?, infinito = ?, '
                 'actualizada_at = ? WHERE id = ?',
                 (json.dumps(c['ids']), json.dumps(c['ids_orig']), int(bool(c['aleatorio'])), c['repetir'],
                  int(bool(c['infinito'])), _ahora(), c['id']))
    conn.commit()


def _modos(c):
    return {'aleatorio': bool(c['aleatorio']), 'repetir': c['repetir'], 'infinito': bool(c['infinito'])}


def _respuesta(conn, c, i, cover_fn, **extra):
    out = {'cola': c['id'], 'i': i, 'total': len(c['ids']), 'titulo': c['titulo'], 'origen': c['origen'],
           'track': pista(conn, c['ids'][i], cover_fn), **_modos(c)}
    out.update(extra)
    return out


def crear(conn, uid, ids, origen, titulo, cover_fn, aleatorio=False, repetir='cola', infinito=False, **extra):
    """Cola nueva; si aleatorio, desordenada completa (cualquiera puede quedar primera: las demás vienen después)."""
    asegurar_tabla(conn)
    ids = _sin_repetidos([int(i) for i in ids if i is not None])
    if not ids:
        return None
    orden = ids[:]
    if aleatorio:
        random.shuffle(orden)
    ahora = _ahora()
    cur = conn.execute('INSERT INTO alexa_colas (user_id, origen, titulo, ids_orig, ids, aleatorio, repetir, infinito, '
                       'creada_at, actualizada_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                       (uid, origen, titulo, json.dumps(ids), json.dumps(orden), int(bool(aleatorio)),
                        repetir if repetir in REPETIR else 'cola', int(bool(infinito)), ahora, ahora))
    conn.execute('DELETE FROM alexa_colas WHERE user_id = ? AND id NOT IN '
                 '(SELECT id FROM alexa_colas WHERE user_id = ? ORDER BY id DESC LIMIT ?)',
                 (uid, uid, MAX_COLAS_POR_USUARIO))
    conn.commit()
    return _respuesta(conn, _leer(conn, uid, cur.lastrowid), 0, cover_fn, **extra)


def _posicion(ids, i, t):
    if isinstance(i, int) and 0 <= i < len(ids) and (t is None or ids[i] == t):
        return i
    if t is not None and t in ids:
        return ids.index(t)
    return None


def _calcular(conn, uid, c, p, paso, auto):
    """Índice de la pista que sigue a p (paso 1) o la anterior (paso -1). None = no hay."""
    n = len(c['ids'])
    if paso == 0:
        return p
    if auto and c['repetir'] == 'una':
        return p
    nuevo = p + paso
    if paso < 0:
        if nuevo >= 0:
            return nuevo
        return n - 1 if c['repetir'] == 'cola' and n > 1 else None
    if nuevo < n:
        return nuevo
    if c['infinito']:
        mas = similares(conn, uid, c['ids'])
        if mas:
            c['ids'] += mas
            _guardar(conn, c)
            return nuevo
    if c['repetir'] in ('cola', 'una'):
        if c['aleatorio'] and n > 2:            # vuelta nueva, otro orden
            ultima = c['ids'][-1]
            resto = [x for x in c['ids'] if x != ultima]
            random.shuffle(resto)
            c['ids'] = resto + [ultima]         # la que acaba de sonar queda al final de la vuelta nueva
            _guardar(conn, c)
        return 0
    return None


def avanzar(conn, uid, cola_id, i, t, paso, auto, cover_fn):
    """La pista en la posición relativa `paso` a la actual (i, t). auto=True: la pide AudioPlayer al terminar
    una pista (respeta «repetir canción»); False: «siguiente»/«anterior» del usuario (siempre se mueve)."""
    asegurar_tabla(conn)
    c = _leer(conn, uid, cola_id)
    if not c:
        return {'error': 'not_found'}
    p = _posicion(c['ids'], i, t)
    if p is None:
        p = min(max(i or 0, 0), len(c['ids']) - 1)
    nuevo = _calcular(conn, uid, c, p, paso, auto)
    if nuevo is None:
        return {'cola': c['id'], 'fin': True, **_modos(c)}
    return _respuesta(conn, c, nuevo, cover_fn)


def cambiar_modo(conn, uid, cola_id, i, t, cover_fn, aleatorio=None, repetir=None, infinito=None):
    """Cambia modos sin cortar la pista actual. Devuelve la posición (puede cambiar) de la actual y la siguiente,
    para que la Lambda reemplace lo que Alexa ya tenía encolado."""
    asegurar_tabla(conn)
    c = _leer(conn, uid, cola_id)
    if not c:
        return {'error': 'not_found'}
    p = _posicion(c['ids'], i, t)
    if p is None:
        return {'error': 'not_found'}
    actual = c['ids'][p]
    if aleatorio is not None and bool(aleatorio) != bool(c['aleatorio']):
        c['aleatorio'] = bool(aleatorio)
        if aleatorio:
            resto = c['ids'][p + 1:]
            random.shuffle(resto)
            c['ids'] = c['ids'][:p + 1] + resto
        else:                                   # orden original, siguiendo desde la actual
            base = c['ids_orig'] + [x for x in c['ids'] if x not in set(c['ids_orig'])]
            c['ids'] = base
            p = base.index(actual)
    if repetir in REPETIR:
        c['repetir'] = repetir
    if infinito is not None:
        c['infinito'] = bool(infinito)
    _guardar(conn, c)
    sig = _calcular(conn, uid, c, p, 1, True)
    out = {'cola': c['id'], 'i': p, 'track': pista(conn, actual, cover_fn), 'total': len(c['ids']), **_modos(c)}
    if sig is not None:
        out['siguiente'] = {'i': sig, 'track': pista(conn, c['ids'][sig], cover_fn)}
    return out


def estado(conn, uid, cola_id, i, t, cover_fn):
    asegurar_tabla(conn)
    c = _leer(conn, uid, cola_id)
    if not c:
        return {'error': 'not_found'}
    p = _posicion(c['ids'], i, t)
    if p is None:
        p = 0
    return _respuesta(conn, c, p, cover_fn)


# ── Música parecida (modo infinito) ─────────────────────────────────────────

def similares(conn, uid, ids_cola, k=25):
    """Pistas de la biblioteca parecidas a las últimas de la cola (mismos géneros y artistas), que no estén ya."""
    semilla = ids_cola[-12:]
    if not semilla:
        return []
    ph = ','.join('?' * len(semilla))
    hay_meta = _existe(conn, 'track_meta')
    genero = 'COALESCE(tm.genre_primary, t.genre)' if hay_meta else 't.genre'
    join_meta = 'LEFT JOIN track_meta tm ON tm.track_id = t.id' if hay_meta else ''
    filas = conn.execute(f'''SELECT {genero} AS g, a.artist_id AS ar FROM tracks t
                             LEFT JOIN albums a ON a.id = t.album_id {join_meta} WHERE t.id IN ({ph})''',
                         semilla).fetchall()
    generos = [r['g'] for r in filas if r['g']]
    artistas = [r['ar'] for r in filas if r['ar']]
    ya = set(ids_cola)
    candidatos = []
    if artistas:
        aph = ','.join('?' * len(set(artistas)))
        candidatos += [('artista', r['id'], r['title']) for r in conn.execute(
            f'SELECT t.id, t.title FROM tracks t JOIN albums a ON a.id = t.album_id WHERE a.artist_id IN ({aph}) '
            f'ORDER BY RANDOM() LIMIT 300', list(set(artistas))).fetchall()]
    if generos:
        gph = ','.join('?' * len(set(generos)))
        candidatos += [('genero', r['id'], r['title']) for r in conn.execute(
            f'SELECT t.id, t.title FROM tracks t {join_meta} WHERE {genero} IN ({gph}) ORDER BY RANDOM() LIMIT 600',
            list(set(generos))).fetchall()]
    # títulos ya presentes (evita otra versión de la misma canción)
    titulos = set()
    if ya:
        lista = list(ya)
        for j in range(0, len(lista), 500):
            parte = lista[j:j + 500]
            titulos |= {titulo_base(r['title']) for r in conn.execute(
                f'SELECT title FROM tracks WHERE id IN ({",".join("?" * len(parte))})', parte).fetchall()}
    por_tipo = {'artista': [], 'genero': []}
    for tipo, tid, tit in candidatos:
        tb = titulo_base(tit)
        if tid in ya or tb in titulos:
            continue
        ya.add(tid)
        titulos.add(tb)
        por_tipo[tipo].append(tid)
    # ~1/3 de los mismos artistas, el resto del género; mezclado
    n_art = min(len(por_tipo['artista']), k // 3) if por_tipo['genero'] else len(por_tipo['artista'])
    out = por_tipo['artista'][:n_art] + por_tipo['genero'][:k - n_art]
    if len(out) < k:
        out += por_tipo['artista'][n_art:n_art + (k - len(out))]
    random.shuffle(out)
    return out[:k]


# ── Búsqueda directa ─────────────────────────────────────────────────────────

_ALEATORIO = re.compile(r'\b(?:(?:de forma|en forma|de manera|en modo|en|modo)\s+)?(?:aleatori[ao]s?|random|mezclad[ao]s?|'
                        r'desordenad[ao]s?|shuffle)\b|\baleatoriamente\b')
_VERBOS = re.compile(r'^(?:(?:por favor|alexa|quiero|me gustaria|puedes|podrias|dale play a|dale play|play|pon(?:me|er)?|'
                     r'reproduc(?:e|i|ir|eme)|toca(?:r|me)?|busca(?:r|me)?|coloca(?:me)?|escuch(?:ar|emos|a)|oir|'
                     r'quiero escuchar|quiero oir|un poco de|a)\s+)+')
_PISTA = re.compile(r'^(?:la |una )?(?:cancion|canciones|tema|pista|track|single)\s+(?:llamada\s+|que se llama\s+)?')
_ALBUM = re.compile(r'^(?:el |un )?(?:disco|album|cd|lp|vinilo)\s+(?:completo\s+)?(?:llamado\s+|que se llama\s+)?')
_ARTISTA = re.compile(r'^(?:(?:las |unas |algunas )?(?:canciones|temas|exitos|hits)|(?:la |algo de |un poco de )?musica|'
                      r'algo|lo mejor|lo ultimo|los discos|los albumes|discos|albumes|grandes exitos)\s+(?:de|del)\s+')


def _plano(s):
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9& ]+', ' ', s)


def interpretar(consulta):
    """«pon de forma aleatoria el disco thriller» → ('thriller', 'album', True)."""
    t = ' '.join(_plano(consulta).split())
    aleatorio = bool(_ALEATORIO.search(t))
    t = ' '.join(_ALEATORIO.sub(' ', t).split())
    t = _VERBOS.sub('', t).strip()
    tipo = None
    for nombre, rx in (('artista', _ARTISTA), ('pista', _PISTA), ('album', _ALBUM)):
        m = rx.match(t)
        if m:
            # «el disco de soda stereo» = discos del artista
            resto = t[m.end():].strip()
            if nombre == 'album' and resto.startswith(('de ', 'del ')):
                tipo, t = 'artista', re.sub(r'^(de|del)\s+', '', resto)
            else:
                tipo, t = nombre, resto
            break
    t = re.sub(r'^(?:el|la|los|las)\s+(?=\S+\s)', '', t) if tipo != 'artista' else t
    return t.strip(), tipo, aleatorio


def _sim(a, b):
    """0..1: qué tan bien la frase `a` (lo dicho) describe el nombre `b` (ambos ya normalizados)."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    qa, nb = a.split(), b.split()

    def par(x, y):
        if x == y:
            return 1.0
        if len(x) >= 4 and len(y) >= 4 and (x.startswith(y) or y.startswith(x)):
            return 0.85
        r = difflib.SequenceMatcher(None, x, y).ratio()
        return r * 0.85 if r >= 0.75 and min(len(x), len(y)) >= 4 else 0.0

    cubre_a = sum(max(par(x, y) for y in nb) for x in qa) / len(qa)
    cubre_b = sum(max(par(y, x) for x in qa) for y in nb) / len(nb)
    entero = difflib.SequenceMatcher(None, a, b).ratio()
    return max(0.6 * cubre_a + 0.4 * cubre_b, entero * 0.95 if entero >= 0.8 else 0.0) * 0.98


_cache = {'t': 0, 'artistas': [], 'albumes': []}


def _catalogo(conn):
    if time.time() - _cache['t'] > 600:
        _cache['artistas'] = [(r['id'], r['name'], norm(r['name'])) for r in conn.execute(
            'SELECT ar.id, ar.name FROM artists ar WHERE EXISTS (SELECT 1 FROM albums al WHERE al.artist_id = ar.id)')]
        _cache['albumes'] = [(r['id'], r['name'], titulo_base(r['name']), r['artist_id'], norm(r['artist_name'] or ''))
                             for r in conn.execute('SELECT al.id, al.name, al.artist_id, ar.name AS artist_name '
                                                   'FROM albums al LEFT JOIN artists ar ON ar.id = al.artist_id')]
        _cache['t'] = time.time()
    return _cache['artistas'], _cache['albumes']


def _divisiones(t):
    """«persiana americana de soda stereo» → [('persiana americana', 'soda stereo')]."""
    pal = t.split()
    return [(' '.join(pal[:k]), ' '.join(pal[k + 1:])) for k, w in enumerate(pal)
            if w in ('de', 'del') and 0 < k < len(pal) - 1]


def buscar(conn, consulta):
    """Mejor coincidencia en la biblioteca: {'tipo': artista|album|pista, 'id', 'nombre', 'artista', 'puntaje'} o None."""
    t, tipo, _ = interpretar(consulta)
    q = norm(t)
    if not q:
        return None
    artistas, albumes = _catalogo(conn)
    divs = [(norm(a), norm(b)) for a, b in _divisiones(t)]
    opciones = []

    mejor_ar = max(((_sim(q, n), i, nom) for i, nom, n in artistas), default=(0, None, None))
    opciones.append((mejor_ar[0], 'artista', mejor_ar[1], mejor_ar[2], mejor_ar[2]))

    mejor_al = (0, None, None, None)
    for aid, nom, n, _arid, arn in albumes:
        s = _sim(q, n)
        for x, y in divs:
            sy = _sim(y, arn)
            if sy >= 0.8:
                s = max(s, 0.65 * _sim(x, n) + 0.35 * sy)
        if s > mejor_al[0] or (s == mejor_al[0] and mejor_al[1] and len(nom) < len(mejor_al[2])):
            mejor_al = (s, aid, nom, arn)
    if mejor_al[1]:
        artista_al = conn.execute('SELECT ar.name FROM albums al LEFT JOIN artists ar ON ar.id = al.artist_id '
                                  'WHERE al.id = ?', (mejor_al[1],)).fetchone()
        opciones.append((mejor_al[0], 'album', mejor_al[1], mejor_al[2], artista_al['name'] if artista_al else ''))

    # pistas: candidatas por las palabras más largas del título
    palabras = sorted({w for w in (divs[0][0] if divs else q).split() + q.split() if len(w) >= 3}, key=len, reverse=True)[:3]
    cand = {}
    for w in palabras:
        for r in conn.execute('''SELECT t.id, t.title, CASE WHEN LENGTH(TRIM(t.artist)) > 0 THEN TRIM(t.artist) ELSE ar.name END AS art
                                 FROM tracks t LEFT JOIN albums a ON a.id = t.album_id LEFT JOIN artists ar ON ar.id = a.artist_id
                                 WHERE t.title LIKE ? LIMIT 400''', (f'%{w}%',)):
            cand[r['id']] = r
    mejor_tr = (0, None, None, None)
    for r in cand.values():
        n = titulo_base(r['title'])
        s = _sim(q, n)
        for x, y in divs:
            sy = _sim(y, norm(r['art'] or ''))
            if sy >= 0.8:
                s = max(s, 0.65 * _sim(x, n) + 0.35 * sy + 0.02)
        if s > mejor_tr[0]:
            mejor_tr = (s, r['id'], r['title'], r['art'])
    if mejor_tr[1]:
        opciones.append((mejor_tr[0], 'pista', mejor_tr[1], mejor_tr[2], mejor_tr[3]))

    if tipo:
        opciones = [(s if o == tipo else s * 0.7, o, i, nom, art) for s, o, i, nom, art in opciones]
    opciones = [o for o in opciones if o[2] is not None]
    if not opciones:
        return None
    mejor = max(o[0] for o in opciones)
    if mejor < 0.6:
        return None
    prioridad = {'artista': 0, 'album': 1, 'pista': 2}
    s, o, i, nom, art = min((x for x in opciones if x[0] >= mejor - 0.04), key=lambda x: prioridad[x[1]])
    return {'tipo': o, 'id': i, 'nombre': nom, 'artista': art, 'puntaje': round(s, 3)}


def _preferencia_album(conn):
    if _existe(conn, 'album_tipo'):
        return ('LEFT JOIN album_tipo atp ON atp.path = a.path',
                "CASE atp.tipo WHEN 'studio' THEN 0 WHEN 'ep' THEN 1 WHEN 'live' THEN 4 WHEN 'otros' THEN 3 ELSE 2 END")
    return '', '0'


def ids_album(conn, album_id):
    return [r['id'] for r in conn.execute(
        'SELECT id FROM tracks WHERE album_id = ? ORDER BY CAST(COALESCE(disc_number, 1) AS INTEGER), '
        'CAST(track_number AS INTEGER), id', (album_id,))]


def ids_artista(conn, artista_id=None, nombre=None):
    """Canciones del artista (por álbum o por la etiqueta de la pista), una versión por título: la de estudio."""
    if artista_id is None and nombre:
        r = conn.execute('SELECT id FROM artists WHERE name = ? COLLATE NOCASE', (nombre,)).fetchone()
        artista_id = r['id'] if r else None
    if nombre is None and artista_id is not None:
        r = conn.execute('SELECT name FROM artists WHERE id = ?', (artista_id,)).fetchone()
        nombre = r['name'] if r else None
    join, pref = _preferencia_album(conn)
    filas = conn.execute(f'''SELECT t.id, t.title FROM tracks t JOIN albums a ON a.id = t.album_id {join}
                             WHERE a.artist_id = ? OR TRIM(t.artist) = ? COLLATE NOCASE
                             ORDER BY {pref}, a.year, a.id''', (artista_id or -1, nombre or '')).fetchall()
    vistos, out = set(), []
    for r in filas:
        tb = titulo_base(r['title'])
        if tb and tb not in vistos:
            vistos.add(tb)
            out.append(r['id'])
    return out, nombre


def artista_de_pista(conn, track_id):
    r = conn.execute('''SELECT a.artist_id, CASE WHEN LENGTH(TRIM(t.artist)) > 0 THEN TRIM(t.artist) ELSE ar.name END AS nombre
                        FROM tracks t LEFT JOIN albums a ON a.id = t.album_id LEFT JOIN artists ar ON ar.id = a.artist_id
                        WHERE t.id = ?''', (track_id,)).fetchone()
    if not r:
        return None, None
    # si la etiqueta de la pista coincide con un artista de la biblioteca, ese; si no, el del álbum
    ar = conn.execute('SELECT id, name FROM artists WHERE name = ? COLLATE NOCASE', (r['nombre'] or '',)).fetchone()
    return (ar['id'], ar['name']) if ar else (r['artist_id'], r['nombre'])
