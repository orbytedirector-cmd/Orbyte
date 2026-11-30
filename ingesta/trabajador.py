"""
Orbyte Ingesta — cola de proceso (etapas 2 y 3), un álbum a la vez.

  por_ubicar → ubicando → ubicado → por_metadata → metadata → completado
                     ↘ error_ubicar               ↘ error_metadata

Va aparte del vigilante: mientras un álbum se ubica o corre su metadata, la revisión
de los demás sigue.
"""
import json
import logging
import os
import shutil
import threading
import time
import traceback

from . import ajustar as ajustar_mod
from . import historial
from . import portada as portada_mod
from . import analisis, artistas, metadata, procesar, recursos, sacd
from .almacen import PREVIOS

log = logging.getLogger('ingesta')


class Procesador(threading.Thread):
    def __init__(self, almacen):
        super().__init__(daemon=True, name='procesador')
        self.almacen = almacen
        self.despertar = threading.Event()
        self.actual = None
        self.al_respaldo = None         # f(pista, respaldo): un original de Sanear viajó con el álbum (Salud lo anota)
        self.al_completar = None        # f(carpeta): el álbum quedó en Orbyte (servicio sugiere su tipo, 30-11-2026)

    def ya(self):
        self.despertar.set()

    def biblioteca_lista(self):
        """La biblioteca existe y se puede escribir (tras un reinicio el disco de red puede tardar en montarse)."""
        bib = self.almacen.ajustes().get('biblioteca') or '/mnt/musica'
        try:
            return os.path.isdir(bib) and os.access(bib, os.W_OK) and bool(os.listdir(bib))
        except OSError:
            return False

    def run(self):
        recuperado = False
        avisado = False
        while True:
            try:
                if artistas.BLOQUEO.locked():          # se está unificando un artista: esperar
                    self.despertar.wait(10)
                    self.despertar.clear()
                    continue
                if not self.biblioteca_lista():
                    # sin biblioteca no se toca la cola: los álbumes esperan, no se marcan con error
                    if not avisado and (self.almacen.siguiente('por_ubicar') or self.almacen.siguiente('por_metadata')):
                        log.warning('La biblioteca no está disponible: la cola de proceso espera')
                        avisado = True
                    self.despertar.wait(20)
                    self.despertar.clear()
                    continue
                avisado = False
                if not recuperado:
                    self._recuperar()
                    recuperado = True
                trabajo = False
                aid = self.almacen.siguiente('por_ajustar')      # ajustes de tags en la biblioteca: segundos
                if aid:
                    self.ajustar(aid)
                    continue
                aid = self.almacen.siguiente('por_metadata')     # primero terminar lo ya ubicado
                if aid:
                    self.metadata(aid)
                    trabajo = True
                else:
                    aid = self.almacen.siguiente('por_ubicar')
                    if aid:
                        self.ubicar(aid)
                        trabajo = True
                if trabajo:
                    descanso = recursos.pausa(self.almacen.ajustes())
                    if descanso and not self.almacen.siguiente('por_metadata'):
                        # entre un álbum y el siguiente el procesador descansa (Ajustes → uso del procesador)
                        self.despertar.wait(descanso)
                        self.despertar.clear()
                    continue
            except Exception:
                log.error('Error en el procesador:\n%s', traceback.format_exc())
            self.despertar.wait(15)
            self.despertar.clear()

    def _recuperar(self):
        """Tras un reinicio del servicio: limpia temporales y deja cada álbum en un estado consistente."""
        aj = self.almacen.ajustes()
        tmp = os.path.join(aj.get('biblioteca') or '/mnt/musica', '.ingesta_tmp')
        if os.path.isdir(tmp):
            shutil.rmtree(tmp, ignore_errors=True)
        for a in self.almacen.con_estado('ubicando'):
            completo = self.almacen.album(a['id'])
            destino = (completo.get('reporte') or {}).get('destino', {}).get('ruta')
            if destino and os.path.isdir(destino) and not os.path.isdir(completo['ruta']):
                self.almacen.actualizar(a['id'], estado='por_metadata', ruta=destino, ubicado_en=destino)
            else:
                self.almacen.actualizar(a['id'], estado='error_ubicar', progreso=None)
                self.almacen.registrar(a['id'], 'El servicio se reinició mientras se ubicaba: no se movió nada; '
                                                'vuelve a presionar «Ubicar»')
        for a in self.almacen.con_estado('metadata'):
            self.almacen.actualizar(a['id'], estado='por_metadata', progreso=None)
        for a in self.almacen.con_estado('ajustando'):
            # cada renombre ya quedó anotado en music.db: se relee todo con la metadata
            self.almacen.registrar(a['id'], 'El servicio se reinició mientras se ajustaban los tags: '
                                            'se corre la metadata para dejar la base al día; revisa los tags')
            self.almacen.actualizar(a['id'], estado='por_metadata', progreso=None)

    # ── etapa 2 ──
    def ubicar(self, aid):
        a = self.almacen.album(aid)
        rep = a.get('reporte') or {}
        aj = self.almacen.ajustes()
        if not self.almacen.cambiar_estado(aid, 'por_ubicar', 'ubicando', progreso='Ubicando…', registro=None):
            return                                   # lo sacaste de la cola justo ahora
        self.actual = aid

        def reg(m):
            self.almacen.registrar(aid, m)
            self.almacen.actualizar(aid, progreso=m.strip()[:120])

        try:
            if analisis.firma(a['ruta']) != _firma(a):
                raise procesar.FalloProceso('La carpeta cambió desde la revisión: se vuelve a revisar')
            reg(f'Etapa 2: {rep.get("artista")} — {rep.get("album")}')
            trab = recursos.nucleos(aj)
            # un reproceso no borra su origen: es la versión de la biblioteca, y sale recién con el reemplazo
            # (después de la metadata), junto con sus audios y su .cue
            destino = procesar.ubicar(rep, aj, reg, borrar_origen=aj.get('borrar_origen', '1') == '1'
                                      and a.get('origen') != 'reproceso',
                                      trabajadores=trab)
        except procesar.FalloProceso as e:
            cambio = 'cambió desde la revisión' in str(e)
            reg(f'ERROR: {e}')
            self.almacen.actualizar(aid, estado='en_cola' if cambio else 'error_ubicar', progreso=None)
            if not cambio:
                self.almacen.avisar('error', f'No se pudo ubicar {rep.get("artista")} — {rep.get("album")}',
                                    str(e).splitlines()[0], aid)
            self.actual = None
            return
        for pista, resp in rep.get('_respaldos') or []:
            if self.al_respaldo:
                try:
                    self.al_respaldo(pista, resp)
                except Exception:  # noqa: BLE001
                    log.exception('Respaldo de Sanear %s', resp)
        es_iso = bool(rep.get('origen_entrada'))
        if es_iso:
            self._cerrar_iso(aid, rep, aj, reg)
        if (a.get('cambios') or {}).get('union'):
            borrar_union(self.almacen, a['ruta'])        # los enlaces armados para unir ya no hacen falta
        self.almacen.actualizar(aid, estado='por_metadata' if aj.get('metadata', '1') == '1' else 'completado',
                                ubicado_en=destino, progreso=None, ubicado=time.time(),
                                terminado=None if aj.get('metadata', '1') == '1' else time.time(),
                                # una ISO conserva su ruta de la entrada: así no vuelve a aparecer como nueva
                                **({} if es_iso else {'ruta': destino}))
        self.almacen.avisar('ok', f'{rep.get("artista")} — {rep.get("album")}: ubicado en la biblioteca',
                            os.path.relpath(destino, aj.get('biblioteca') or '/'), aid)
        cam_u = a.get('cambios') or {}
        rel_d = os.path.relpath(destino, aj.get('biblioteca') or '/')
        self.almacen.anotar(aid, destino, 'ubicar', f'Ubicado en «{rel_d}»'
                            + (f' (reproceso de «{os.path.basename(cam_u["reproceso_de"])}»)' if cam_u.get('reproceso_de') else '')
                            + (f' (unión de {len(cam_u["union"])} álbumes)' if cam_u.get('union') else ''))
        if cam_u.get('reproceso_de') and cam_u['reproceso_de'].rstrip('/') != destino.rstrip('/'):
            self.almacen.anotar(None, cam_u['reproceso_de'], 'reproceso', f'Reprocesado: quedó en «{rel_d}»')
        for u in cam_u.get('union') or []:
            self.almacen.anotar(None, u, 'union', f'Unido como disco de «{rel_d}»')
        if rep.get('_rehechas'):
            self.almacen.avisar('revision', f'{rep.get("artista")} — {rep.get("album")}: '
                                            f'{len(rep["_rehechas"])} pista(s) se copiaron de nuevo',
                                'La primera copia no coincidió con el original y la segunda sí: '
                                + ', '.join(rep['_rehechas'][:3]), aid)
        self.actual = None

    def _cerrar_iso(self, aid, rep, aj, reg):
        """Tras ubicar un área de una ISO: la ISO se borra de la entrada (si así está configurado) solo cuando
        no queda otra área de la misma ISO por ubicar; la extracción local se borra siempre."""
        real = rep['origen_entrada']
        datos = os.path.dirname(self.almacen.ruta)
        area_dir = os.path.dirname(rep.get('carpeta') or '')
        if area_dir.startswith(os.path.join(datos, 'sacd') + os.sep) and os.path.isdir(area_dir):
            shutil.rmtree(area_dir, ignore_errors=True)
        pendientes = [x for x in self.almacen.albumes() if x['id'] != aid and sacd.separar(x['ruta'])[0] == real
                      and x['estado'] in PREVIOS + ('por_ubicar', 'ubicando', 'error_ubicar')
                      and x['estado'] != 'descartado']
        if aj.get('borrar_origen', '1') != '1':
            return
        if pendientes:
            reg('La ISO queda en la entrada hasta que la otra área también esté ubicada')
            return
        try:
            procesar.borrar_de_entrada(real, aj.get('carpeta_entrada'))
            sacd.limpiar(datos, entrada=real)
            reg('ISO original borrada de la carpeta de entrada')
        except Exception as e:
            reg(f'No se pudo borrar la ISO de la entrada: {e}')

    # ── ajustar tags de un álbum ya ubicado ──
    def ajustar(self, aid):
        a = self.almacen.album(aid)
        rep = a.get('reporte') or {}
        cam = dict(a.get('cambios') or {})
        pedido = cam.pop('biblioteca', None) or {}
        volver = pedido.get('volver') or 'completado'
        nombre = _nombre(a)
        if pedido.get('lote'):
            cam['lote'] = True                       # la metadata de un lote tampoco avisa cuando sale bien
        aj = self.almacen.ajustes()
        ruta = a['ubicado_en'] or a['ruta']
        if not self.almacen.cambiar_estado(aid, 'por_ajustar', 'ajustando', progreso='Ajustando tags…',
                                           registro=None, cambios=json.dumps(cam, ensure_ascii=False)):
            return
        self.actual = aid

        def reg(m):
            self.almacen.registrar(aid, m)
            self.almacen.actualizar(aid, progreso=m.strip()[:120])

        hay_tags = bool(pedido.get('tags') or pedido.get('pistas'))
        metadata = hay_tags and aj.get('metadata', '1') == '1'     # cambiar solo la carátula no relee la metadata
        filas_hist = []
        if hay_tags:                                 # historial (17-11-2026): lo que había → lo que queda, y por qué
            try:
                actual = ajustar_mod.leer(ruta)
                filas_hist = historial.de_biblioteca(actual, ajustar_mod.propuesta(actual, pedido),
                                                     pedido.get('motivos') or {},
                                                     'títulos por normalizar (lote)' if pedido.get('lote') else 'a mano')
            except Exception:  # noqa: BLE001 - el historial nunca frena el ajuste
                log.warning('Historial del ajuste %s:\n%s', aid, traceback.format_exc())
        try:
            reg(f'Ajuste en la biblioteca: {os.path.relpath(ruta, aj.get("biblioteca") or "/")}')
            final = ajustar_mod.aplicar(ruta, pedido, aj, reg) if hay_tags else ruta
            if pedido.get('caratula'):
                portada_mod.aplicar(final, pedido['caratula'], aj, reg,
                                    os.path.join(os.path.dirname(self.almacen.ruta), 'subidas'))
        except Exception as e:
            log.error('Ajuste %s:\n%s', aid, traceback.format_exc())
            reg(f'ERROR: {e}' if isinstance(e, (ajustar_mod.FalloAjuste, portada_mod.FalloPortada))
                else f'ERROR: {type(e).__name__}: {e}')
            # lo hecho hasta el error ya quedó anotado en music.db; la metadata relee el resto
            self.almacen.actualizar(aid, estado='por_metadata' if metadata else volver, progreso=None)
            que = 'ajustar los tags' if hay_tags else 'cambiar la carátula'
            self.almacen.avisar('error', f'No se pudo {que} de {nombre}', str(e).splitlines()[0], aid)
            self.actual = None
            return
        self.almacen.mover_historial(ruta, final)
        if filas_hist:
            res_hist = historial.resumen(filas_hist, 'Biblioteca')
            self.almacen.anotar(aid, final, 'tags', res_hist, pedido.get('fuente') or None, filas_hist)
            reg(res_hist)
        campos = {'ubicado_en': final}
        # La cabecera (artista — álbum (año)) y Recientes muestran lo que quedó en los archivos,
        # no lo de la revisión original (antes seguía diciendo, p. ej., «Various Artists»).
        try:
            if hay_tags:
                campos.update(ajustar_mod.cabecera(rep, final))
        except Exception:  # noqa: BLE001 - la cabecera nunca frena el ajuste
            log.warning('Ajuste %s: no se pudo releer la carpeta para la cabecera', aid)
        cam_fin = dict((self.almacen.album(aid) or {}).get('cambios') or {}, richmeta_completo=True)
        campos['cambios'] = json.dumps(cam_fin, ensure_ascii=False)
        if not rep.get('origen_entrada'):            # una ISO conserva su ruta de la entrada
            campos['ruta'] = final
        self.almacen.actualizar(aid, estado='por_metadata' if metadata else volver, progreso=None, **campos)
        if not pedido.get('lote'):
            hecho = ' y carátula cambiada' if pedido.get('caratula') else ''
            hecho = ('tags ajustados' + hecho) if hay_tags else 'carátula cambiada'
            self.almacen.avisar('ok', f'{nombre}: {hecho}', os.path.relpath(final, aj.get('biblioteca') or '/'), aid)
        self.actual = None

    def _por_que_falta(self, aid, a, nueva, sin_equivalente):
        """Para las pistas «que la nueva no trae»: si fue un título que cambió en el editor de tags, decirlo."""
        from .fantasmas import _titulo
        if not sin_equivalente:
            return []
        cam = a.get('cambios') or {}
        hist = self.almacen.historial(aid, [nueva, a.get('ruta'), cam.get('reproceso_de')])
        cambios = [(h, c) for h in hist if h['tipo'] == 'tags' for c in h['cambios'] if c.get('campo') == 'titulo']
        notas = []
        for titulos in sin_equivalente.values():
            for t in titulos:
                h, c = next(((h, c) for h, c in cambios if _titulo(c.get('antes')) == _titulo(t)), (None, None))
                if c:
                    quien = 'Autocorregir' if c.get('origen') == 'autocorregir' else 'el editor de tags (a mano)'
                    notas.append(f'«{t}»: {quien} la dejó como «{c.get("despues")}» el '
                                 f'{time.strftime("%d-%m %H:%M", time.localtime(h["ts"]))}'
                                 + (f' ({c["motivo"]})' if c.get('motivo') else ''))
        return notas

    # ── reemplazar la edición anterior (decisión «Reemplazar el existente») ──
    def _reemplazar(self, aid, a, rep, aj, reg, forzar=False):
        from . import ajustar as ajustar_mod, repetidos
        db = aj.get('db_orbyte')
        biblioteca = aj.get('biblioteca') or '/mnt/musica'
        nueva = (a.get('ubicado_en') or '').rstrip('/')
        reg('Reemplazo: la edición anterior sale de la biblioteca')
        try:
            if not nueva or not os.path.abspath(nueva).startswith(os.path.abspath(biblioteca) + os.sep):
                raise RuntimeError('el álbum nuevo no está ubicado en la biblioteca: no se borra nada')
            viejas_rutas = [r.rstrip('/') for r in rep['reemplazar']]
            # el disco de la biblioteca no distingue mayúsculas (cifs): «Es Ist Abend…» ES la carpeta nueva «Es ist
            # Abend…» (caso AnnenMayKantereit, 22-11-2026). Esa vieja sale de Orbyte, pero del disco no se borra nada.
            mismas = [r for r in viejas_rutas if repetidos.misma_carpeta(r, nueva)]
            for r in mismas:
                reg(f'  ⚠ «{os.path.relpath(r, biblioteca)}» es la misma carpeta que la nueva (el disco no distingue '
                    'mayúsculas): sale de Orbyte, del disco no se borra nada')
            if any(repetidos.dentro_ci(nueva, r) for r in viejas_rutas if r not in mismas):
                raise RuntimeError('el álbum nuevo quedó dentro de la carpeta del que reemplaza: no se borra nada')
            ids = _ids_de(db, viejas_rutas + [nueva], excluir=[nueva])
            if not ids.get(nueva):
                raise RuntimeError('el álbum nuevo no aparece en music.db')
            viejas = [r for r in viejas_rutas if ids.get(r)]
            res = {'liberado': 0, 'movidas': 0, 'saltadas': [], 'avisos': []}
            if viejas:
                grupo = {'ediciones': [{'ruta': r, 'albumes': ids[r]} for r in viejas + [nueva]]}
                proteger = [x for x in self.almacen.rutas_ubicadas() if x.rstrip('/') not in viejas]
                # la carpeta que se reprocesó (o los discos de una unión) SON el álbum nuevo: no se les exige
                # cobertura (caso Elvis «Today», 17-11-2026: MusicBrainz corrigió un título y se saltó el reemplazo)
                cam0 = a.get('cambios') or {}
                # (al ubicar, `ruta` pasa a ser la carpeta nueva: la reprocesada está en cambios.reproceso_de; caso
                # Fleetwood Mac «1969 to 1974», 17-11-2026: el box reprocesado se quedó por una pista con otro título)
                propias = ({(a.get('ruta') or '').rstrip('/'), (cam0.get('reproceso_de') or '').rstrip('/')} - {''}
                           if a.get('origen') == 'reproceso' else set())
                propias |= {os.path.realpath(u).rstrip('/') for u in cam0.get('union') or []}
                propias |= {u.rstrip('/') for u in cam0.get('union') or []}
                exigir = set() if forzar else {r for r in viejas if r not in propias}
                exigir -= set(mismas)
                res = repetidos.eliminar(db, biblioteca, grupo, viejas, nueva, reg, proteger=proteger,
                                         exigir_cobertura=exigir, solo_base=mismas)
                viejas = [r for r in viejas if r not in res.get('saltadas', [])]
                for r in viejas:                     # filas de Ingesta de las ediciones que salieron (si las ubicó ella)
                    discos = [x for x in self.almacen.rutas_ubicadas()     # y de sus carpetas de disco
                              if x.startswith(r + '/') and analisis.carpeta_album(x) == r and not os.path.isdir(x)]
                    for x in [r] + discos:
                        while True:
                            otra = self.almacen.fila_de_ruta(x)
                            if not otra or otra == aid:
                                break
                            self.almacen.borrar_album(otra)
            final = (rep.get('destino') or {}).get('final')
            if final and final.rstrip('/') != nueva and not os.path.exists(final):
                import sqlite3
                con = sqlite3.connect(db, timeout=60)
                try:
                    ajustar_mod.mover_carpeta(con, nueva, final)
                finally:
                    con.close()
                reg(f'Carpeta: «{os.path.basename(nueva)}» → «{os.path.basename(final)}»')
                campos = {'ubicado_en': final}
                if not rep.get('origen_entrada'):
                    campos['ruta'] = final
                self.almacen.actualizar(aid, **campos)
            cam = dict((self.almacen.album(aid) or {}).get('cambios') or {}, reemplazo_hecho=True)
            pend = [r for r in cam.get('reemplazo_pendiente') or [] if r not in viejas] if forzar else []
            pend = sorted(set(pend) | set(res.get('saltadas') or []))
            if pend:
                cam['reemplazo_pendiente'] = pend        # la ficha ofrece «Reemplazar igual» o «Dejar las dos»
            else:
                cam.pop('reemplazo_pendiente', None)
            self.almacen.actualizar(aid, cambios=json.dumps(cam, ensure_ascii=False))
            notas = self._por_que_falta(aid, a, nueva, res.get('sin_equivalente') or {})
            for n in notas:
                reg(f'  ↳ {n}')
            for r in viejas:
                self.almacen.anotar(None, r, 'reemplazo', f'Reemplazada por «{os.path.basename(final or nueva)}»')
            for r in res.get('saltadas') or []:
                self.almacen.anotar(None, r, 'reemplazo', f'No se borró al reemplazarla por «{os.path.basename(final or nueva)}»'
                                    f' (pistas sin equivalente)')
            if viejas or res.get('saltadas'):
                self.almacen.anotar(aid, final or nueva, 'reemplazo',
                                    (f'Reemplazó a {", ".join("«" + os.path.basename(r) + "»" for r in viejas)}' if viejas
                                     else 'No reemplazó a la edición anterior')
                                    + (f'; quedó {", ".join("«" + os.path.basename(r) + "»" for r in res["saltadas"])}'
                                       if res.get('saltadas') else ''))
            if res.get('saltadas'):
                self.almacen.avisar('revision', f'{_nombre(a)}: la edición anterior NO se borró',
                                    (' · '.join(res['avisos'] + notas))[:900], aid)
            if viejas:
                self.almacen.avisar('ok', f'{_nombre(a)}: reemplazó a la edición anterior',
                                    f'{res["liberado"] / 1e9:.2f} GB liberados · {res["movidas"]} referencias '
                                    f'(escuchas, favoritos, playlists) pasadas al nuevo'
                                    + (f' · {len(res["avisos"]) - len(res.get("saltadas") or [])} aviso(s) en el registro'
                                       if len(res.get('avisos') or []) > len(res.get('saltadas') or []) else ''), aid)
        except Exception as e:
            log.error('Reemplazo %s:\n%s', aid, traceback.format_exc())
            reg(f'ERROR en el reemplazo: {type(e).__name__}: {e}')
            self.almacen.avisar('error', f'{_nombre(a)}: no se pudo reemplazar la edición anterior', str(e), aid)

    # ── etapa 3 ──
    def metadata(self, aid):
        a = self.almacen.album(aid)
        rep = a.get('reporte') or {}
        aj = self.almacen.ajustes()
        self.actual = aid
        self.almacen.actualizar(aid, estado='metadata', progreso='Metadata…')

        def reg(m):
            self.almacen.registrar(aid, m)
            self.almacen.actualizar(aid, progreso=m.strip()[:120])

        try:
            resultado = metadata.correr(a['ubicado_en'] or a['ruta'], aj, reg,
                                        richmeta_completo=bool((a.get('cambios') or {}).get('richmeta_completo')),
                                        letras=not (a.get('cambios') or {}).get('sin_letras'))
        except Exception as e:
            log.error('Metadata %s:\n%s', aid, traceback.format_exc())
            reg(f'ERROR: {type(e).__name__}: {e}')
            self.almacen.actualizar(aid, estado='error_metadata', progreso=None)
            self.almacen.avisar('error', f'Falló la metadata de {_nombre(a)}', str(e), aid)
            self.actual = None
            return
        ok = resultado.get('ok')
        cam = a.get('cambios') or {}
        lote = cam.pop('lote', None)
        limpiar = cam.pop('richmeta_completo', None) or lote
        self.almacen.actualizar(aid, estado='completado' if ok else 'error_metadata', progreso=None,
                                resultado=resultado, terminado=time.time(),
                                **({'cambios': json.dumps(cam, ensure_ascii=False)} if limpiar else {}))
        if ok and self.al_completar:
            try:
                self.al_completar(a['ubicado_en'] or a['ruta'])
            except Exception:  # noqa: BLE001
                log.warning('Tipo del álbum %s:\n%s', aid, traceback.format_exc())
        if ok and rep.get('reemplazar') and not cam.get('reemplazo_hecho'):
            self._reemplazar(aid, a, rep, aj, reg)
        elif not ok and rep.get('reemplazar') and not cam.get('reemplazo_hecho'):
            self.almacen.avisar('revision', f'{_nombre(a)}: no se reemplazó la edición anterior',
                                'La metadata del nuevo quedó incompleta; la anterior sigue en la biblioteca. '
                                'Cuando «Correr la metadata de nuevo» termine bien, se reemplaza.', aid)
        if ok and lote:
            pass
        elif ok:
            txt = 'Listo en Orbyte' + (f' · {len(resultado.get("advertencias", []))} advertencias'
                                       if resultado.get('advertencias') else '')
            self.almacen.avisar('ok', f'{_nombre(a)}: completo', txt, aid)
        else:
            self.almacen.avisar('error', f'{_nombre(a)}: la metadata quedó incompleta',
                                '; '.join(resultado.get('errores', [])[:2]), aid)
        self.actual = None


