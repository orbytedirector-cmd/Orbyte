"""
Orbyte Ingesta — ajustar los tags de un álbum que YA está en la biblioteca.

  leer(ruta)                         lo que dicen hoy los archivos de la carpeta (para el editor y Autocorregir)
  aplicar(ruta, cambios, aj, reg)    escribe los tags, renombra pistas (y la carpeta si cambian álbum, año o
                                     artista) y actualiza music.db conservando el ID de cada pista y del álbum:
                                     escuchas, favoritos y playlists siguen apuntando a lo mismo.

Cada renombre se anota en music.db apenas se hace, así un corte a mitad de camino no deja la base
apuntando a archivos que ya no existen. Después corre la metadata (el indexador relee con --update).
"""
import os
import re
import sqlite3

from . import analisis, dsd, procesar
from . import generos as generos_mod
from . import tipos as tipos_mod

CALIDAD_RE = re.compile(r'\s*\[([^\]]+)\]\s*$')


class FalloAjuste(Exception):
    pass


def _audio(ruta):
    out = []
    for raiz, dirs, archivos in os.walk(ruta):
        dirs[:] = sorted(d for d in dirs if d != 'Extras' and not d.startswith('.'))
        for a in sorted(archivos):
            if os.path.splitext(a)[1].lower() in analisis.AUDIO_EXT and not a.startswith('._'):
                out.append(os.path.relpath(os.path.join(raiz, a), ruta))
    return out


def _secundarios(ruta):
    try:
        f = analisis.abrir_tags(ruta)
        t = f.tags if f is not None else None
        if t is None:
            return []
        if hasattr(t, 'getall'):                                    # ID3 (DSF, MP3, AIFF)
            fr = t.getall('TXXX:genre_secondary')
            txt = ';'.join(str(x) for x in fr[0].text) if fr else ''
        else:
            v = t.get('GENRE_SECONDARY') or t.get('genre_secondary') or []
            txt = ';'.join(v) if isinstance(v, list) else str(v)
        return [g.strip() for g in txt.split(';') if g.strip()][:3]
    except Exception:
        return []


def _quitar_secundarios(ruta):
    import io
    import mutagen
    if ruta.lower().endswith('.dff'):
        from mutagen.id3 import ID3
        datos = dsd.id3_dff(ruta)
        if datos:
            t = ID3(io.BytesIO(datos))
            t.delall('TXXX:genre_secondary')
            b = io.BytesIO()
            t.save(b, v2_version=3)
            dsd.escribir_id3_dff(ruta, b.getvalue())
        return
    f = mutagen.File(ruta)
    if f is None or f.tags is None:
        return
    if hasattr(f.tags, 'delall'):
        f.tags.delall('TXXX:genre_secondary')
    elif 'GENRE_SECONDARY' in f.tags:
        del f.tags['GENRE_SECONDARY']
    f.save()


def _duracion(ruta):
    if ruta.lower().endswith(('.dsf', '.dff')):          # de la cabecera: mutagen recorre cada cuadro de un DST
        try:
            s = dsd.info(ruta).get('segundos')
            return round(s, 2) if s else None
        except Exception:
            return None
    try:
        import mutagen
        f = mutagen.File(ruta)
        return round(f.info.length, 2) if f is not None and f.info else None
    except Exception:
        return None


def _mayoria(valores):
    vs = [v for v in valores if v]
    return max(set(vs), key=vs.count) if vs else None


