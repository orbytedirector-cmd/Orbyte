#!/usr/bin/env python3
"""Modelo de Alexa con los artistas de la biblioteca en el tipo BANDA, para que el Echo reconozca sus nombres.

Uso: python3 alexa/generar_modelo.py music.db SALIDA.json   (solo lee la base)
La salida se pega en la consola de Alexa y no se sube al repo: lista lo que hay en la biblioteca.
"""
import json
import pathlib
import re
import sqlite3
import sys


def main(base, salida):
    modelo = json.loads(pathlib.Path(__file__).with_name('modelo_interaccion.json').read_text(encoding='utf-8'))
    conn = sqlite3.connect(f'file:{base}?mode=ro', uri=True)
    vistos, valores = set(), []
    for (nombre,) in conn.execute('SELECT ar.name FROM artists ar JOIN albums a ON a.artist_id = ar.id '
                                  'JOIN tracks t ON t.album_id = a.id GROUP BY ar.id ORDER BY COUNT(t.id) DESC'):
        v = ' '.join(re.sub(r"[^\w\s.'-]|_", ' ', (nombre or '').replace('&', ' and ').replace('’', "'")).split())
        if not re.search(r'\w', v) or len(v) > 100 or v.casefold() in vistos or v.casefold().startswith('various'):
            continue
        vistos.add(v.casefold())
        valores.append({'name': {'value': v}})
    for tipo in modelo['interactionModel']['languageModel']['types']:
        if tipo['name'] == 'BANDA':
            tipo['values'] = valores
    pathlib.Path(salida).write_text(json.dumps(modelo, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'{len(valores)} artistas -> {salida}')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