def borrar_union(almacen, ruta):
    """Borra la carpeta de enlaces que se armó en ingesta_datos/unir para «Unir como discos» (solo si está ahí)."""
    raiz = os.path.join(os.path.dirname(os.path.abspath(almacen.ruta)), 'unir')
    tanda = os.path.dirname(os.path.abspath(ruta or ''))
    if tanda.startswith(raiz + os.sep) and os.path.isdir(tanda):
        shutil.rmtree(tanda, ignore_errors=True)


def _ids_de(db, rutas, excluir=()):
    """Álbumes de Orbyte de cada edición: su carpeta y sus subcarpetas de disco («CD 1», «Disc 2»…). Otro álbum
    que esté dentro de la carpeta NO es de la edición (13-11-2026: «OMIR» tenía su carpeta en la del artista y un
    «Reemplazar» se llevó los 7 álbumes recién ubicados dentro de ella). Nada dentro de `excluir` (el nuevo)."""
    import sqlite3
    from .analisis import carpeta_album
    excluir = [x.rstrip('/') for x in excluir]
    con = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=30)
    try:
        out = {}
        for r in rutas:
            r = r.rstrip('/')
            ids = []
            for aid, path in con.execute('SELECT id, path FROM albums WHERE path=? OR path=? OR path LIKE ?',
                                         (r, r + '/', r.replace('%', '_') + '/%')):
                p = (path or '').rstrip('/')
                if p != r and carpeta_album(p) != r:
                    continue
                if p != r and r not in excluir and any(p == x or p.startswith(x + '/') for x in excluir):
                    continue
                ids.append(aid)
            out[r] = ids
        return out
    finally:
        con.close()


def _nombre(a):
    rep = a.get('reporte') or {}
    return f'{rep.get("artista") or a.get("artista") or "?"} — {rep.get("album") or a.get("album") or a.get("rel")}'


def _firma(a):
    import json
    try:
        return json.loads(a.get('firma') or '[]')
    except ValueError:
        return None
