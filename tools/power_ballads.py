#!/usr/bin/env python3
"""Atajo: python3 tools/power_ballads.py [--todas] = python3 tools/lista_curada.py power-ballads [--todas].
La lista vive ahora en listas/power-ballads.json (11-12-2026)."""
import os
import sys

sys.argv = [sys.argv[0], 'power-ballads'] + sys.argv[1:]
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lista_curada import main  # noqa: E402

main()