def leer(ruta):
    """Tags actuales de la carpeta del álbum, con la misma forma que la revisión (tags_album + plan)."""
    if not os.path.isdir(ruta):
        raise FalloAjuste(f'No existe la carpeta {ruta}')
    plan = []
    for rel in _audio(ruta):
        full = os.path.join(ruta, rel)
        t = analisis.tags_mutagen(full)[0]
        plan.append({'clave': rel, 'destino': rel, 'ext': os.path.splitext(rel)[1].lower(),
                     'titulo': t.get('titulo') or '', 'artista': t.get('artista') or '',
                     'artista_album': t.get('artista_album') or '', 'album': t.get('album') or '',
                     'anio': t.get('anio'), 'genero': t.get('genero') or '',
                     'numero': t.get('pista'), 'disco': t.get('disco') or 1,
                     'total_discos': t.get('total_discos'), 'duracion_origen': _duracion(full)})
    if not plan:
        raise FalloAjuste('La carpeta no tiene archivos de audio')

    def _n(v):
        try:
            return int(str(v).split('/')[0])
        except (TypeError, ValueError):
            return 10 ** 6
    plan.sort(key=lambda x: (_n(x['disco']), _n(x['numero']), x['clave']))   # orden del álbum, no alfabético
    discos = {x['disco'] for x in plan}
    ta = {'artista': _mayoria([x['artista_album'] for x in plan]) or _mayoria([x['artista'] for x in plan]) or '',
          'album': _mayoria([x['album'] for x in plan]) or '',
          'anio': str(_mayoria([x['anio'] for x in plan]) or '') or None,
          'genero': _mayoria([x['genero'] for x in plan]) or '',
          'genero_secundario': _secundarios(os.path.join(ruta, plan[0]['clave'])),
          'genero_fijo': sorted(generos_mod.leer_fijo(os.path.join(ruta, plan[0]['clave']))[0]),
          'total_discos': max([x['total_discos'] or 0 for x in plan] + [len(discos)])}
    return {'ruta': ruta, 'tags_album': ta, 'plan': plan, 'n_discos': len(discos)}


def pistas_actuales(rep, lib):
    """Empareja cada pista de la revisión con su archivo de hoy en la biblioteca, para que la tabla de pistas
    muestre cómo quedaron guardadas (título, número, nombre) tras ubicar o ajustar los tags.

    Va por orden del álbum (disco, número) y lo confirma por duración; si el orden no calza (se renumeraron
    pistas), empareja por la duración más parecida. Devuelve {clave de la revisión: pista de `lib['plan']`}.
    """
    if not rep or not lib or not lib.get('plan'):
        return {}
    filas = []                                   # (clave, duración) en el mismo orden que la tabla
    for d in rep.get('discos') or []:
        for p in d.get('pistas') or []:
            if not p.get('legible'):
                continue
            if p.get('imagen_cue'):
                for cue in rep.get('cues') or []:
                    for ref in cue.get('referencias') or []:
                        if ref.get('archivo') != p.get('archivo'):
                            continue
                        for cp in cue.get('pistas') or []:
                            if cp.get('archivo_cue') == ref.get('archivo_cue'):
                                filas.append((f"{cue['archivo']}#{cp['num']}", None))
            else:
                filas.append((p['archivo'], p.get('duracion')))
    plan = lib['plan']

    def parecida(d1, d2):
        return d1 is None or d2 is None or abs(d1 - d2) <= 2

    if len(filas) == len(plan) and all(parecida(d, x.get('duracion_origen')) for (_, d), x in zip(filas, plan)):
        return {k: x for (k, _), x in zip(filas, plan)}
    libres, out = list(plan), {}
    for k, d in filas:
        if d is None or not libres:
            continue
        x = min(libres, key=lambda x: abs((x.get('duracion_origen') or 1e9) - d))
        if parecida(d, x.get('duracion_origen')):
            out[k] = x
            libres.remove(x)
    return out


