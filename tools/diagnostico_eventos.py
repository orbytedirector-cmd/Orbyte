#!/usr/bin/env python3
"""Diagnóstico de los eventos de Descubrir (01-12-2026; por ticketera desde el 02-12-2026).

Muestra, sin imprimir nunca claves:
  1. qué trae HOY cada fuente (Ticketmaster, Puntoticket, Ticketplus, Passline): recitales leídos, cuántos son de
     artistas de la biblioteca y algunos de ejemplo;
  2. qué pasó en la última recolección, por fuente (descubrir_meta 'eventos_diag');
  3. los eventos guardados en Descubrir por estado y por fuente.

Uso (desde ~/Documentos/Orbyte-login):
  python3 tools/diagnostico_eventos.py              # todo (lee las 4 fuentes, ~15 s con las pausas)
  python3 tools/diagnostico_eventos.py --sin-red    # solo 2 y 3
"""
import collections
import json
import os
import sqlite3
import sys
from datetime import date, timedelta

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)


def cargar_env():
    ruta = os.path.join(RAIZ, '.env')
    if not os.path.exists(ruta):
        return
    for linea in open(ruta, encoding='utf-8', errors='replace'):
        linea = linea.strip()
        if not linea or linea.startswith('#') or '=' not in linea:
            continue
        k, v = linea.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main():
    cargar_env()
    import descubrir_fuentes as f
    import descubrir_ticketeras as t

    con = sqlite3.connect(os.path.join(RAIZ, 'music.db'))
    con.row_factory = sqlite3.Row
    por_nombre = {f.normalizar(r['name']): r['id'] for r in con.execute('SELECT id, name FROM artists')}
    hoy = date.today().isoformat()
    limite = (date.today() + timedelta(days=120)).isoformat()

    if '--sin-red' not in sys.argv:
        print('1. Lo que trae hoy cada fuente (próximos 120 días):')
        clave = f.claves()['ticketmaster']
        fuentes = []
        if clave:
            def tm():
                return f.ticketmaster_eventos_pais(clave)

            def artista_tm(ev):
                return next((por_nombre[n] for n in (f.normalizar(a) for a in ev['artistas'] + [ev['nombre']])
                             if n in por_nombre), None)
            fuentes.append(('Ticketmaster', tm, artista_tm))
        else:
            print('   Ticketmaster: falta TICKETMASTER_API_KEY en el .env')
        for nombre, leer in t.FUENTES:
            fuentes.append((nombre, leer, lambda ev: t.artista_de(ev, por_nombre)))
        for nombre, leer, artista in fuentes:
            try:
                evs = leer()
            except Exception as e:  # noqa: BLE001
                print(f'   {nombre}: falló ({type(e).__name__}: {e})')
                continue
            err = f.ultimo_error.get(nombre.lower())
            en_plazo = [e for e in evs if e.get('fecha') and hoy <= e['fecha'] <= limite]
            propios = [(e, artista(e)) for e in en_plazo]
            propios = [(e, a) for e, a in propios if a]
            print(f'   {nombre}: {len(evs)} leídos, {len(en_plazo)} en plazo, {len(propios)} de la biblioteca'
                  + (f'  (error: {err})' if err else ''))
            if evs and not en_plazo:
                print('      (ninguno con fecha legible: puede que la ticketera cambió su sitio)')
            for e, _ in propios[:8]:
                ciudad = t.ciudad_evento(e) if nombre != 'Ticketmaster' else f.ciudad_descubrir(e['ciudad'], e['recinto'])
                print(f'      {e["fecha"]}  {e["nombre"][:55]}  ·  {e["recinto"][:30]} ({ciudad})')

    try:
        row = con.execute("SELECT v FROM descubrir_meta WHERE k='eventos_diag'").fetchone()
    except sqlite3.OperationalError:
        row = None
    if row:
        d = json.loads(row['v'])
        print(f'2. Última recolección ({d.get("cuando", "?")}), nuevos en total: {d.get("nuevos", "?")}')
        for nombre, x in (d.get('fuentes') or {}).items():
            if 'en_chile' in x:
                print(f'   {nombre}: leídos {x["en_chile"]}, en plazo {x["en_plazo"]}, de la biblioteca '
                      f'{x["de_la_biblioteca"]}, repetidos {x["repetidos"]}, nuevos {x["nuevos"]}'
                      + (f', error: {x["error"]}' if x.get('error') else ''))
            else:
                print(f'   {nombre}: {x.get("error", "")}')
        if 'fuentes' not in d:
            print('   (registro anterior a las ticketeras: «Recolectar ahora» en el Editor de Descubrir)')
    else:
        print('2. Última recolección: todavía no hay registro («Recolectar ahora» en el Editor de Descubrir)')

    try:
        filas = con.execute("SELECT estado, datos_json FROM descubrir_items WHERE tipo='evento'").fetchall()
    except sqlite3.OperationalError:
        filas = []
    if filas:
        por_estado = collections.Counter(r['estado'] for r in filas)
        por_fuente = collections.Counter((json.loads(r['datos_json'] or '{}').get('fuente') or 'Ticketmaster')
                                         for r in filas)
        print('3. Eventos guardados: ' + ', '.join(f'{k} {v}' for k, v in por_estado.items())
              + '  ·  por fuente: ' + ', '.join(f'{k} {v}' for k, v in por_fuente.items()))
        if not por_estado.get('publicado'):
            print('   Ninguno publicado: los borradores se aprueban en el Editor de Descubrir (Admin).')
    else:
        print('3. Eventos guardados: ninguno')


if __name__ == '__main__':
    main()
