#!/usr/bin/env python3
"""Diagnóstico de los eventos de Descubrir (01-12-2026).

Muestra, sin imprimir nunca la clave:
  1. si TICKETMASTER_API_KEY está en el .env,
  2. cuántos recitales de música devuelve hoy Ticketmaster para Chile, por ciudad,
  3. cuántos son de artistas de la biblioteca,
  4. qué pasó en la última recolección (descubrir_meta 'eventos_diag'),
  5. los eventos guardados en Descubrir por estado (borrador/aprobado/publicado).

Uso (desde ~/Documentos/Orbyte-login):
  python3 tools/diagnostico_eventos.py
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

    clave = f.claves()['ticketmaster']
    print('1. Clave de Ticketmaster en .env:', 'sí' if clave else 'NO (sin ella no se buscan eventos)')

    con = sqlite3.connect(os.path.join(RAIZ, 'music.db'))
    con.row_factory = sqlite3.Row

    if clave:
        eventos = f.ticketmaster_eventos_pais(clave)
        err = f.ultimo_error.get('ticketmaster')
        print(f'2. Recitales de música en Chile según Ticketmaster: {len(eventos)}' + (f'  (error: {err})' if err else ''))
        hoy = date.today().isoformat()
        limite = (date.today() + timedelta(days=120)).isoformat()
        por_ciudad = collections.Counter((f.ciudad_descubrir(e['ciudad'], e['recinto']) + ('' if e['ciudad'] else ' (deducida)')) for e in eventos)
        for ciudad, n in por_ciudad.most_common(12):
            print(f'     {ciudad}: {n}')
        nombres = {f.normalizar(r['name']) for r in con.execute('SELECT name FROM artists')}
        propios = [e for e in eventos if e['fecha'] and hoy <= e['fecha'] <= limite
                   and any(f.normalizar(a) in nombres for a in e['artistas'] + [e['nombre']])]
        print(f'3. De artistas de la biblioteca (próximos 120 días): {len(propios)}')
        for e in propios[:15]:
            print(f'     {e["fecha"]}  {e["nombre"][:60]}  ·  {e["recinto"][:30]} ({e["ciudad"]})')
    else:
        print('2-3. (se saltan sin clave)')

    try:
        row = con.execute("SELECT v FROM descubrir_meta WHERE k='eventos_diag'").fetchone()
    except sqlite3.OperationalError:
        row = None
    if row:
        d = json.loads(row['v'])
        print(f'4. Última recolección ({d.get("cuando", "?")}): en Chile {d.get("en_chile")}, en plazo {d.get("en_plazo")}, '
              f'de la biblioteca {d.get("de_la_biblioteca")}, nuevos {d.get("nuevos")}'
              + (f', error: {d["error"]}' if d.get('error') else ''))
    else:
        print('4. Última recolección: todavía no hay registro (corre a diario; o «Recolectar ahora» en el Editor de Descubrir)')

    try:
        filas = con.execute("SELECT estado, COUNT(*) c FROM descubrir_items WHERE tipo='evento' GROUP BY estado").fetchall()
    except sqlite3.OperationalError:
        filas = []
    if filas:
        print('5. Eventos guardados en Descubrir: ' + ', '.join(f'{r["estado"]} {r["c"]}' for r in filas))
        if not any(r['estado'] == 'publicado' for r in filas):
            print('     Ninguno publicado: los borradores se aprueban en el Editor de Descubrir (Admin).')
    else:
        print('5. Eventos guardados en Descubrir: ninguno')


if __name__ == '__main__':
    main()
