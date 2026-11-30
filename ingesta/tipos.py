"""
Orbyte Ingesta — tipo de cada álbum (30-11-2026).

Pedido de Niko: «poder revisar la biblioteca y catalogar los álbumes en Studio, Live, EP + Singles y Otros, y así
cuando buscas un artista en Orbyte tener esos filtros». Decidido con él:

  · Cuatro tipos: studio, live, ep (EP + Singles) y otros (todo lo demás: recopilaciones, bandas sonoras, remixes…).
    Deluxe y remasters son del mismo grupo de MusicBrainz que el original: cuentan como Studio.
  · Nada se clasifica solo. La pasada SUGIERE un tipo con su certeza (segura / probable / revisar) y Niko confirma en
    la Ingesta, artista por artista. Orbyte usa solo lo confirmado; lo demás sale como «Sin clasificar».
  · «Confirmar las seguras de este artista» confirma de una vez las sugerencias seguras que tiene a la vista.
  · Corregir a mano (elegir otro tipo que el sugerido) escribe RELEASETYPE en los archivos (la etiqueta estándar de
    Picard); lo que solo se confirma queda únicamente en la base.

La unidad es la edición (la carpeta del álbum: «CD 1/CD 2» van juntas); en music.db se guarda una fila por cada
álbum de Orbyte (tabla album_tipo, por ruta, como album_version_original), así Orbyte filtra con un JOIN simple y una
reindexación completa no borra nada.

Fuentes de la sugerencia, de más a menos confiable:
  mb_id        el ID de MusicBrainz de los tags (grupo o edición): el tipo exacto
  etiqueta     RELEASETYPE (o «MusicBrainz Album Type») del archivo
  mb_busqueda  MusicBrainz por artista y título; «exacta» si coincide también la cantidad de pistas
  discogs      si con lo anterior no es segura: su formato dice Album / EP / Single / Compilation (no marca los en
               vivo); necesita DISCOGS_TOKEN en el .env (el mismo de la numeración de pistas)
  tidal        solo si MusicBrainz y Discogs no encontraron nada (distingue EP/sencillo de álbum, no un en vivo)
  nombre       pistas del título («Live», «Greatest Hits», «(EP)», «Soundtrack»…)
  duracion     pocas pistas y poco largo → EP; largo de álbum → no es EP
  varios       álbum de Various Artists → Otros
Certeza: segura = el ID de MusicBrainz, o una fuente firme más otra que coincide; probable = una sola fuente firme;
revisar = las fuentes se contradicen, solo hay pistas del nombre o la duración, o no hay nada.
"""
import json
import logging
import os
import re
import sqlite3
import threading
import time

from . import analisis, edicion

log = logging.getLogger('ingesta')

TIPOS = ('studio', 'live', 'ep', 'otros')
NOMBRES = {'studio': 'Studio', 'live': 'Live', 'ep': 'EP + Singles', 'otros': 'Otros'}
RELEASETYPE = {'studio': 'album', 'live': 'album; live', 'ep': 'ep', 'otros': 'other'}

DDL = '''CREATE TABLE IF NOT EXISTS album_tipo (
    path          TEXT PRIMARY KEY,
    tipo          TEXT,
    sugerido      TEXT,
    certeza       TEXT,
    fuentes       TEXT,
    mb_grupo      TEXT,
    firma         TEXT,
    sugerido_en   REAL,
    confirmado_en REAL,
    a_mano        INTEGER DEFAULT 0
)'''

_OTROS_SEC = {'compilation', 'soundtrack', 'remix', 'dj-mix', 'mixtape/street', 'mixtape', 'street', 'demo',
              'interview', 'spokenword', 'audiobook', 'audio drama', 'field recording'}

_LIVE_RE = re.compile(r'\b(live|en vivo|en directo|ao vivo|dal vivo|unplugged|in concert|bootleg)\b', re.I)
_OTROS_RE = re.compile(
    r"\b(greatest hits|best of|the very best|grandes [eé]xitos|lo mejor de|[eé]xitos|anthology|antolog[ií]a|"
    r"the essential|essential|the collection|collection|colecci[oó]n|the singles|singles collection|b-sides|"
    r"rarities|rarezas|soundtrack|banda sonora|original motion picture|music from the|ost|remixe?s|remixed|"
    r"the remixes|demos|tribute|tributo|box set|boxset|the complete|retrospective|gold|hits)\b", re.I)
_EP_RE = re.compile(r'(?:^|[\s(\[\-–])(ep|e\.p\.|single|maxi[- ]single|cd single)(?:[\s)\]]|$)', re.I)

PISTAS_EP, MIN_EP = 6, 30          # hasta 6 pistas y menos de 30 min: tiene largo de EP
PISTAS_ALBUM, MIN_ALBUM = 8, 35    # 8 pistas o 35 min: largo de álbum (no es EP)


def _norm(s):
    return analisis._norm(s or '')


_SUFIJO = re.compile(r"\s+[-–:]\s+.*\b(remaster\w*|deluxe|edition|edición|version|versión|anniversary|expanded|"
                     r"bonus|mono|stereo|reissue)\b.*$", re.I)


def _norm_album(s):
    s = _SUFIJO.sub('', s or '')
    s = re.sub(r'[(\[](?:[^)\]]*(?:remaster|deluxe|edition|edición|version|versión|expanded|anniversary|bonus|mono|'
               r'stereo|reissue|vinyl|vinilo|\d{4})[^)\]]*)[)\]]', ' ', s, flags=re.I)
    return analisis._norm_album(s)