def cabecera(rep, ruta):
    """Campos para dejar la revisión guardada al día con los tags de la carpeta (artista, álbum, año).

    Devuelve {'artista', 'album', 'anio', 'reporte'} listos para Almacen.actualizar, o {} si no hay nada que leer.
    """
    if not rep or rep.get('fallo') or 'discos' not in rep:
        return {}                     # sin revisión de Ingesta (álbum de la Biblioteca): no se inventa una
    lib = leer(ruta)
    ta = lib.get('tags_album') or {}
    campos, rep = {}, dict(rep)
    for k in ('artista', 'album', 'anio'):
        if ta.get(k):
            rep[k] = campos[k] = ta[k]
    if not campos:
        return {}
    plan = lib.get('plan') or []
    if plan:      # discos y pistas como quedaron (caso Holy Dio, 21-11-2026: separado a mano y seguía «19 pistas»)
        rep['n_pistas'] = len(plan)
        rep['n_discos'] = len({_n_disco(x.get('disco')) for x in plan})
    rep['tags_album'] = dict(rep.get('tags_album') or {}, **{k: v for k, v in ta.items() if v})
    if isinstance(rep.get('destino'), dict):
        rep['destino'] = dict(rep['destino'], ruta=ruta)
    campos['reporte'] = rep
    return campos


def nombre_pista(disco, numero, titulo, ext, n_discos):
    """Mismo criterio que al ubicar: «07 - Título.flac» o «2-07 - Título.flac» si hay varios discos."""
    try:
        n = int(str(numero).split('/')[0])
    except (TypeError, ValueError):
        n = 0
    num = f'{n:02d}' if n else '00'
    pref = f'{disco}-{num}' if n_discos > 1 else num
    return analisis.nombre_seguro(f'{pref} - {titulo or "Pista"}') + ext


def _renombrar(o, d):
    """Renombra aunque solo cambien mayúsculas (el disco compartido no las distingue)."""
    if o == d:
        return
    if os.path.exists(d) and o.lower() != d.lower():
        raise FalloAjuste(f'Ya existe {os.path.basename(d)}')
    tmp = f'{o}.ajustando'
    procesar.renombrar(o, tmp)
    procesar.renombrar(tmp, d)


