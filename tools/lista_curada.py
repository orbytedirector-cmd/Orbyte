#!/usr/bin/env python3
"""
Revisa una lista curada (listas/<slug>.json) contra la biblioteca. Solo lee la base.

  python3 tools/lista_curada.py                    → resumen de todas las listas
  python3 tools/lista_curada.py power-ballads      → las que faltan de esa lista (artista / álbum / pista)
  python3 tools/lista_curada.py power-ballads --todas   → además, la versión elegida de cada una que tienes
  --db RUTA                                         → otra base (por defecto music.db junto al repo)
"""
import argparse
import os
import sqlite3
import sys

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, RAIZ)
import listas_curadas as lc  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('slug', nargs='?')
    ap.add_argument('--todas', action='store_true')
    ap.add_argument('--db', default=os.path.join(RAIZ, 'music.db'))
    a = ap.parse_args()
    if not os.path.isfile(a.db):
        sys.exit(f'No encuentro la base: {a.db}')
    con = sqlite3.connect(f'file:{a.db}?mode=ro', uri=True)
    if not a.slug:
        for r in lc.resumen_todas(con):
            print(f"{r['slug']:<28} {r['titulo']:<40} tienes {r['tienes']} de {r['total']} (faltan {r['faltan']})")
        return
    c = lc.cobertura(con, a.slug)
    if not c:
        sys.exit(f'No existe la lista «{a.slug}». Listas: ' + ', '.join(lc.slugs()))
    print(f"{c['lista']['titulo']}: tienes {len(c['tienes'])} de {c['total']}; faltan {len(c['faltan'])}.\n")
    if c['faltan']:
        print('FALTAN (artista / álbum original / pista):')
        for i, f in enumerate(c['faltan'], 1):
            print(f"{i:>3}. {f['artista']} / {f['album_original']} ({f['anio']}) / {f['titulo']}")
        otros = [f for f in c['faltan'] if f['solo_otros']]
        if otros:
            print('\nDe esas, hay pistas con el mismo título de otro artista (cover u otra canción):')
            for f in otros:
                print(f"   · {f['artista']} — {f['titulo']}: " + ' | '.join(f['solo_otros']))
    if a.todas:
        print('\nLAS QUE TIENES (versión elegida para la playlist):')
        for t in c['tienes']:
            print(f"   ✓ {t['artista']} — {t['titulo']}: {t['album']}" + (f" (+{t['otras']} versiones)" if t['otras'] else ''))


if __name__ == '__main__':
    main()