def _parecidos(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    corto, largo = sorted((a, b), key=len)
    return len(corto) >= 6 and largo.startswith(corto + ' ')


def mapear_mb(primario, secundarios):
    """Tipo de Orbyte para un grupo de MusicBrainz (primary-type + secondary-types)."""
    sec = {str(s).lower() for s in secundarios or []}
    prim = (primario or '').lower()
    if 'live' in sec:
        return 'live'
    if sec & _OTROS_SEC:
        return 'otros'
    if prim == 'album':
        return 'studio'
    if prim in ('ep', 'single'):
        return 'ep'
    if prim in ('broadcast', 'other'):
        return 'otros'
    return None


def tipo_de_texto(texto):
    """RELEASETYPE («album; live», «compilation», «ep»…) → tipo, o None si no se entiende."""
    if not texto:
        return None
    partes = [p.strip().lower() for p in re.split(r'[;,/|]+|\s{2,}', str(texto)) if p.strip()]
    partes = [{'mixtape': 'mixtape/street', 'street': 'mixtape/street'}.get(p, p) for p in partes]
    prim = next((p for p in partes if p in ('album', 'ep', 'single', 'broadcast', 'other')), None)
    sec = [p for p in partes if p != prim]
    return mapear_mb(prim or ('album' if sec else None), sec)


# ─────────────────────────── base ───────────────────────────

def asegurar_tabla(con):
    con.execute(DDL)


def _con(db):
    c = sqlite3.connect(db, timeout=60)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA busy_timeout=60000')
    asegurar_tabla(c)
    return c


def _firma(artista, album, n):
    return f'{_norm(artista)}|{_norm_album(album)}|{n or 0}'


def ediciones(con, artist_id=None):
    """Ediciones de la biblioteca (álbumes de Orbyte agrupados por carpeta de álbum), del artista o de todos."""
    filtro, args = ('WHERE al.artist_id=?', (artist_id,)) if artist_id else ('', ())
    filas = con.execute(f'''
        SELECT al.id, al.name, al.year, al.path, al.artist_id, ar.name AS artista,
               COALESCE(al.track_count, (SELECT COUNT(*) FROM tracks t WHERE t.album_id=al.id)) AS n,
               COALESCE(al.total_duration, (SELECT SUM(duration) FROM tracks t WHERE t.album_id=al.id)) AS dur
        FROM albums al JOIN artists ar ON ar.id = al.artist_id {filtro}
        ORDER BY ar.name COLLATE NOCASE, al.path''', args).fetchall()
    eds = {}
    for f in filas:
        if not f['path']:
            continue
        clave = analisis.carpeta_album(f['path'])
        e = eds.get(clave)
        if not e:
            e = eds[clave] = {'clave': clave, 'ids': [], 'rutas': [], 'artist_id': f['artist_id'],
                              'artista': f['artista'], 'album': f['name'], 'anio': f['year'], 'n': 0, 'dur': 0.0}
        e['ids'].append(f['id'])
        e['rutas'].append(f['path'])
        e['n'] += f['n'] or 0
        e['dur'] += f['dur'] or 0
        if len(e['rutas']) > 1 and analisis.dividir_por_disco(os.path.basename(f['path'])) is not None:
            # «Álbum (CD 1)» y «Álbum (CD 2)»: el nombre del álbum sin el disco
            e['album'] = re.sub(r'\s*[(\[]?\s*(?:cd|dis[ck]|disco)\s*\d+\s*[)\]]?\s*$', '', e['album'], flags=re.I) \
                or e['album']
    for e in eds.values():
        e['n_discos'] = len(e['rutas'])
        e['firma'] = _firma(e['artista'], e['album'], e['n'])
    return list(eds.values())


def filas_de(con, rutas):
    if not rutas:
        return {}
    m = ','.join('?' * len(rutas))
    return {r['path']: dict(r) for r in con.execute(f'SELECT * FROM album_tipo WHERE path IN ({m})', list(rutas))}


def todas_las_filas(con):
    return {r['path']: dict(r) for r in con.execute('SELECT * FROM album_tipo')}


def _estado_edicion(e, filas):
    """Suma lo guardado de las filas de una edición (los discos van siempre juntos)."""
    fs = [filas[r] for r in e['rutas'] if r in filas]
    base = next((f for f in fs if f.get('sugerido_en')), fs[0] if fs else {})
    confirmado = next((f['tipo'] for f in fs if f.get('tipo')), None)
    try:
        fuentes = json.loads(base.get('fuentes') or '[]')
    except ValueError:
        fuentes = []
    return {'tipo': confirmado, 'sugerido': base.get('sugerido'), 'certeza': base.get('certeza'),
            'fuentes': fuentes, 'a_mano': any(f.get('a_mano') for f in fs),
            'firma_guardada': base.get('firma'), 'sugerido_en': base.get('sugerido_en'), 'mb_grupo': base.get('mb_grupo'),
            'completo': len(fs) == len(e['rutas'])}


# ─────────────────────────── tags ───────────────────────────

def _primer_audio(con, ids):
    m = ','.join('?' * len(ids))
    r = con.execute(f'SELECT file_path FROM tracks WHERE album_id IN ({m}) AND file_path IS NOT NULL '
                    f'ORDER BY file_path LIMIT 1', list(ids)).fetchone()
    return r[0] if r else None


def _archivos(con, ids):
    m = ','.join('?' * len(ids))
    return [r[0] for r in con.execute(f'SELECT file_path FROM tracks WHERE album_id IN ({m}) AND file_path IS NOT NULL '
                                      f'ORDER BY file_path', list(ids))]


def _lista(v):
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return [x.decode('utf-8', 'replace') if isinstance(x, bytes) else str(x) for x in v]
    if hasattr(v, 'text'):
        return [str(x) for x in v.text]
    return [v.decode('utf-8', 'replace') if isinstance(v, bytes) else str(v)]


def leer_etiquetas(ruta):
    """{'releasetype', 'mb_grupo', 'mbid'} del archivo (lo que haya). Nunca lanza."""
    d = {}
    if not ruta or not os.path.isfile(ruta):
        return d
    try:
        _, crudo = analisis.tags_mutagen(ruta)
        ed = analisis._edicion(crudo)
        for k in ('mbid', 'mb_grupo'):
            if ed.get(k) and re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', ed[k].lower()):
                d[k] = ed[k].lower()
    except Exception:  # noqa: BLE001
        pass
    try:                                       # RELEASETYPE con todos sus valores (Picard escribe uno por tipo)
        f = analisis.abrir_tags(ruta)
        t = getattr(f, 'tags', None)
        vals = []
        if t is not None:
            if hasattr(t, 'getall'):                                   # ID3
                for fr in t.getall('TXXX'):
                    if str(getattr(fr, 'desc', '')).lower() in ('musicbrainz album type', 'releasetype'):
                        vals += _lista(fr)
            else:
                for k, v in list(t.items()):
                    kl = str(k).lower()
                    if kl in ('releasetype', 'musicbrainz_albumtype', 'musicbrainz album type') \
                            or kl.endswith(':musicbrainz album type') or kl.endswith(':releasetype'):
                        vals += _lista(v)
        texto = '; '.join(x.strip() for x in vals if x and x.strip())
        if texto:
            d['releasetype'] = texto[:80]
    except Exception:  # noqa: BLE001
        pass
    return d


def _texto_releasetype(tipo, fuentes):
    """Lo que se escribe en RELEASETYPE: el valor exacto de MusicBrainz si alguna fuente lo trajo para ese tipo."""
    for f in fuentes or []:
        if f.get('tipo') == tipo and f.get('crudo') and tipo_de_texto(f['crudo']) == tipo:
            return f['crudo']
    return RELEASETYPE[tipo]


def escribir_releasetype(ruta, texto):
    """RELEASETYPE (Vorbis/APE), TXXX:MusicBrainz Album Type (ID3) o el átomo de Picard (MP4), como Picard."""
    import io
    import mutagen
    from mutagen.id3 import ID3, ID3NoHeaderError, TXXX
    ext = os.path.splitext(ruta)[1].lower()
    valores = [p.strip() for p in texto.split(';') if p.strip()]

    def id3(t):
        t.delall('TXXX:MusicBrainz Album Type')
        t.delall('TXXX:RELEASETYPE')
        t.add(TXXX(encoding=3, desc='MusicBrainz Album Type', text=valores))

    if ext == '.dff':
        from . import dsd
        datos = dsd.id3_dff(ruta)
        t = ID3(io.BytesIO(datos)) if datos else ID3()
        id3(t)
        b = io.BytesIO()
        t.save(b, v2_version=3)
        dsd.escribir_id3_dff(ruta, b.getvalue())
        return
    if ext in ('.mp3', '.aif', '.aiff', '.aifc', '.wav'):
        if ext == '.mp3':
            try:
                t = ID3(ruta)
            except ID3NoHeaderError:
                t = ID3()
            id3(t)
            t.save(ruta, v2_version=3)
            return
        f = mutagen.File(ruta)
        if f is None:
            raise ValueError('formato no reconocido')
        if f.tags is None:
            f.add_tags()
        id3(f.tags)
        f.save()
        return
    if ext == '.dsf':
        from mutagen.dsf import DSF
        f = DSF(ruta)
        if f.tags is None:
            f.add_tags()
        id3(f.tags)
        f.save()
        return
    if ext in ('.m4a', '.mp4', '.alac'):
        from mutagen.mp4 import MP4, MP4FreeForm
        f = MP4(ruta)
        if f.tags is None:
            f.add_tags()
        f.tags['----:com.apple.iTunes:MusicBrainz Album Type'] = [MP4FreeForm(v.encode('utf-8')) for v in valores]
        f.save()
        return
    f = mutagen.File(ruta)                      # FLAC, OGG/Opus, WavPack, APE…
    if f is None:
        raise ValueError('formato no reconocido')
    if f.tags is None:
        f.add_tags()
    if ext in ('.wv', '.ape', '.mpc', '.tta'):  # APEv2: un solo valor
        f.tags['RELEASETYPE'] = '; '.join(valores)
    else:
        f.tags['RELEASETYPE'] = valores
    f.save()


# ─────────────────────────── fuentes ───────────────────────────

def _detalle_mb(prim, sec):
    return ' + '.join([prim or '?'] + list(sec or []))


def _crudo_mb(prim, sec):
    return '; '.join([(prim or 'album').lower()] + [s.lower() for s in sec or []])


def _mb_id(cliente, etiquetas):
    if etiquetas.get('mb_grupo'):
        g = cliente.mb(f'release-group/{etiquetas["mb_grupo"]}') or {}
    elif etiquetas.get('mbid'):
        g = (cliente.mb(f'release/{etiquetas["mbid"]}', inc='release-groups') or {}).get('release-group') or {}
    else:
        return None
    tipo = mapear_mb(g.get('primary-type'), g.get('secondary-types'))
    if not tipo:
        return None
    return {'fuente': 'mb_id', 'tipo': tipo, 'fuerza': 3, 'grupo': g.get('id'),
            'crudo': _crudo_mb(g.get('primary-type'), g.get('secondary-types')),
            'detalle': f'MusicBrainz, por el ID de los tags: {_detalle_mb(g.get("primary-type"), g.get("secondary-types"))}'}


def _compacto(s):
    """'N Sync, *NSYNC y N-Sync → «nsync» (para comparar artistas escritos distinto)."""
    return _norm(s).replace(' ', '')


def _artistas_de(r):
    nombres = []
    for c in r.get('artist-credit') or []:
        if isinstance(c, dict):
            nombres += [c.get('name'), (c.get('artist') or {}).get('name')]
    return [x for x in nombres if x]


def _mb_buscar(cliente, artista, titulo, n):
    t, a = (titulo or '').replace('"', ' '), (artista or '').replace('"', ' ')
    cands = _mb_candidatos(cliente.buscar(f'release:"{t}" AND artist:"{a}"', limite=25), titulo)
    if not cands:
        # El artista se escribe distinto en MusicBrainz ('N Sync → *NSYNC): solo el título, y el artista debe
        # coincidir sin espacios ni signos
        art = _compacto(artista)
        if len(art) >= 3:
            rels = [r for r in cliente.buscar(f'release:"{t}"', limite=25) or []
                    if any(_compacto(x) == art for x in _artistas_de(r))]
            cands = _mb_candidatos(rels, titulo)
    return _mb_resultado(cands, n)


def _mb_candidatos(rels, titulo):
    objetivo = _norm_album(titulo)
    cands = []
    for r in rels or []:
        if (r.get('score') or 0) < 85 or not _parecidos(_norm_album(r.get('title')), objetivo):
            continue
        g = r.get('release-group') or {}
        tipo = mapear_mb(g.get('primary-type'), g.get('secondary-types'))
        if not tipo:
            continue
        pistas = r.get('track-count') or sum((m.get('track-count') or 0) for m in r.get('media') or [])
        cands.append({'tipo': tipo, 'n': pistas, 'grupo': g.get('id'), 'titulo': r.get('title'),
                      'prim': g.get('primary-type'), 'sec': g.get('secondary-types') or []})
    return cands


def _mb_resultado(cands, n):
    if not cands:
        return None
    exactas = [c for c in cands if n and c['n'] == n]
    base = exactas or cands
    tipos = sorted({c['tipo'] for c in base})
    if len(tipos) > 1:
        return {'fuente': 'mb_busqueda', 'tipo': None, 'fuerza': 0, 'conflicto': tipos,
                'detalle': 'MusicBrainz tiene ese título como ' + ' y '.join(NOMBRES[t] for t in tipos)
                           + (f' (todas con {n} pistas)' if exactas else '')}
    c = base[0]
    grupos = {x['grupo'] for x in base}
    if exactas:
        detalle = f'MusicBrainz: «{c["titulo"]}» · {_detalle_mb(c["prim"], c["sec"])} · {n} pistas, igual que el tuyo'
    else:
        otros = sorted({x['n'] for x in base if x['n']})
        detalle = (f'MusicBrainz: «{c["titulo"]}» · {_detalle_mb(c["prim"], c["sec"])} · '
                   + (f'{"/".join(map(str, otros[:4]))} pistas; el tuyo tiene {n}' if otros else 'sin cantidad de pistas'))
    return {'fuente': 'mb_busqueda', 'tipo': c['tipo'], 'fuerza': 2 if exactas else 1,
            'grupo': c['grupo'] if len(grupos) == 1 else None, 'crudo': _crudo_mb(c['prim'], c['sec']),
            'detalle': detalle}


def _tidal(t, artista, titulo, n):
    d = t._get('search', query=f'{artista} {titulo}', types='ALBUMS', limit=10)
    objetivo, art = _norm_album(titulo), _compacto(artista)
    cands = []
    for a in (d.get('albums') or {}).get('items', []):
        nombres = [(a.get('artist') or {}).get('name')] + [x.get('name') for x in a.get('artists') or []]
        if not any(_compacto(x) == art for x in nombres if x):
            continue
        if not _parecidos(_norm_album(a.get('title')), objetivo):
            continue
        cands.append({'tipo': (a.get('type') or '').upper(), 'n': a.get('numberOfTracks')})
    if not cands:
        return None
    exactas = [c for c in cands if n and c['n'] == n]
    base = exactas or cands
    tipos = {c['tipo'] for c in base}
    if tipos <= {'EP', 'SINGLE'}:
        return {'fuente': 'tidal', 'tipo': 'ep', 'fuerza': 1,
                'detalle': f'Tidal: {"/".join(sorted(tipos))} · {base[0]["n"]} pistas'}
    if tipos <= {'ALBUM'}:
        return {'fuente': 'tidal', 'tipo': '~ep', 'fuerza': 1, 'detalle': f'Tidal: álbum · {base[0]["n"]} pistas'}
    return None


def _discogs():
    """Cliente de Discogs de la numeración (caché y una consulta por segundo), o None sin DISCOGS_TOKEN."""
    try:
        from . import numeracion
        if not numeracion.token_discogs():
            return None
        return numeracion.Discogs(_ruta_cache())
    except Exception as ex:  # noqa: BLE001
        log.info('Tipos · sin Discogs: %s', ex)
        return None


def _ruta_cache():
    try:
        from . import vigilante
        return vigilante.cliente_mb.ruta_cache
    except Exception:  # noqa: BLE001
        return None


def _tipo_discogs(r):
    """Resultado de búsqueda de Discogs → ('otros' | 'ep' | '~ep' | None, formato legible)."""
    desc = [str(x) for x in r.get('format') or []]
    for f in r.get('formats') or []:
        desc += [f.get('name') or ''] + list(f.get('descriptions') or [])
    d = {x.strip().lower() for x in desc if x}
    if 'unofficial release' in d:
        return None, ''
    legible = ', '.join(dict.fromkeys(x for x in desc if x))[:60]
    if 'compilation' in d:
        return 'otros', legible
    if d & {'ep', 'single', 'maxi-single', 'mini-album'}:
        return 'ep', legible
    if d & {'album', 'lp'}:
        return '~ep', legible
    return None, legible


def _dc_buscar(dc, artista, titulo):
    objetivo, art = _norm_album(titulo), _compacto(artista)
    es_varios = _norm(artista) in analisis._ALIAS_VARIOS
    for tipo_busqueda in ('master', 'release'):
        res = (dc._get('database/search', type=tipo_busqueda, per_page=15,
                       artist='Various' if es_varios else artista, release_title=titulo) or {}).get('results') or []
        cands = []
        for r in res:
            completo = r.get('title') or ''
            a, _, t = completo.partition(' - ')
            if not t:
                continue
            a = re.sub(r'\s*\(\d+\)$', '', a.strip())
            if not (es_varios and _compacto(a) in ('various', 'variousartists')) and _compacto(a) != art:
                continue
            if not _parecidos(_norm_album(t), objetivo):
                continue
            tipo, legible = _tipo_discogs(r)
            if tipo:
                cands.append({'tipo': tipo, 'legible': legible, 'titulo': t.strip(), 'anio': r.get('year'),
                              'enlace': 'https://www.discogs.com' + r['uri'] if str(r.get('uri', '')).startswith('/')
                              else None})
        if cands:
            return cands
    return []


def _discogs_voto(dc, e):
    cands = _dc_buscar(dc, e['artista'], e['album'])
    if not cands:
        return None
    tipos = {c['tipo'] for c in cands}
    c = cands[0]
    base = {'fuente': 'discogs', 'fuerza': 1, 'enlace': c['enlace']}
    if len(tipos) > 1:                       # álbum y sencillo con el mismo nombre: Discogs no tiene las pistas
        return dict(base, tipo=None, fuerza=0, detalle='Discogs tiene ese título como ' +
                    ' y '.join(sorted({'Album' if t == '~ep' else NOMBRES[t] for t in tipos})) + ' (no decide)')
    detalle = f'Discogs: «{c["titulo"]}» · {c["legible"]}' + (f' · {c["anio"]}' if c.get('anio') else '')
    if c['tipo'] == '~ep':
        detalle += ' (no marca si es en vivo)'
    return dict(base, tipo=c['tipo'], detalle=detalle)


def _pistas(e):
    """Pistas del nombre, de la duración y de Various Artists (nunca bastan solas)."""
    votos = []
    texto = f'{e["album"]} {os.path.basename(e["clave"])}'
    if _LIVE_RE.search(texto):
        votos.append({'fuente': 'nombre', 'tipo': 'live', 'fuerza': 0,
                      'detalle': f'El nombre dice «{_LIVE_RE.search(texto).group(0)}»'})
    elif _EP_RE.search(e['album'] or ''):
        votos.append({'fuente': 'nombre', 'tipo': 'ep', 'fuerza': 0,
                      'detalle': f'El nombre dice «{_EP_RE.search(e["album"]).group(1)}»'})
    elif _OTROS_RE.search(e['album'] or ''):
        votos.append({'fuente': 'nombre', 'tipo': 'otros', 'fuerza': 0,
                      'detalle': f'El nombre dice «{_OTROS_RE.search(e["album"]).group(0)}»'})
    if _norm(e['artista']) in analisis._ALIAS_VARIOS and not any(v['tipo'] == 'live' for v in votos):
        votos.append({'fuente': 'varios', 'tipo': 'otros', 'fuerza': 0, 'detalle': 'Álbum de varios artistas'})
    minutos = (e['dur'] or 0) / 60
    largo = f'{e["n"]} pistas · {round(minutos)} min'
    if e['n'] and e['n'] <= PISTAS_EP and minutos < MIN_EP:
        votos.append({'fuente': 'duracion', 'tipo': 'ep', 'fuerza': 0, 'detalle': f'{largo}: largo de EP'})
    elif e['n'] >= PISTAS_ALBUM or minutos >= MIN_ALBUM:
        votos.append({'fuente': 'duracion', 'tipo': '~ep', 'fuerza': 0, 'detalle': f'{largo}: largo de álbum'})
    return votos


_ORDEN_FUENTE = {'mb_id': 0, 'etiqueta': 1, 'mb_busqueda': 2, 'discogs': 3, 'tidal': 4, 'nombre': 5, 'varios': 6,
                 'duracion': 7}


def _coincide(voto, tipo):
    if voto.get('tipo') == '~ep':
        return tipo != 'ep'
    return voto.get('tipo') == tipo


def decidir(votos):
    """(sugerido, certeza) a partir de los votos de las fuentes."""
    concretos = [v for v in votos if v.get('tipo') in TIPOS]
    if not concretos:
        return None, 'revisar'
    v0 = min(concretos, key=lambda v: (-v['fuerza'], _ORDEN_FUENTE.get(v['fuente'], 9)))
    sugerido = v0['tipo']
    if any(v.get('conflicto') for v in votos) or any(not _coincide(v, sugerido) for v in votos if v.get('tipo')):
        return sugerido, 'revisar'
    if v0['fuerza'] >= 3:
        return sugerido, 'segura'
    if v0['fuerza'] == 2:
        otros = [v for v in votos if v is not v0 and v.get('tipo') and v['fuente'] != v0['fuente']]
        return sugerido, ('segura' if otros else 'probable')
    if v0['fuerza'] == 1:
        # dos fuentes distintas (MusicBrainz por título, Discogs, Tidal) que dicen lo mismo, sin nada en contra
        otros = [v for v in votos if v is not v0 and v.get('tipo') == sugerido and v['fuerza'] >= 1
                 and v['fuente'] != v0['fuente']]
        return sugerido, ('segura' if otros else 'probable')
    return sugerido, 'revisar'                           # solo pistas del nombre o la duración


def sugerir(e, etiquetas, cliente, discogs=None, mb_activo=True):
    """Sugerencia para una edición → {'sugerido', 'certeza', 'fuentes', 'mb_grupo', 'mb_caido'}.

    Si MusicBrainz no responde (o está en pausa: mb_activo=False) se sigue con Discogs, y la sugerencia queda marcada
    para volver a consultar MusicBrainz en la próxima búsqueda. Lanza edicion.SinRed solo si ninguna fuente en línea
    respondió (sin internet, o MusicBrainz caído y sin Discogs): así no se guardan sugerencias a ciegas."""
    votos = []
    rt = etiquetas.get('releasetype')
    if rt:
        t = tipo_de_texto(rt)
        votos.append({'fuente': 'etiqueta', 'tipo': t, 'fuerza': 2 if t else 0, 'crudo': rt,
                      'detalle': f'Etiqueta RELEASETYPE del archivo: «{rt}»' + ('' if t else ' (no se entiende)')})
    mb, mb_caido = None, None
    if cliente is not None:
        if not mb_activo:
            mb_caido = 'en pausa'
        else:
            try:
                mb = _mb_id(cliente, etiquetas)
                if mb:
                    votos.append(mb)
                else:
                    mb = _mb_buscar(cliente, e['artista'], e['album'], e['n'])
                    if mb:
                        votos.append(mb)
            except edicion.SinRed as ex:
                mb_caido = str(ex) or 'sin respuesta'
    votos += _pistas(e)
    sugerido, certeza = decidir(votos)
    dc_respondio = False
    if discogs and (certeza != 'segura' or mb_caido):
        try:
            dv = _discogs_voto(discogs, e)
            dc_respondio = True
        except Exception as ex:  # noqa: BLE001  (FalloFuente: token rechazado, Discogs caído…)
            log.info('Tipos · Discogs: %s', ex)
            dv = None
        if dv:
            votos.append(dv)
            sugerido, certeza = decidir(votos)
    if mb_caido:
        if not dc_respondio:
            raise edicion.SinRed(mb_caido)
        votos.append({'fuente': 'mb_caido', 'tipo': None, 'fuerza': 0,
                      'detalle': 'MusicBrainz no respondió: se usó Discogs y se vuelve a consultar MusicBrainz '
                                 'en la próxima búsqueda'})
    grupo = next((v.get('grupo') for v in votos if v.get('grupo')), None) or etiquetas.get('mb_grupo')
    votos.sort(key=lambda v: (-v['fuerza'], _ORDEN_FUENTE.get(v['fuente'], 9)))
    return {'sugerido': sugerido, 'certeza': certeza, 'fuentes': votos, 'mb_grupo': grupo, 'mb_caido': bool(mb_caido)}


def guardar_sugerencia(con, e, res):
    ahora = time.time()
    with con:
        for r in e['rutas']:
            con.execute('''INSERT INTO album_tipo (path, sugerido, certeza, fuentes, mb_grupo, firma, sugerido_en)
                           VALUES (?,?,?,?,?,?,?)
                           ON CONFLICT(path) DO UPDATE SET sugerido=excluded.sugerido, certeza=excluded.certeza,
                               fuentes=excluded.fuentes, mb_grupo=excluded.mb_grupo, firma=excluded.firma,
                               sugerido_en=excluded.sugerido_en''',
                        (r, res['sugerido'], res['certeza'], json.dumps(res['fuentes'], ensure_ascii=False),
                         res.get('mb_grupo'), e['firma'], ahora))


def _cliente_tidal():
    try:
        from . import tienda
        return tienda.cliente('tidal')
    except Exception as ex:  # noqa: BLE001
        log.info('Tipos · sin Tidal: %s', ex)
        return None


def _con_mb(res):
    """¿Alguna fuente en línea encontró el álbum? (si no, se prueba Tidal)"""
    return any(f['fuente'] in ('mb_id', 'mb_busqueda', 'discogs') for f in res['fuentes'])


# ─────────────────────────── rutas que cambian ───────────────────────────

def mover_rutas(con, vieja, nueva):
    """La carpeta `vieja` pasó a `nueva` (Editar tags, unificar artistas): las filas la siguen. No confirma."""
    try:
        asegurar_tabla(con)
        vieja, nueva = vieja.rstrip('/'), nueva.rstrip('/')
        for (p,) in con.execute('SELECT path FROM album_tipo WHERE path=? OR path LIKE ?',
                                (vieja, vieja.replace('%', '_') + '/%')).fetchall():
            if p == vieja or p.startswith(vieja + os.sep):
                destino = nueva + p[len(vieja):]
                con.execute('DELETE FROM album_tipo WHERE path=?', (destino,))
                con.execute('UPDATE album_tipo SET path=? WHERE path=?', (destino, p))
    except sqlite3.Error as ex:
        log.warning('Tipos · no se movieron las rutas de %s: %s', vieja, ex)


def recuperar_huerfanas(con, eds):
    """Filas cuya ruta ya no está en Orbyte (carpeta movida por fuera, reindexada con otro nombre…): lo confirmado
    pasa a la edición que tiene la misma firma (artista, álbum y pistas) si es una sola; lo demás se borra."""
    vigentes = {r for e in eds for r in e['rutas']}
    filas = todas_las_filas(con)
    huerfanas = [f for p, f in filas.items() if p not in vigentes]
    if not huerfanas:
        return 0
    por_firma = {}
    for e in eds:
        por_firma.setdefault(e['firma'], []).append(e)
    movidas = 0
    with con:
        for h in huerfanas:
            if h.get('tipo') and h.get('firma'):
                cands = [e for e in por_firma.get(h['firma'], [])
                         if not any((filas.get(r) or {}).get('tipo') for r in e['rutas'])]
                if len(cands) == 1:
                    for r in cands[0]['rutas']:
                        con.execute('''INSERT INTO album_tipo (path, tipo, sugerido, certeza, fuentes, mb_grupo, firma,
                                           sugerido_en, confirmado_en, a_mano) VALUES (?,?,?,?,?,?,?,?,?,?)
                                       ON CONFLICT(path) DO UPDATE SET tipo=excluded.tipo,
                                           confirmado_en=excluded.confirmado_en, a_mano=excluded.a_mano''',
                                    (r, h['tipo'], h.get('sugerido'), h.get('certeza'), h.get('fuentes'),
                                     h.get('mb_grupo'), h['firma'], h.get('sugerido_en'), h.get('confirmado_en'),
                                     h.get('a_mano') or 0))
                        filas[r] = dict(h, path=r)
                    movidas += 1
            con.execute('DELETE FROM album_tipo WHERE path=?', (h['path'],))
    return movidas


# ─────────────────────────── confirmar ───────────────────────────

def _edicion_de(con, clave):
    r = con.execute('SELECT artist_id FROM albums WHERE path=? OR path LIKE ?',
                    (clave, clave.replace('%', '_') + '/%')).fetchone()
    if not r:
        return None
    return next((e for e in ediciones(con, r['artist_id']) if e['clave'] == clave), None)


def confirmar(db, clave, tipo):
    """Confirma el tipo de una edición. Si no es el sugerido (o ya se había escrito antes), escribe RELEASETYPE en
    sus archivos. → {'ok', 'escritos', 'errores', 'edicion'}"""
    if tipo not in TIPOS:
        raise ValueError('Tipo desconocido')
    con = _con(db)
    try:
        e = _edicion_de(con, clave)
        if not e:
            raise ValueError('El álbum ya no está en Orbyte')
        est = _estado_edicion(e, filas_de(con, e['rutas']))
        escribir = tipo != est['sugerido'] or est['a_mano']
        escritos, errores = 0, []
        if escribir:
            texto = _texto_releasetype(tipo, est['fuentes'])
            for ruta in _archivos(con, e['ids']):
                try:
                    escribir_releasetype(ruta, texto)
                    escritos += 1
                except Exception as ex:  # noqa: BLE001
                    errores.append(f'{os.path.basename(ruta)}: {type(ex).__name__}: {ex}')
        ahora = time.time()
        with con:
            for r in e['rutas']:
                con.execute('''INSERT INTO album_tipo (path, tipo, firma, confirmado_en, a_mano) VALUES (?,?,?,?,?)
                               ON CONFLICT(path) DO UPDATE SET tipo=excluded.tipo, confirmado_en=excluded.confirmado_en,
                                   a_mano=MAX(album_tipo.a_mano, excluded.a_mano),
                                   firma=COALESCE(album_tipo.firma, excluded.firma)''',
                            (r, tipo, e['firma'], ahora, 1 if escritos else 0))
        return {'ok': True, 'escritos': escritos, 'errores': errores[:10], 'edicion': vista_edicion(con, e)}
    finally:
        con.close()


def deshacer(db, clave):
    con = _con(db)
    try:
        e = _edicion_de(con, clave)
        if not e:
            raise ValueError('El álbum ya no está en Orbyte')
        with con:
            for r in e['rutas']:
                con.execute('UPDATE album_tipo SET tipo=NULL, confirmado_en=NULL WHERE path=?', (r,))
        return {'ok': True, 'edicion': vista_edicion(con, e)}
    finally:
        con.close()


def confirmar_seguras(db, artist_id, claves=None):
    """Confirma las sugerencias seguras sin confirmar del artista (solo las `claves` que Niko tiene a la vista)."""
    con = _con(db)
    try:
        eds = ediciones(con, artist_id)
        filas = filas_de(con, [r for e in eds for r in e['rutas']])
        ahora, n = time.time(), 0
        with con:
            for e in eds:
                if claves is not None and e['clave'] not in claves:
                    continue
                est = _estado_edicion(e, filas)
                if est['tipo'] or est['certeza'] != 'segura' or est['sugerido'] not in TIPOS \
                        or est['firma_guardada'] != e['firma']:
                    continue
                for r in e['rutas']:
                    con.execute('UPDATE album_tipo SET tipo=?, confirmado_en=? WHERE path=?',
                                (est['sugerido'], ahora, r))
                n += 1
        return n
    finally:
        con.close()


# ─────────────────────────── vistas ───────────────────────────

def _estado_ui(est, e):
    """confirmado · revisar · segura · probable · sin_sugerencia (lo que ve la pantalla)."""
    if est['tipo']:
        return 'confirmado'
    if not est['sugerido_en']:
        return 'sin_sugerencia'
    if est['firma_guardada'] != e['firma']:
        return 'sin_sugerencia'                  # el álbum cambió desde la sugerencia: se busca de nuevo
    if est['certeza'] == 'revisar' or not est['sugerido']:
        return 'revisar'
    return est['certeza']


def vista_edicion(con, e, filas=None):
    est = _estado_edicion(e, filas if filas is not None else filas_de(con, e['rutas']))
    return {'clave': e['clave'], 'id': e['ids'][0], 'ids': e['ids'], 'album': e['album'], 'anio': e['anio'],
            'artista': e['artista'], 'mb_grupo': est['mb_grupo'],
            'mb_pendiente': any(f.get('fuente') == 'mb_caido' for f in est['fuentes']),
            'n': e['n'], 'min': round((e['dur'] or 0) / 60), 'n_discos': e['n_discos'],
            'tipo': est['tipo'], 'sugerido': est['sugerido'], 'certeza': est['certeza'], 'fuentes': est['fuentes'],
            'a_mano': est['a_mano'], 'estado': _estado_ui(est, e)}


def artistas(db):
    """Resumen por artista y total, para la columna de artistas."""
    con = _con(db)
    try:
        eds = ediciones(con)
        filas = todas_las_filas(con)
    finally:
        con.close()
    por, total = {}, {'ediciones': 0, 'confirmado': 0, 'revisar': 0, 'segura': 0, 'probable': 0, 'sin_sugerencia': 0}
    for e in eds:
        a = por.setdefault(e['artist_id'], {'id': e['artist_id'], 'nombre': e['artista'], 'ediciones': 0,
                                             'confirmado': 0, 'revisar': 0, 'segura': 0, 'probable': 0,
                                             'sin_sugerencia': 0})
        est = _estado_ui(_estado_edicion(e, filas), e)
        a['ediciones'] += 1
        a[est] += 1
        total['ediciones'] += 1
        total[est] += 1
    return {'artistas': sorted(por.values(), key=lambda a: a['nombre'].lower()), 'total': total}


def de_artista(db, artist_id):
    con = _con(db)
    try:
        eds = ediciones(con, artist_id)
        filas = filas_de(con, [r for e in eds for r in e['rutas']])
        lista = [vista_edicion(con, e, filas) for e in eds]
        nombre = eds[0]['artista'] if eds else (con.execute('SELECT name FROM artists WHERE id=?', (artist_id,))
                                                .fetchone() or [None])[0]
    finally:
        con.close()
    lista.sort(key=lambda x: (str(x['anio'] or '9999'), x['album'].lower()))
    return {'id': artist_id, 'nombre': nombre, 'ediciones': lista}


# ─────────────────────────── la pasada ───────────────────────────

def _necesita(e, filas, rehacer=False):
    """¿Hay que buscar la sugerencia de esta edición? Lo confirmado nunca se vuelve a buscar."""
    est = _estado_edicion(e, filas)
    if est['tipo']:
        return False
    return (rehacer or not est['completo'] or not est['sugerido_en'] or est['firma_guardada'] != e['firma']
            or any(f.get('fuente') == 'mb_caido' for f in est['fuentes']))


class Pasada:
    """Busca sugerencias en segundo plano, una edición a la vez (MusicBrainz responde una consulta por segundo).

    · Al abrir un artista en la pantalla, sus álbumes sin sugerencia pasan adelante (encolar): si no hay nada
      corriendo se busca solo ese artista; si hay una búsqueda general, se intercala y luego sigue.
    · La búsqueda general recorre la biblioteca saltándose lo confirmado y lo que ya tiene sugerencia vigente.
    """

    def __init__(self, ruta_json):
        self.ruta = ruta_json
        self.lock = threading.Lock()
        self.detener = threading.Event()
        self.hilo = None
        self.cola = []                  # [(artist_id, rehacer)] pedidos desde la pantalla
        self._saliendo = False
        self._pedir_general = False
        self._mb_hasta, self._mb_fallos = 0.0, 0
        self.d = {'estado': None, 'total': 0, 'hechos': 0, 'actual': None, 'inicio': None, 'fin': None,
                  'error': None, 'artista': None, 'general': False, 'recuperadas': 0}
        try:
            with open(self.ruta) as f:
                self.d.update(json.load(f))
            if self.d.get('estado') == 'corriendo':
                self.d['estado'] = 'interrumpido'
        except (OSError, ValueError):
            pass

    def _guardar(self):
        tmp = self.ruta + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(self.d, f, ensure_ascii=False)
        os.replace(tmp, self.ruta)

    def estado(self):
        with self.lock:
            d = dict(self.d)
            d['en_cola'] = [a for a, _ in self.cola]
        d['corriendo'] = self.corriendo()
        return d

    def corriendo(self):
        return bool(self.hilo and self.hilo.is_alive())

    def iniciar(self, db, cliente, artist_id=None, rehacer=False):
        """artist_id: busca ese artista (adelante en la fila si ya hay algo corriendo). Sin artist_id: toda la
        biblioteca (no se puede si ya corre una general). → True si quedó pedido."""
        with self.lock:
            if self.corriendo() and not self._saliendo:
                if artist_id is None:
                    if self.d.get('general'):
                        return False
                    self.d['general'] = True          # lo que corre por artistas sigue con toda la biblioteca
                    self._pedir_general = True
                    return True
                if (artist_id, rehacer) not in self.cola:
                    self.cola.append((artist_id, rehacer))
                return True
        if self.hilo:
            self.hilo.join(timeout=30)                 # estaba terminando: se espera y se parte de nuevo
        self.detener.clear()
        with self.lock:
            self._saliendo = False
            self._pedir_general = artist_id is None
            self.cola = [(artist_id, rehacer)] if artist_id else []
            self.d.update(estado='corriendo', total=0, hechos=0, actual=None, inicio=time.time(), fin=None,
                          error=None, aviso=None, artista=artist_id, general=artist_id is None, recuperadas=0)
        self.hilo = threading.Thread(target=self._correr, args=(db, cliente), daemon=True, name='tipos')
        self.hilo.start()
        return True

    def parar(self):
        self.detener.set()

    ESPERAS = (30, 60, 120, 240, 300, 300, 300)      # ~22 min en total antes de rendirse
    PAUSA_MB = (60, 120, 300, 600)                    # MusicBrainz caído: se le deja descansar y se sigue con Discogs

    def _sugerir_con_paciencia(self, e, con, cliente, dc):
        """MusicBrainz responde 503 cuando la IP de la casa pasa de una consulta por segundo (sumando todo lo que
        consulta desde esa conexión: Picard, otro programa…) o cuando está caído. Entonces se sigue con Discogs y se
        vuelve a probar MusicBrainz cada vez más espaciado (lo resuelto sin él se revisa en la próxima búsqueda).
        Si tampoco responde Discogs (o no hay DISCOGS_TOKEN), se espera y se reintenta el mismo álbum.
        → None si lo detuvieron."""
        for n, espera in enumerate(self.ESPERAS + (None,), 1):
            mb_activo = time.time() >= self._mb_hasta
            try:
                res = sugerir(e, leer_etiquetas(_primer_audio(con, e['ids'])), cliente, dc, mb_activo=mb_activo)
            except edicion.SinRed as ex:
                # ninguna fuente en línea respondió: se espera y se reintenta (probando MusicBrainz otra vez)
                self._mb_hasta = 0.0
                if espera is None:
                    raise
                limita = '503' in str(ex) or '429' in str(ex)
                log.warning('Tipos · MusicBrainz %s; reintento en %s s (%s/%s)', ex, espera, n, len(self.ESPERAS))
                with self.lock:
                    self.d['aviso'] = {'tipo': 'espera', 'limita': limita, 'segundos': espera,
                                       'hasta': time.time() + espera, 'intento': n, 'de': len(self.ESPERAS),
                                       'error': str(ex)[:120], 'discogs': dc is not None}
                if self.detener.wait(espera):
                    return None
                continue
            except Exception as ex:  # noqa: BLE001
                log.warning('Tipos · %s: %s', e['clave'], ex)
                return {'sugerido': None, 'certeza': 'revisar', 'mb_grupo': None,
                        'fuentes': [{'fuente': 'error', 'tipo': None, 'fuerza': 0,
                                     'detalle': f'No se pudo revisar: {type(ex).__name__}: {ex}'}]}
            with self.lock:
                if res.get('mb_caido') and mb_activo:          # recién falló: pausa más larga cada vez
                    pausa = self.PAUSA_MB[min(self._mb_fallos, len(self.PAUSA_MB) - 1)]
                    self._mb_fallos += 1
                    self._mb_hasta = time.time() + pausa
                    self.d['aviso'] = {'tipo': 'mb_pausa', 'segundos': pausa, 'hasta': self._mb_hasta}
                    log.warning('Tipos · MusicBrainz no responde; sigo con Discogs y lo pruebo en %s s', pausa)
                elif not res.get('mb_caido'):
                    self._mb_fallos, self._mb_hasta = 0, 0.0
                    self.d['aviso'] = None
            return res

    def _correr(self, db, cliente):
        tidal = None
        dc = _discogs() if cliente is not None else None
        try:
            con = _con(db)
            try:
                eds = ediciones(con)
                with self.lock:
                    self.d['recuperadas'] = recuperar_huerfanas(con, eds)
                pendientes, hechas, general_cargada = [], set(), False
                while True:
                    if self.detener.is_set():
                        break
                    with self.lock:
                        pedidos, self.cola = self.cola, []
                        cargar_general = self._pedir_general and not general_cargada
                    if cargar_general:                 # toda la biblioteca, al final de la fila
                        filas = todas_las_filas(con)
                        ya = {e['clave'] for e in pendientes}
                        extra = [e for e in ediciones(con) if e['clave'] not in ya and e['clave'] not in hechas
                                 and _necesita(e, filas)]
                        pendientes += extra
                        general_cargada = True
                        with self.lock:
                            self.d['total'] += len(extra)
                    for aid, rehacer in reversed(pedidos):   # el último que abriste va primero
                        eds_a = ediciones(con, aid)
                        filas_a = filas_de(con, [r for e in eds_a for r in e['rutas']])
                        nuevos = [e for e in eds_a if _necesita(e, filas_a, rehacer)
                                  and (rehacer or e['clave'] not in hechas)]
                        claves = {e['clave'] for e in nuevos}
                        quedan = [e for e in pendientes if e['clave'] not in claves]
                        with self.lock:
                            self.d['total'] += len(nuevos) - (len(pendientes) - len(quedan))
                            self.d['artista'] = aid
                        pendientes = nuevos + quedan
                    with self.lock:
                        if not pendientes and not self.cola and not (self._pedir_general and not general_cargada):
                            self._saliendo = True
                            break
                    if not pendientes:
                        continue
                    e = pendientes.pop(0)
                    with self.lock:
                        self.d['actual'] = f'{e["artista"]} — {e["album"]}'
                        self.d['artista_actual'] = e['artist_id']
                    res = self._sugerir_con_paciencia(e, con, cliente, dc)
                    if res is None:                    # lo detuvieron mientras esperaba a MusicBrainz
                        break
                    # Tidal, solo si MusicBrainz no encontró nada (la sesión se abre la primera vez que hace falta)
                    if cliente is not None and not _con_mb(res):
                        if tidal is None:
                            tidal = _cliente_tidal() or False
                        if tidal:
                            res = _con_tidal(res, e, tidal)
                    guardar_sugerencia(con, e, res)
                    hechas.add(e['clave'])
                    with self.lock:
                        self.d['hechos'] += 1
                        if self.d['hechos'] % 25 == 0:
                            self._guardar()
            finally:
                con.close()
            with self.lock:
                self._saliendo = True
                self.d.update(estado='detenido' if self.detener.is_set() else 'listo', fin=time.time(), actual=None,
                              artista_actual=None, aviso=None)
                self.cola = []
                self._guardar()
        except edicion.SinRed as ex:
            msg = ('MusicBrainz siguió rechazando las consultas por más de 20 minutos (error 503: la conexión de la casa '
                   'pasó de una consulta por segundo, o MusicBrainz está caído). Lo hecho quedó guardado; prueba más tarde.'
                   if '503' in str(ex) or '429' in str(ex) else f'Sin conexión con MusicBrainz ({ex})')
            with self.lock:
                self._saliendo = True
                self.cola = []
                self.d.update(estado='error', error=msg, fin=time.time(), actual=None, artista_actual=None, aviso=None)
                self._guardar()
        except Exception as ex:  # noqa: BLE001
            log.exception('Tipos · la búsqueda falló')
            with self.lock:
                self._saliendo = True
                self.cola = []
                self.d.update(estado='error', error=f'{type(ex).__name__}: {ex}', fin=time.time(), actual=None,
                              artista_actual=None)
                self._guardar()


def _con_tidal(res, e, tidal):
    """Suma el voto de Tidal a una sugerencia sin MusicBrainz y vuelve a decidir."""
    try:
        tv = _tidal(tidal, e['artista'], e['album'], e['n'])
    except Exception as ex:  # noqa: BLE001
        log.info('Tipos · Tidal: %s', ex)
        return res
    if not tv:
        return res
    votos = res['fuentes'] + [tv]
    sugerido, certeza = decidir(votos)
    votos.sort(key=lambda v: (-v['fuerza'], _ORDEN_FUENTE.get(v['fuente'], 9)))
    return dict(res, sugerido=sugerido, certeza=certeza, fuentes=votos)


def sugerir_carpeta(db, cliente, carpeta):
    """Sugerencia de un álbum recién llegado a la biblioteca (al terminar su metadata). Nunca lanza."""
    try:
        con = _con(db)
        try:
            clave = analisis.carpeta_album(carpeta)
            e = _edicion_de(con, clave)
            if not e:
                return
            est = _estado_edicion(e, filas_de(con, e['rutas']))
            if est['tipo']:
                return
            try:
                res = sugerir(e, leer_etiquetas(_primer_audio(con, e['ids'])), cliente,
                              _discogs() if cliente is not None else None)
            except edicion.SinRed:
                return                                  # se busca al abrir el artista
            if not _con_mb(res):
                t = _cliente_tidal()
                if t:
                    res = _con_tidal(res, e, t)
            guardar_sugerencia(con, e, res)
        finally:
            con.close()
    except Exception as ex:  # noqa: BLE001
        log.info('Tipos · %s: %s', carpeta, ex)