def propuesta(actual, cambios):
    """Qué quedaría: tags del álbum, valores por pista y nombres nuevos (sin tocar nada)."""
    ta0 = actual['tags_album']
    ov = cambios.get('tags') or {}
    ovp = cambios.get('pistas') or {}
    ta = dict(ta0)
    for k in ('artista', 'album', 'genero'):
        if (ov.get(k) or '').strip():
            ta[k] = ov[k].strip()
    if ov.get('anio'):
        if not re.fullmatch(r'(1[89]|20)\d\d', str(ov['anio']).strip()):
            raise FalloAjuste(f'Año inválido: {ov["anio"]}')
        ta['anio'] = str(ov['anio']).strip()
    if 'genero_secundario' in ov:
        ta['genero_secundario'] = [g.strip() for g in re.split(r'\s*;\s*', ov['genero_secundario'] or '')
                                   if g.strip()][:3]
    # géneros fijados a mano (generos.FIJO_TAG): lo que editaste tú (no ✦ Autocorregir) queda fijado y la metadata lo
    # respeta; al vaciar el campo se suelta y vuelve a decidir la metadata
    fijo = set(ta0.get('genero_fijo') or ())
    motivos = cambios.get('motivos') or {}
    vacios = set(cambios.get('vacios') or ())
    for k, cual in (('genero', 'principal'), ('genero_secundario', 'secundarios')):
        if k in vacios or (k == 'genero_secundario' and k in ov and not (ov[k] or '').strip()):
            fijo.discard(cual)
        elif (ov.get(k) or '').strip():
            (fijo.discard if (motivos.get('|' + k) or {}).get('origen') == 'autocorregir' else fijo.add)(cual)
    ta['genero_fijo'] = sorted(fijo)
    if ta.get('genero') or ta.get('genero_secundario'):   # la vista previa muestra la forma única que se guardará
        g, sec = generos_mod.repartir(ta.get('genero'), ta.get('genero_secundario'))
        ta['genero'], ta['genero_secundario'] = g or '', sec[:3]
    pistas = []
    for x in actual['plan']:
        o = ovp.get(x['clave']) or {}
        p = dict(x)
        if (o.get('titulo') or '').strip():
            p['titulo'] = o['titulo'].strip()
        if (o.get('artista') or '').strip():
            p['artista'] = o['artista'].strip()
        elif p['artista'] == ta0.get('artista') and ta['artista'] != ta0.get('artista'):
            p['artista'] = ta['artista']               # la pista seguía al artista del álbum
        if str(o.get('numero') or '').strip():
            if not str(o['numero']).strip().isdigit():
                raise FalloAjuste(f'Número de pista inválido: {o["numero"]}')
            p['numero'] = int(str(o['numero']).strip())
        if str(o.get('disco') or '').strip():
            # disco a mano (pedido de Niko, 11-11-2026): dos discos en una sola carpeta
            if not str(o['disco']).strip().isdigit() or not 1 <= int(str(o['disco']).strip()) <= 30:
                raise FalloAjuste(f'Número de disco inválido: {o["disco"]}')
            p['disco'] = int(str(o['disco']).strip())
        pistas.append(p)
    discos = {_n_disco(p['disco']) for p in pistas}
    n_discos = len(discos)
    discos_cambian = any(_n_disco(p['disco']) != _n_disco(x['disco']) for p, x in zip(pistas, actual['plan']))
    for p, x in zip(pistas, actual['plan']):
        p['disco'] = _n_disco(p['disco'])
        p['cambio'] = discos_cambian or any(p.get(k) != x.get(k) for k in ('titulo', 'artista', 'numero'))
        nuevo = nombre_pista(p['disco'], p['numero'], p['titulo'], x['ext'], n_discos)
        # sin número de pista no se inventa un «00 - …»: el archivo conserva su nombre
        p['nuevo'] = os.path.join(os.path.dirname(x['clave']), nuevo) if p['numero'] and (
            p['titulo'] != x['titulo'] or p['numero'] != x['numero'] or discos_cambian) else x['clave']
    vistos, repetidos = {}, []
    for p in pistas:
        if p['numero']:
            k = (p['disco'], p['numero'])
            if k in vistos:
                repetidos.append(f'disco {k[0]} n.º {k[1]}: «{vistos[k]}» y «{p["titulo"]}»')
            vistos.setdefault(k, p['titulo'])
    if repetidos:
        raise FalloAjuste('Números de pista repetidos en el mismo disco: ' + '; '.join(repetidos[:4]))
    nuevos = [p['nuevo'].lower() for p in pistas]
    if len(set(nuevos)) != len(nuevos):
        raise FalloAjuste('Dos pistas quedarían con el mismo nombre de archivo (¿número repetido?)')
    album_cambia = any(ta.get(k) != ta0.get(k) for k in ('artista', 'album', 'genero', 'anio', 'genero_secundario',
                                                         'genero_fijo'))
    if discos_cambian:
        ta['total_discos'] = n_discos
    return {'tags_album': ta, 'pistas': pistas, 'album_cambia': album_cambia, 'discos_cambian': discos_cambian,
            'n_discos': n_discos, 'carpeta_cambia': any(ta.get(k) != ta0.get(k) for k in ('artista', 'album', 'anio'))}


def _n_disco(v):
    try:
        return max(1, int(str(v).split('/')[0]))
    except (TypeError, ValueError):
        return 1


def _carpeta_nueva(ruta, ta, ta0, aj):
    """Nueva ruta de la carpeta del álbum (misma etiqueta de calidad «[DSD]», «[CD]»…)."""
    actual = os.path.basename(ruta.rstrip('/'))
    m = CALIDAD_RE.search(actual)
    calidad = m.group(1) if m else None
    base = f'{ta["album"]} ({ta["anio"]})' if ta.get('anio') else ta['album']
    nombre = analisis.nombre_seguro(f'{base} [{calidad}]' if calidad else base)
    padre = os.path.dirname(ruta.rstrip('/'))
    if analisis._norm(ta.get('artista')) != analisis._norm(ta0.get('artista')):
        raiz = aj.get('biblioteca') or '/mnt/musica'
        bib = None
        try:
            bib = analisis.biblioteca(aj.get('db_orbyte'), raiz)
        except Exception:
            pass
        existente = analisis.carpeta_artista_existente(bib, ta['artista'])
        letra, carpeta = existente or (analisis.letra_de(ta['artista']), analisis.nombre_seguro(ta['artista']))
        padre = os.path.join(raiz, letra, carpeta)
    return os.path.join(padre, nombre)


def mover_carpeta(con, ruta, nueva):
    """Renombra la carpeta de un álbum y lleva sus rutas en music.db (pistas, álbum, carátula), conservando IDs."""
    os.makedirs(os.path.dirname(nueva), exist_ok=True)
    _renombrar(ruta, nueva)
    n = len(ruta)
    with con:
        for tid, fp in con.execute('SELECT id, file_path FROM tracks WHERE file_path LIKE ?',
                                   (ruta.replace('%', '_') + '/%',)).fetchall():
            if fp.startswith(ruta + os.sep):
                con.execute('UPDATE tracks SET file_path=? WHERE id=?', (nueva + fp[n:], tid))
        for alid, ap, cp in con.execute('SELECT id, path, cover_path FROM albums WHERE path=? OR path LIKE ?',
                                        (ruta, ruta.replace('%', '_') + '/%')).fetchall():
            np_ = nueva + ap[n:] if ap == ruta or ap.startswith(ruta + os.sep) else ap
            nc = nueva + cp[n:] if cp and cp.startswith(ruta + os.sep) else cp
            con.execute('UPDATE albums SET path=?, cover_path=? WHERE id=?', (np_, nc, alid))
        tipos_mod.mover_rutas(con, ruta, nueva)       # el tipo confirmado sigue a la carpeta


def aplicar(ruta, cambios, aj, reg):
    """Aplica los cambios. Devuelve la ruta final de la carpeta."""
    db = aj.get('db_orbyte')
    if not db or not os.path.isfile(db):
        raise FalloAjuste(f'No se encontró music.db ({db})')
    actual = leer(ruta)
    prop = propuesta(actual, cambios)
    ta, ta0 = prop['tags_album'], actual['tags_album']
    tocadas = [p for p in prop['pistas'] if p['cambio'] or prop['album_cambia']]
    if not tocadas and not prop['carpeta_cambia']:
        reg('No hay cambios que aplicar')
        return ruta

    con = sqlite3.connect(db, timeout=60)
    try:
        aid = con.execute('SELECT id FROM albums WHERE path=? OR path=?', (ruta, ruta.rstrip('/') + '/')).fetchone()
        if not aid:
            raise FalloAjuste('El álbum no está en music.db (corre primero la metadata)')
        aid = aid[0]

        # 1) tags, archivo por archivo (los que no cambian quedan intactos)
        reg(f'Escribiendo tags en {len(tocadas)} archivo(s)')
        n_discos = prop['n_discos']
        total = max([p['numero'] or 0 for p in prop['pistas']] + [len(prop['pistas'])]) if n_discos == 1 else None
        por_disco = {}                                   # total de pistas de cada disco (varios discos)
        for d in {p['disco'] for p in prop['pistas']}:
            del_d = [p for p in prop['pistas'] if p['disco'] == d]
            por_disco[d] = max([p['numero'] or 0 for p in del_d] + [len(del_d)])
        base_ta = {'artista': ta['artista'], 'album': ta['album'], 'genero': ta['genero'] or None,
                   'total_discos': n_discos if prop['discos_cambian'] else (ta.get('total_discos') or n_discos),
                   'genero_secundario': ta.get('genero_secundario') or None,
                   'genero_fijo': ta.get('genero_fijo') or []}
        if ta.get('anio') != ta0.get('anio'):
            base_ta['fecha'] = str(ta['anio'])                       # si el año no cambia, la fecha queda como está
        for p in tocadas:
            x = {'titulo': p['titulo'], 'artista': p['artista'] or ta['artista'], 'numero': p['numero'],
                 'disco': p['disco'], 'total_pistas': total if total else (por_disco.get(p['disco']) or None)}
            procesar.escribir_tags(os.path.join(ruta, p['clave']), x, base_ta, {})
            if ta0.get('genero_secundario') and not ta.get('genero_secundario'):
                _quitar_secundarios(os.path.join(ruta, p['clave']))
            reg(f'  ✎ {p["clave"]}')

        # 2) nombres de archivo (cada renombre queda anotado en music.db al tiro)
        renombres = [p for p in prop['pistas'] if p['nuevo'] != p['clave']]
        for p in renombres:                              # primero a un nombre temporal: así dos pistas pueden
            o = os.path.join(ruta, p['clave'])           # intercambiar números sin pisarse
            t = f'{o}.ajustando'
            procesar.renombrar(o, t)
            with con:
                con.execute('UPDATE tracks SET file_path=? WHERE file_path=?', (t, o))
        try:
            for p in renombres:
                t, d = os.path.join(ruta, p['clave']) + '.ajustando', os.path.join(ruta, p['nuevo'])
                if os.path.exists(d):
                    raise FalloAjuste(f'Ya existe {p["nuevo"]}')
                procesar.renombrar(t, d)
                with con:
                    con.execute('UPDATE tracks SET file_path=? WHERE file_path=?', (d, t))
                reg(f'  ↻ {p["clave"]} → {p["nuevo"]}')
        except Exception:
            for p in renombres:                          # lo que quedó a medias vuelve a su nombre anterior
                o = os.path.join(ruta, p['clave'])
                if os.path.exists(o + '.ajustando') and not os.path.exists(o):
                    procesar.renombrar(o + '.ajustando', o)
                    with con:
                        con.execute('UPDATE tracks SET file_path=? WHERE file_path=?', (o, o + '.ajustando'))
            raise

        # 3) carpeta del álbum
        final = ruta
        if prop['carpeta_cambia']:
            nueva = _carpeta_nueva(ruta, ta, ta0, aj)
            if nueva != ruta:
                if os.path.exists(nueva) and nueva.lower() != ruta.lower():
                    raise FalloAjuste(f'Ya existe la carpeta {nueva}: los tags quedaron escritos, la carpeta no se movió')
                mover_carpeta(con, ruta, nueva)
                reg(f'Carpeta: {os.path.basename(ruta)} → {os.path.relpath(nueva, os.path.dirname(os.path.dirname(ruta)))}')
                viejo_artista = os.path.dirname(ruta)
                try:
                    if not os.listdir(viejo_artista):
                        os.rmdir(viejo_artista)
                        reg(f'Carpeta vacía eliminada: {os.path.basename(viejo_artista)}')
                except OSError:
                    pass
                final = nueva

        # 4) el álbum en music.db (el indexador nunca le cambia el nombre a un álbum que ya existe)
        with con:
            if ta['album'] != ta0['album'] or ta.get('anio') != ta0.get('anio'):
                con.execute('UPDATE albums SET name=?, year=?, letter=? WHERE id=?',
                            (ta['album'], int(ta['anio']) if str(ta.get('anio') or '').isdigit() else None,
                             (ta['album'][:1] or '#').upper(), aid))
            if ta['artista'] != ta0['artista']:
                con.execute('INSERT OR IGNORE INTO artists (name, letter) VALUES (?, ?)',
                            (ta['artista'], analisis.letra_de(ta['artista'])))
                nuevo = con.execute('SELECT id FROM artists WHERE name=?', (ta['artista'],)).fetchone()[0]
                con.execute('UPDATE albums SET artist_id=? WHERE id=?', (nuevo, aid))
                reg(f'Artista del álbum: «{ta0["artista"]}» → «{ta["artista"]}»')
        reg(f'Listo: {len(tocadas)} archivo(s) con tags nuevos, {len(renombres)} renombrado(s)')
        return final
    finally:
        con.close()
