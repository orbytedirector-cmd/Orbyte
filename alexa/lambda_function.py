"""
Skill de Alexa de Orbyte («Alexa, abre mi app de música») — versión 2, 17-12-2026.

Qué hace:
- Menú al abrir (voz en Echo Dot; voz + tarjetas tocables en Echo Show): Orbitron (playlist con IA), búsqueda
  directa en la biblioteca (artista, disco o canción, sin IA) y las playlists de la cuenta de la clave.
  «menú» vuelve a él en cualquier momento.
- «arma / crea una playlist de …» → Orbitron. «playlist X» / «mis playlists» → playlists. Cualquier otro
  «pon / reproduce X» → búsqueda directa; si no encuentra nada, ofrece Orbitron.
- Reproducción con la cola guardada en el servidor (alexa_colas.py): siguiente, anterior, pausa, continúa,
  volver a empezar, aleatorio sí/no, repetir cola (por defecto) / repetir canción / no repetir, modo infinito
  (al terminar sigue con música parecida), «qué está sonando», «más de este artista».

El token de cada pista lleva solo {c: cola, i: posición, t: pista, s: nonce}; el resto lo sabe el servidor.

Variables de entorno (consola de Lambda):
  ORBYTE_BASE_URL  -> URL pública de Orbyte (Tailscale Funnel), sin barra final.
  ORBYTE_TOKEN     -> clave de Alexa (`alx_…`) de ./clave_alexa.sh generar; la cuenta se cambia con
                      ./clave_alexa.sh cuenta.

Tiempos (bug real visto en CloudWatch, 31-10-2026): Alexa corta a los 8 s desde que manda el pedido. Las llamadas a
Orbitron se miden contra ese plazo (incluido el arranque en frío), con un reintento si la conexión falla rápido y
«Buscando…» inmediato (respuesta progresiva).

Los eventos de AudioPlayer (PlaybackNearlyFinished, Stopped…) no tienen sesión: lo que hay que recordar entre
pedidos va en DynamoDB (persistent attributes), y el nonce de cada pedido descarta avisos tardíos de una
reproducción anterior (bug real, Ticket 42 Lote 13).
"""

import json
import logging
import os
import re
import time
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timezone
from xml.sax.saxutils import escape as xml_escape

warnings.filterwarnings("ignore", category=SyntaxWarning)

import boto3
import requests
from requests.adapters import HTTPAdapter
from botocore.config import Config as BotoConfig
from ask_sdk_core.skill_builder import CustomSkillBuilder
from ask_sdk_core.dispatch_components import AbstractRequestHandler, AbstractExceptionHandler
from ask_sdk_core.utils import is_request_type, is_intent_name
from ask_sdk_dynamodb.adapter import DynamoDbAdapter
from ask_sdk_model.interfaces.audioplayer import (
    PlayDirective, StopDirective, PlayBehavior, AudioItem, Stream, AudioItemMetadata,
)
from ask_sdk_model.interfaces.display import Image, ImageInstance
from ask_sdk_model.interfaces.alexa.presentation.apl import RenderDocumentDirective

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ORBYTE_BASE_URL = os.environ.get("ORBYTE_BASE_URL", "").rstrip("/")
ORBYTE_TOKEN = os.environ.get("ORBYTE_TOKEN", "")
INVOCACION = "mi app de música"     # como se le habla a la skill en los consejos hablados

LOGO_ART_URL = f"{ORBYTE_BASE_URL}/static/icon-512.png"
LOGO_BACKGROUND_URL = f"{ORBYTE_BASE_URL}/static/og-image.png"

# DynamoDB con timeout corto: si falla, que falle rápido y se conteste algo (Ticket 42, Lote 6).
_boto_config = BotoConfig(connect_timeout=2, read_timeout=2, retries={"max_attempts": 1})
DYNAMODB_TABLE_NAME = os.environ.get("DYNAMODB_TABLE_NAME", "OrbyteAlexaSkillState")
dynamodb_adapter = DynamoDbAdapter(
    table_name=DYNAMODB_TABLE_NAME,
    create_table=True,
    dynamodb_resource=boto3.resource("dynamodb", config=_boto_config),
)

ORBYTE_CONNECT_TIMEOUT = 3.0
ALEXA_PRESUPUESTO_S = 8.0
MARGEN_RESPUESTA_S = 0.9
ARRANQUE_EN_FRIO_S = 1.5
PL_POR_PAGINA = 6

_http = requests.Session()
_http.mount("https://", HTTPAdapter(pool_connections=2, pool_maxsize=4, max_retries=0))
_http.mount("http://", HTTPAdapter(pool_connections=2, pool_maxsize=4, max_retries=0))
_hilos = ThreadPoolExecutor(max_workers=4)
_arranque_en_frio = [True]

# ── Textos ───────────────────────────────────────────────────────────────

MENU_VOZ = "¿Qué ponemos?"
MENU_CORTO = "Di una banda, un disco o una playlist."
AYUDA = ("Di «pon» y un nombre, «arma una playlist de», o «mis playlists». Mientras suena: siguiente, pausa, "
         "continúa o aleatorio. ¿Qué quieres?")
PROMPT_ORBITRON = "¿Playlist de qué? Di «playlist de» y lo que quieras."
PROMPT_BUSCAR = "¿Qué banda, disco o canción?"
SPEAK_SLOW_ERROR = "Orbitron está tardando más de lo normal en armar la lista. Prueba de nuevo en un momento."
SPEAK_CONNECT_ERROR = "No pude conectarme con Orbyte. Revisa que el servidor esté prendido y prueba de nuevo."
SPEAK_AUTH_ERROR = "Orbyte no aceptó la clave de Alexa. En el servidor revisa con clave alexa estado."
SPEAK_GENERIC_ERROR = "Tuve un problema con Orbyte. Prueba de nuevo en un momento."
SPEAK_NO_RESULTS = "Orbitron no encontró nada para eso en tu biblioteca. Prueba pedirlo de otra forma."
SPEAK_NO_MORE_TRACKS = "No hay más canciones en la cola."
SPEAK_NO_PREVIOUS = "No hay una canción anterior."
SPEAK_NADA_SONANDO = "No hay música de Orbyte sonando ahora."


def _x(texto):
    return xml_escape(str(texto or ""))


# ── Orbyte (HTTP) ──────────────────────────────────────────────────────────

class OrbyteError(Exception):
    """motivo: 'conexion' | 'lento' | 'clave' | 'servidor'."""

    def __init__(self, motivo, detalle=""):
        super().__init__(f"{motivo}: {detalle}")
        self.motivo = motivo


def _api(metodo, path, cuerpo=None, params=None, timeout=(3.0, 4.0)):
    if not ORBYTE_BASE_URL or not ORBYTE_TOKEN:
        raise OrbyteError("clave", "sin configurar")
    try:
        r = _http.request(metodo, f"{ORBYTE_BASE_URL}{path}", json=cuerpo, params=params or {},
                          headers={"Authorization": f"Bearer {ORBYTE_TOKEN}"}, timeout=timeout)
    except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError) as e:
        raise OrbyteError("conexion", str(e))
    except requests.exceptions.ReadTimeout as e:
        raise OrbyteError("lento", str(e))
    except requests.exceptions.RequestException as e:
        raise OrbyteError("servidor", str(e))
    if r.status_code in (401, 403):
        raise OrbyteError("clave", f"HTTP {r.status_code}")
    if r.status_code == 404:
        return {"error": "not_found"}
    if r.status_code >= 400:
        raise OrbyteError("servidor", f"HTTP {r.status_code}")
    return r.json()


def _hablar_error(e):
    return {"conexion": SPEAK_CONNECT_ERROR, "clave": SPEAK_AUTH_ERROR,
            "lento": SPEAK_SLOW_ERROR}.get(getattr(e, "motivo", ""), SPEAK_GENERIC_ERROR)


def _plazo_pedido(handler_input):
    """Hora (time.monotonic) en que hay que dejar de esperar a Orbitron para alcanzar a responder."""
    ahora = time.monotonic()
    transcurrido = None
    try:
        ts = handler_input.request_envelope.request.timestamp
        if ts is not None:
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            t = (datetime.now(timezone.utc) - ts).total_seconds()
            if 0 <= t < 5:
                transcurrido = t
    except Exception:  # noqa: BLE001
        pass
    if transcurrido is None:
        transcurrido = ARRANQUE_EN_FRIO_S if _arranque_en_frio[0] else 0.3
    restante = ALEXA_PRESUPUESTO_S - MARGEN_RESPUESTA_S - transcurrido
    try:
        restante = min(restante, handler_input.context.get_remaining_time_in_millis() / 1000.0 - 0.5)
    except Exception:  # noqa: BLE001
        pass
    return ahora + max(restante, 1.5)


def _post_ai_playlist(raw_query, connect_s, read_s):
    resp = _http.post(
        f"{ORBYTE_BASE_URL}/api/v1/ai/playlist",
        headers={"Authorization": f"Bearer {ORBYTE_TOKEN}"},
        json={"query": raw_query, "provider_order": ["groq", "gemini"]},
        timeout=(connect_s, read_s),
    )
    if resp.status_code in (401, 403):
        raise OrbyteError("clave", f"HTTP {resp.status_code}")
    if resp.status_code >= 500:
        raise OrbyteError("servidor", f"HTTP {resp.status_code}")
    resp.raise_for_status()
    d = resp.json()
    return d.get("tracks") or [], (d.get("entities") or {}).get("artists") or []


def call_orbyte_playlist(raw_query, plazo):
    """POST a /api/v1/ai/playlist (Orbitron), cortando exacto en `plazo`. Devuelve (pistas, artistas que entendió) o OrbyteError."""
    if not ORBYTE_BASE_URL or not ORBYTE_TOKEN:
        raise OrbyteError("clave", "sin configurar")
    inicio = time.monotonic()
    intento = 0
    while True:
        intento += 1
        restante = plazo - time.monotonic()
        if restante <= 0.3:
            raise OrbyteError("lento", "sin tiempo")
        fut = _hilos.submit(_post_ai_playlist, raw_query, min(ORBYTE_CONNECT_TIMEOUT, restante), restante)
        try:
            tracks, artistas = fut.result(timeout=restante)
            logger.info("ai/playlist OK en %d ms (intento %d, %d pistas, query=%r)",
                        (time.monotonic() - inicio) * 1000, intento, len(tracks), raw_query)
            return tracks, artistas
        except FutureTimeout:
            raise OrbyteError("lento", "plazo agotado")
        except OrbyteError:
            raise
        except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError) as e:
            quedan = plazo - time.monotonic()
            logger.warning("ai/playlist: falla de conexión (intento %d, %s); quedan %.1f s", intento, type(e).__name__, quedan)
            if intento >= 2 or quedan < 2.5:
                raise OrbyteError("conexion", str(e))
        except requests.exceptions.ReadTimeout:
            raise OrbyteError("lento", "read timeout")
        except requests.exceptions.RequestException as e:
            raise OrbyteError("servidor", str(e))


def _calentar_conexion():
    try:
        _http.get(f"{ORBYTE_BASE_URL}/api/v1/alexa/track/0",
                  headers={"Authorization": f"Bearer {ORBYTE_TOKEN}"}, timeout=(3.0, 2.0))
    except requests.exceptions.RequestException:
        pass


def _enviar_buscando(handler_input, texto):
    """Respuesta progresiva: Alexa dice `texto` de inmediato mientras Orbitron arma la lista."""
    try:
        sistema = handler_input.request_envelope.context.system
        url = f"{sistema.api_endpoint.rstrip('/')}/v1/directives"
        cuerpo = {
            "header": {"requestId": handler_input.request_envelope.request.request_id},
            "directive": {"type": "VoicePlayer.Speak", "speech": f"<speak>{_x(texto)}</speak>"},
        }
        r = requests.post(url, json=cuerpo, headers={"Authorization": f"Bearer {sistema.api_access_token}"},
                          timeout=(1.0, 1.5))
        return r.status_code in (200, 204)
    except Exception as e:  # noqa: BLE001
        logger.warning("No se pudo enviar la respuesta progresiva: %s", e)
    return False


# ── Pistas, tokens y respuestas de AudioPlayer ─────────────────────────────

def stream_url_for(track_id):
    return f"{ORBYTE_BASE_URL}/api/v1/alexa/stream/{track_id}?token={ORBYTE_TOKEN}"


def metadata_for(track):
    track = track or {}
    cover = track.get("cover_url")
    return AudioItemMetadata(
        title=track.get("title") or "Orbyte",
        subtitle=track.get("artist_name") or "",
        art=Image(sources=[ImageInstance(url=f"{ORBYTE_BASE_URL}{cover}" if cover else LOGO_ART_URL)]),
        background_image=Image(sources=[ImageInstance(url=LOGO_BACKGROUND_URL)]),
    )


def make_token(cola, i, track_id, nonce):
    return json.dumps({"c": cola, "i": i, "t": track_id, "s": nonce}, separators=(",", ":"))


def parse_token(token):
    """dict {c, i, t, s} o None (tokens de la versión anterior también vuelven, sin cola)."""
    try:
        d = json.loads(token)
    except (TypeError, ValueError):
        return None
    if not isinstance(d, dict):
        return None
    return {"c": d.get("c"), "i": d.get("i"), "t": d.get("t"), "s": d.get("s")}


def _audio_actual(handler_input):
    """(token, offset_ms) de lo que el dispositivo está reproduciendo o tenía en pausa."""
    try:
        ap = handler_input.request_envelope.context.audio_player
        if ap and ap.token:
            return ap.token, ap.offset_in_milliseconds or 0
    except AttributeError:
        pass
    try:
        attrs = handler_input.attributes_manager.persistent_attributes
        tok = attrs.get("stopped_token") or attrs.get("last_token")
        if tok:
            return tok, attrs.get("stopped_offset_ms", 0) if tok == attrs.get("stopped_token") else 0
    except Exception:  # noqa: BLE001
        pass
    return None, 0


def _play(behavior, cola, i, track, nonce, offset=0, anterior=None):
    return PlayDirective(
        play_behavior=behavior,
        audio_item=AudioItem(
            stream=Stream(token=make_token(cola, i, track["id"], nonce), url=stream_url_for(track["id"]),
                          offset_in_milliseconds=offset,
                          expected_previous_token=anterior if behavior == PlayBehavior.ENQUEUE else None),
            metadata=metadata_for(track),
        ),
    )


def iniciar_reproduccion(handler_input, data, hablar):
    """Arranca una cola recién creada en el servidor (respuesta de /api/v1/alexa/reproducir)."""
    nonce = uuid.uuid4().hex[:8]
    attrs = handler_input.attributes_manager.persistent_attributes
    attrs.clear()
    attrs["session_nonce"] = nonce
    handler_input.attributes_manager.persistent_attributes = attrs
    handler_input.attributes_manager.save_persistent_attributes()
    _sesion(handler_input).clear()
    rb = handler_input.response_builder
    if hablar:
        rb.speak(hablar)
    rb.add_directive(_play(PlayBehavior.REPLACE_ALL, data["cola"], data["i"], data["track"], nonce))
    rb.set_should_end_session(True)
    logger.info("Reproduciendo cola %s (%s, %s pistas): %s", data["cola"], data.get("origen"), data.get("total"), hablar)
    return rb.response


def _texto_inicio(d):
    nombre, artista = _x(d.get("nombre")), _x(d.get("artista"))
    if d.get("tipo") in ("pista", "album"):
        return f"Va {nombre}, de {artista}."
    if d.get("tipo") in ("artista", "playlist"):
        return f"Va {nombre}."
    return "Va."


def _cola_y_pos(handler_input):
    token, offset = _audio_actual(handler_input)
    d = parse_token(token) if token else None
    if not d or not d.get("c"):
        return None, token, offset
    return d, token, offset


def _mover(handler_input, paso):
    """Siguiente (1) / anterior (-1) pedido por el usuario: reemplaza lo que suena."""
    d, _token, _ = _cola_y_pos(handler_input)
    rb = handler_input.response_builder
    if not d:
        return rb.speak(SPEAK_NADA_SONANDO).response
    try:
        n = _api("GET", f"/api/v1/alexa/cola/{d['c']}/pista", params={"i": d["i"], "t": d["t"], "paso": paso})
    except OrbyteError as e:
        return rb.speak(_hablar_error(e)).response
    if n.get("fin") or n.get("error"):
        return rb.speak(SPEAK_NO_PREVIOUS if paso < 0 else SPEAK_NO_MORE_TRACKS).response
    return rb.add_directive(_play(PlayBehavior.REPLACE_ALL, n["cola"], n["i"], n["track"], d["s"])).response


def _cambiar_modo(handler_input, hablar, **cambios):
    """Aleatorio / repetir / infinito mientras suena: no corta la canción, reemplaza lo encolado."""
    d, _token, _ = _cola_y_pos(handler_input)
    rb = handler_input.response_builder
    if not d:
        return rb.speak(SPEAK_NADA_SONANDO).response
    try:
        m = _api("POST", f"/api/v1/alexa/cola/{d['c']}/modo", {"i": d["i"], "t": d["t"], **cambios})
    except OrbyteError as e:
        return rb.speak(_hablar_error(e)).response
    if m.get("error"):
        return rb.speak(SPEAK_NADA_SONANDO).response
    if hablar:
        rb.speak(hablar)
    sig = m.get("siguiente")
    if sig:
        rb.add_directive(_play(PlayBehavior.REPLACE_ENQUEUED, m["cola"], sig["i"], sig["track"], d["s"]))
    return rb.response


# ── Menú ───────────────────────────────────────────────────────────────────

def _menu_apl():
    tarjeta = lambda clave, titulo, sub: {  # noqa: E731
        "type": "TouchWrapper", "grow": 1, "shrink": 1, "spacing": "16dp",
        "onPress": [{"type": "SendEvent", "arguments": ["menu", clave]}],
        "item": {"type": "Frame", "backgroundColor": "#0D0D0D", "borderColor": "#C8920A", "borderWidth": "2dp",
                 "borderRadius": "18dp", "height": "100%",
                 "item": {"type": "Container", "paddingLeft": "20dp", "paddingRight": "20dp", "paddingTop": "24dp",
                          "justifyContent": "center", "height": "100%", "items": [
                              {"type": "Text", "text": titulo, "color": "#F5C518", "fontSize": "34dp",
                               "fontWeight": "bold", "textAlign": "center"},
                              {"type": "Text", "text": sub, "color": "#BBBBBB", "fontSize": "20dp",
                               "textAlign": "center", "paddingTop": "10dp"}]}},
    }
    return {
        "type": "APL", "version": "2024.1",
        "mainTemplate": {"item": {
            "type": "Container", "width": "100vw", "height": "100vh", "backgroundColor": "black",
            "paddingLeft": "4vw", "paddingRight": "4vw", "paddingTop": "5vh", "paddingBottom": "6vh",
            "items": [
                {"type": "Text", "text": "ORBYTE", "color": "#F5C518", "fontSize": "40dp", "fontWeight": "bold",
                 "textAlign": "center", "letterSpacing": "6dp"},
                {"type": "Text", "text": "¿Qué ponemos?", "color": "#EFEFEF", "fontSize": "24dp",
                 "textAlign": "center", "paddingBottom": "20dp"},
                {"type": "Container", "direction": "row", "grow": 1, "items": [
                    tarjeta("buscar", "Reproducir", "«pon …»"),
                    tarjeta("orbitron", "IA", "«arma una playlist de…»"),
                    tarjeta("playlists", "Playlists", "«mis playlists»"),
                ]},
            ]}},
    }


def _menu(handler_input, intro=""):
    _hilos.submit(_calentar_conexion)
    s = handler_input.attributes_manager.session_attributes
    s.clear()
    s["modo"] = "menu"
    rb = handler_input.response_builder
    rb.speak(intro + MENU_VOZ).ask(MENU_CORTO)
    if device_supports_apl(handler_input):
        rb.add_directive(RenderDocumentDirective(token="orbyte-menu", document=_menu_apl()))
    return rb.response


def device_supports_apl(handler_input):
    try:
        interfaces = handler_input.request_envelope.context.system.device.supported_interfaces
        return bool(interfaces and interfaces.alexa_presentation_apl)
    except AttributeError:
        return False


# ── Rutas de un pedido hablado ─────────────────────────────────────────────

_RE_PLAYLIST = re.compile(r"\b(playlists?|plailists?|pleilists?|play list)\b")
_RE_ALEATORIO = re.compile(r"\b(?:(?:de forma|en forma|de manera|en modo|en)\s+)?(?:aleatori[ao]s?|random|mezclad[ao]s?)\b"
                           r"|\baleatoriamente\b")
_RE_ORBITRON = re.compile(r"^(?:orbitron\s+)?(?:arma|ármame|armame|crea|créame|creame|haz|hazme|genera|generame|"
                          r"prepara|preparame|prepárame)\s+(?:(?:una|un|me una|me un)\s+)?"
                          r"(?:playlist|lista|mezcla|seleccion|selección)\b")


def _es_pedido_de_playlist(texto):
    """«playlist» en cualquier parte, o «lista» al comienzo (sin contar «de forma aleatoria» y similares)."""
    t = " ".join((texto or "").lower().split())
    if _RE_ORBITRON.match(t):
        return False
    if _RE_PLAYLIST.search(t):
        return True
    t = " ".join(_RE_ALEATORIO.sub(" ", t).split())
    return re.match(r"^(?:(?:la|mi|una|las|mis)\s+)?listas?\b", t) is not None


def _orbitron(handler_input, pedido):
    if not pedido:
        return handler_input.response_builder.speak(PROMPT_ORBITRON).ask(PROMPT_ORBITRON).response
    plazo = _plazo_pedido(handler_input)
    try:            # si es solo un artista («top 5 de Death») lo resuelve la biblioteca, sin IA
        directo = _api("POST", "/api/v1/alexa/reproducir", {"fuente": "orbitron", "consulta": pedido}, timeout=(1.5, 1.5))
    except OrbyteError as e:
        logger.warning("orbitron directo: %s; sigo con la IA", e)
        directo = {}
    if directo.get("resultado") == "ok":
        return iniciar_reproduccion(handler_input, directo, _texto_inicio(directo))
    pedido = directo.get("consulta") or pedido
    buscando = _hilos.submit(_enviar_buscando, handler_input, f"Armando {pedido}")
    try:
        tracks, artistas = call_orbyte_playlist(pedido, plazo)
        if not tracks:
            return handler_input.response_builder.speak(SPEAK_NO_RESULTS).response
        data = _api("POST", "/api/v1/alexa/reproducir",
                    {"fuente": "ids", "ids": [t.get("id") for t in tracks], "titulo": pedido, "artistas": artistas},
                    timeout=(2.0, 2.0))
    except OrbyteError as e:
        return handler_input.response_builder.speak(_hablar_error(e)).response
    if data.get("resultado") == "sin_artista":
        texto = f"No encontré a {_x(data.get('artista'))} en tu biblioteca. ¿Qué otra cosa pongo?"
        return handler_input.response_builder.speak(texto).ask(MENU_CORTO).response
    if data.get("resultado") != "ok":
        return handler_input.response_builder.speak(SPEAK_NO_RESULTS).response
    try:
        dijo = buscando.result(timeout=0.3)
    except FutureTimeout:
        dijo = False
    return iniciar_reproduccion(handler_input, data, None if dijo else f"Va {_x(pedido)}.")


def _buscar(handler_input, consulta):
    try:
        data = _api("POST", "/api/v1/alexa/reproducir", {"fuente": "busqueda", "consulta": consulta})
    except OrbyteError as e:
        return handler_input.response_builder.speak(_hablar_error(e)).response
    if data.get("resultado") == "ok":
        return iniciar_reproduccion(handler_input, data, _texto_inicio(data))
    texto = data.get("consulta") or consulta
    s = handler_input.attributes_manager.session_attributes
    s["pendiente_orbitron"] = texto
    return (handler_input.response_builder
            .speak(f"No encontré {_x(texto)} en tu biblioteca. ¿Quieres que Orbitron arme una playlist con eso?")
            .ask("¿Le pido a Orbitron una playlist con eso? Sí o no.").response)


def _pedido(handler_input, texto):
    """Reparte un pedido libre: playlists, Orbitron o búsqueda directa."""
    t = (texto or "").strip()
    tl = " ".join(t.lower().split())
    if tl in ("menu", "menú", "menú principal", "el menú", "inicio"):
        return _menu(handler_input)
    if _es_pedido_de_playlist(tl):
        if tl in ("mis playlists", "mis listas", "las playlists", "playlists", "mis playlist"):
            return _ofrecer_listado(handler_input)
        return _manejar_pedido_playlist(handler_input, t)
    m = _RE_ORBITRON.match(tl)
    if m or tl.startswith("orbitron"):
        resto = tl[m.end():] if m else tl[len("orbitron"):]
        resto = re.sub(r"^\s*(?:de|con|para)\s+", "", resto).strip()
        return _orbitron(handler_input, resto or t)
    return _buscar(handler_input, t)


# ── Playlists de la cuenta ─────────────────────────────────────────────────

def _hablar_lista(items):
    return "; ".join(f"{p['numero']}, {_x(p['name'])}" for p in items)


PLAYLISTS_APL_DOCUMENT = {
    "type": "APL", "version": "2024.1",
    "mainTemplate": {
        "parameters": ["payload"],
        "item": {
            "type": "Container", "width": "100vw", "height": "100vh", "backgroundColor": "black",
            "paddingLeft": "5vw", "paddingRight": "5vw", "paddingTop": "4vh",
            "items": [
                {"type": "Text", "text": "${payload.data.titulo}", "color": "#F5C518", "fontSize": "34dp",
                 "fontWeight": "bold", "paddingBottom": "12dp"},
                {"type": "Sequence", "width": "100%", "grow": 1, "data": "${payload.data.items}", "items": [{
                    "type": "TouchWrapper",
                    "onPress": [{"type": "SendEvent", "arguments": ["playlist", "${data.id}"]}],
                    "item": {
                        "type": "Container", "direction": "row", "alignItems": "center",
                        "paddingTop": "8dp", "paddingBottom": "8dp",
                        "items": [
                            {"type": "Text", "text": "${data.numero}", "color": "#C8920A", "fontSize": "32dp",
                             "fontWeight": "bold", "width": "60dp"},
                            {"type": "Image", "source": "${data.portada}", "width": "72dp", "height": "72dp",
                             "borderRadius": "8dp", "scale": "best-fill"},
                            {"type": "Container", "paddingLeft": "20dp", "grow": 1, "shrink": 1, "items": [
                                {"type": "Text", "text": "${data.name}", "color": "#EFEFEF", "fontSize": "28dp", "maxLines": 1},
                                {"type": "Text", "text": "${data.sub}", "color": "#888888", "fontSize": "20dp", "maxLines": 1},
                            ]},
                        ],
                    },
                }]},
                {"type": "Text", "text": "Di «menú» para volver", "color": "#666666", "fontSize": "18dp",
                 "paddingBottom": "2vh"},
            ],
        },
    },
}


def _lista_apl(handler_input, titulo, items):
    if not device_supports_apl(handler_input) or not items:
        return
    datos = {"titulo": titulo, "items": [{
        "id": str(p["id"]), "numero": str(p["numero"]), "name": p["name"],
        "sub": f"{p['track_count']} pistas" + {"compartida": " · compartida", "recomendada": " · recomendada"}.get(p.get("origen"), ""),
        "portada": f"{ORBYTE_BASE_URL}{p['portada']}" if p.get("portada") else LOGO_ART_URL,
    } for p in items]}
    handler_input.response_builder.add_directive(
        RenderDocumentDirective(token="orbyte-playlists", document=PLAYLISTS_APL_DOCUMENT, datasources={"data": datos}))


def _guardar_opciones(handler_input, items, modo, desde=0, total=0, aleatorio=False):
    s = handler_input.attributes_manager.session_attributes
    s["modo"] = "playlists"
    s["pl_opciones"] = {str(p["numero"]): p["id"] for p in items}
    s["pl_nombres"] = {str(p["id"]): p["name"] for p in items}
    s["pl_modo"] = modo
    s["pl_desde"] = desde
    s["pl_total"] = total
    s["pl_aleatorio"] = bool(aleatorio)


def _ofrecer_listado(handler_input, desde=0, aleatorio=False, intro=""):
    try:
        d = _api("GET", "/api/v1/alexa/playlists", params={"desde": desde, "n": PL_POR_PAGINA})
    except OrbyteError as e:
        return handler_input.response_builder.speak(_hablar_error(e)).response
    items, total = d.get("playlists", []), d.get("total", 0)
    rb = handler_input.response_builder
    if not items:
        if not total:
            return rb.speak(intro + "No tienes playlists en Orbyte todavía. " + MENU_CORTO).ask(MENU_CORTO).response
        return rb.speak(intro + "No hay más playlists. Di un número para elegir, o «menú».").ask("¿Qué número?").response
    _guardar_opciones(handler_input, items, "lista", desde, total, aleatorio)
    quedan = total - (desde + len(items))
    mas = ", o «más»" if quedan > 0 else ""
    if device_supports_apl(handler_input):
        rb.speak(f"{intro}Elige un número{mas}.").ask("¿Qué número?")
    else:
        rb.speak(f"{intro}{_hablar_lista(items)}. Di el número{mas}.").ask("¿Qué número?")
    _lista_apl(handler_input, "Tus playlists", items)
    return rb.response


def _reproducir_playlist(handler_input, playlist_id, aleatorio):
    try:
        data = _api("POST", "/api/v1/alexa/reproducir",
                    {"fuente": "playlist", "playlist_id": playlist_id, "aleatorio": bool(aleatorio)})
    except OrbyteError as e:
        return handler_input.response_builder.speak(_hablar_error(e)).response
    if data.get("resultado") != "ok":
        return handler_input.response_builder.speak("Esa playlist está vacía o ya no existe.").response
    return iniciar_reproduccion(handler_input, data, _texto_inicio(data))


def _manejar_pedido_playlist(handler_input, consulta):
    try:
        d = _api("POST", "/api/v1/alexa/playlists/buscar", {"consulta": consulta})
    except OrbyteError as e:
        return handler_input.response_builder.speak(_hablar_error(e)).response
    aleatorio = bool(d.get("aleatorio"))
    if d.get("resultado") == "una":
        return _reproducir_playlist(handler_input, d["playlist"]["id"], aleatorio)
    if d.get("resultado") == "varias":
        items = d.get("opciones", [])
        _guardar_opciones(handler_input, items, "varias", 0, len(items), aleatorio)
        rb = handler_input.response_builder
        leer = "" if device_supports_apl(handler_input) else f": {_hablar_lista(items)}"
        rb.speak(f"Encontré {len(items)}{leer}. ¿Cuál?").ask("¿Qué número?")
        _lista_apl(handler_input, "¿Cuál?", items)
        return rb.response
    return _ofrecer_listado(handler_input, 0, aleatorio, intro="No encontré esa playlist. ")


def _sesion(handler_input):
    """session_attributes, o {} en pedidos sin sesión (eventos de AudioPlayer / PlaybackController)."""
    try:
        return handler_input.attributes_manager.session_attributes or {}
    except Exception:  # noqa: BLE001 - AttributesManagerException fuera de sesión
        return {}


def _slot(handler_input, nombre):
    try:
        slots = handler_input.request_envelope.request.intent.slots or {}
        v = slots.get(nombre).value if slots.get(nombre) else None
        return (v or "").strip()
    except AttributeError:
        return ""


# ── Handlers: menú y pedidos ───────────────────────────────────────────────

class LaunchRequestHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_request_type("LaunchRequest")(handler_input)

    def handle(self, handler_input):
        return _menu(handler_input)


class MenuIntentHandler(AbstractRequestHandler):
    """«menú», «volver al menú», «inicio» (y AMAZON.NavigateHomeIntent): vuelve al menú sin cerrar la skill."""

    def can_handle(self, handler_input):
        return is_intent_name("MenuIntent")(handler_input) or is_intent_name("AMAZON.NavigateHomeIntent")(handler_input)

    def handle(self, handler_input):
        return _menu(handler_input)


class MenuTouchHandler(AbstractRequestHandler):
    """Toque en una tarjeta del menú del Echo Show."""

    def can_handle(self, handler_input):
        if not is_request_type("Alexa.Presentation.APL.UserEvent")(handler_input):
            return False
        args = getattr(handler_input.request_envelope.request, "arguments", None) or []
        return len(args) >= 2 and args[0] == "menu"

    def handle(self, handler_input):
        opcion = handler_input.request_envelope.request.arguments[1]
        s = handler_input.attributes_manager.session_attributes
        rb = handler_input.response_builder
        if opcion == "orbitron":
            s["modo"] = "orbitron"
            return rb.speak(PROMPT_ORBITRON).ask(PROMPT_ORBITRON).response
        if opcion == "buscar":
            s["modo"] = "buscar"
            return rb.speak(PROMPT_BUSCAR).ask(PROMPT_BUSCAR).response
        return _ofrecer_listado(handler_input)


class BuscarIntentHandler(AbstractRequestHandler):
    """«reproducir», respuesta al menú."""

    def can_handle(self, handler_input):
        return is_intent_name("BuscarIntent")(handler_input)

    def handle(self, handler_input):
        handler_input.attributes_manager.session_attributes["modo"] = "buscar"
        return handler_input.response_builder.speak(PROMPT_BUSCAR).ask(PROMPT_BUSCAR).response


class OrbitronIntentHandler(AbstractRequestHandler):
    """«arma una playlist de …», «pídele a Orbitron …»."""

    def can_handle(self, handler_input):
        return is_intent_name("OrbitronIntent")(handler_input)

    def handle(self, handler_input):
        return _orbitron(handler_input, _slot(handler_input, "Pedido"))


class PlayMusicIntentHandler(AbstractRequestHandler):
    """«pon / reproduce / busca …»: búsqueda directa (o playlists / Orbitron si la frase lo dice)."""

    def can_handle(self, handler_input):
        return is_intent_name("PlayMusicIntent")(handler_input)

    def handle(self, handler_input):
        texto = _slot(handler_input, "SearchQuery")
        if not texto:
            return handler_input.response_builder.speak("No te escuché bien. " + MENU_CORTO).ask(MENU_CORTO).response
        return _pedido(handler_input, texto)


class BandaIntentHandler(AbstractRequestHandler):
    """Un nombre con o sin «pon» («Death») y «top 5 de Death». El tipo BANDA del modelo lleva los artistas de la
    biblioteca (generar_modelo.py) para que el Echo reconozca los nombres en inglés."""

    def can_handle(self, handler_input):
        return is_intent_name("BandaIntent")(handler_input) or is_intent_name("LoMejorDeIntent")(handler_input)

    def handle(self, handler_input):
        banda = _slot(handler_input, "Banda")
        if not banda:
            return handler_input.response_builder.speak(PROMPT_BUSCAR).ask(MENU_CORTO).response
        if is_intent_name("LoMejorDeIntent")(handler_input):
            numero = _slot(handler_input, "Numero")
            return _buscar(handler_input, f"top {numero} de {banda}" if numero.isdigit() else f"lo mejor de {banda}")
        if _sesion(handler_input).get("modo") == "orbitron":
            return _orbitron(handler_input, banda)
        return _pedido(handler_input, banda)


class YesIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.YesIntent")(handler_input)

    def handle(self, handler_input):
        pendiente = _sesion(handler_input).get("pendiente_orbitron")
        if pendiente:
            return _orbitron(handler_input, pendiente)
        return _menu(handler_input)


class NoIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.NoIntent")(handler_input)

    def handle(self, handler_input):
        handler_input.attributes_manager.session_attributes.pop("pendiente_orbitron", None)
        return handler_input.response_builder.speak("Bueno. " + MENU_CORTO).ask(MENU_CORTO).response


class MasDeIntentHandler(AbstractRequestHandler):
    """«más de este artista» (lo que suena) o «más de Soda Stereo»."""

    def can_handle(self, handler_input):
        return is_intent_name("MasDeIntent")(handler_input)

    def handle(self, handler_input):
        artista = _slot(handler_input, "Artista")
        cuerpo = {"fuente": "mas_de"}
        if artista and artista.lower() not in ("este artista", "esto", "este", "lo mismo", "esta banda", "este grupo"):
            cuerpo["artista"] = artista
        else:
            d, _t, _o = _cola_y_pos(handler_input)
            if not d:
                return handler_input.response_builder.speak(
                    "No sé de qué artista. Dime, por ejemplo: más de Soda Stereo.").ask("¿De qué artista?").response
            cuerpo["track_id"] = d["t"]
        try:
            data = _api("POST", "/api/v1/alexa/reproducir", cuerpo)
        except OrbyteError as e:
            return handler_input.response_builder.speak(_hablar_error(e)).response
        if data.get("resultado") != "ok":
            return handler_input.response_builder.speak("No encontré más canciones de ese artista.").response
        return iniciar_reproduccion(handler_input, data, f"Va más de {_x(data.get('nombre'))}.")


# ── Handlers: playlists ────────────────────────────────────────────────────

class PlayPlaylistIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("PlayPlaylistIntent")(handler_input)

    def handle(self, handler_input):
        consulta = _slot(handler_input, "Consulta")
        return _manejar_pedido_playlist(handler_input, consulta) if consulta else _ofrecer_listado(handler_input)


class ListPlaylistsIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("ListPlaylistsIntent")(handler_input)

    def handle(self, handler_input):
        return _ofrecer_listado(handler_input)


class ChoosePlaylistIntentHandler(AbstractRequestHandler):
    """«la dos», «número tres»: elige de lo ofrecido (o del listado general, por posición)."""

    def can_handle(self, handler_input):
        return is_intent_name("ChoosePlaylistIntent")(handler_input)

    def handle(self, handler_input):
        s = handler_input.attributes_manager.session_attributes
        rb = handler_input.response_builder
        try:
            numero = int(_slot(handler_input, "Numero"))
        except ValueError:
            return rb.speak("No entendí el número. ¿Cuál?").ask("¿Qué número?").response
        if s.get("modo") == "menu" and numero in (1, 2, 3):        # «uno / dos / tres» en el menú
            if numero == 1:
                s["modo"] = "buscar"
                return rb.speak(PROMPT_BUSCAR).ask(PROMPT_BUSCAR).response
            if numero == 2:
                s["modo"] = "orbitron"
                return rb.speak(PROMPT_ORBITRON).ask(PROMPT_ORBITRON).response
            return _ofrecer_listado(handler_input)
        opciones = s.get("pl_opciones") or {}
        aleatorio = bool(s.get("pl_aleatorio"))
        if str(numero) in opciones:
            return _reproducir_playlist(handler_input, opciones[str(numero)], aleatorio)
        if s.get("pl_modo") == "varias":
            return rb.speak(f"Solo hay {len(opciones)} opciones. ¿Cuál número?").ask("¿Qué número?").response
        try:
            d = _api("GET", "/api/v1/alexa/playlists", params={"desde": numero - 1, "n": 1})
        except OrbyteError as e:
            return rb.speak(_hablar_error(e)).response
        items = d.get("playlists", [])
        if numero < 1 or not items:
            return rb.speak(f"No hay una playlist número {numero}. Tienes {d.get('total', 0)}. ¿Cuál?").ask("¿Qué número?").response
        return _reproducir_playlist(handler_input, items[0]["id"], aleatorio)


class MorePlaylistsIntentHandler(AbstractRequestHandler):
    """«más» / «siguientes» mientras se lee el listado (también AMAZON.NextIntent en ese momento)."""

    def can_handle(self, handler_input):
        if is_intent_name("MorePlaylistsIntent")(handler_input):
            return True
        # Ojo: los eventos de AudioPlayer no tienen sesión y leer session_attributes ahí revienta. Ese error, en
        # la versión del 14-12, cortaba TODOS los eventos (por eso la playlist «Mago» tocaba una pista y paraba).
        return is_intent_name("AMAZON.NextIntent")(handler_input) and _sesion(handler_input).get("pl_modo") == "lista"

    def handle(self, handler_input):
        s = handler_input.attributes_manager.session_attributes
        desde = int(s.get("pl_desde", 0)) + PL_POR_PAGINA if s.get("pl_modo") == "lista" else 0
        return _ofrecer_listado(handler_input, desde, bool(s.get("pl_aleatorio")))


class PlaylistTouchHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        if not is_request_type("Alexa.Presentation.APL.UserEvent")(handler_input):
            return False
        args = getattr(handler_input.request_envelope.request, "arguments", None) or []
        return len(args) >= 2 and args[0] == "playlist"

    def handle(self, handler_input):
        s = _sesion(handler_input)
        try:
            pid = int(handler_input.request_envelope.request.arguments[1])
        except (TypeError, ValueError):
            return handler_input.response_builder.response
        return _reproducir_playlist(handler_input, pid, bool(s.get("pl_aleatorio")))


# ── Handlers: control de reproducción ──────────────────────────────────────

def _es(*nombres):
    return lambda hi: any(is_intent_name(n)(hi) or is_request_type(n)(hi) for n in nombres)


class PauseHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return _es("AMAZON.PauseIntent", "PlaybackController.PauseCommandIssued")(handler_input)

    def handle(self, handler_input):
        return handler_input.response_builder.add_directive(StopDirective()).response


class ResumeHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return _es("AMAZON.ResumeIntent", "PlaybackController.PlayCommandIssued")(handler_input)

    def handle(self, handler_input):
        d, token, offset = _cola_y_pos(handler_input)
        rb = handler_input.response_builder
        if not d:
            return rb.speak(SPEAK_NADA_SONANDO + " " + MENU_CORTO).ask(MENU_CORTO).response
        try:
            info = _api("GET", f"/api/v1/alexa/cola/{d['c']}", params={"i": d["i"], "t": d["t"]}, timeout=(2.0, 2.0))
            track = info.get("track") or {"id": d["t"]}
        except OrbyteError:
            track = {"id": d["t"]}
        # Token nuevo en cada reanudación: con el mismo, el Echo Show podría dejar en pantalla la portada y el
        # título de antes (26-12-2026). parse_token ignora «r» y el nonce «s» no cambia.
        token = json.dumps({**d, "r": uuid.uuid4().hex[:6]}, separators=(",", ":"))
        logger.info("Continúa: token=%s offset=%s título=%r", token, offset, track.get("title"))
        return rb.add_directive(PlayDirective(
            play_behavior=PlayBehavior.REPLACE_ALL,
            audio_item=AudioItem(stream=Stream(token=token, url=stream_url_for(d["t"]), offset_in_milliseconds=offset),
                                 metadata=metadata_for(track)))).response


class NextHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return _es("AMAZON.NextIntent", "PlaybackController.NextCommandIssued")(handler_input)

    def handle(self, handler_input):
        return _mover(handler_input, 1)


class PreviousHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return _es("AMAZON.PreviousIntent", "PlaybackController.PreviousCommandIssued")(handler_input)

    def handle(self, handler_input):
        return _mover(handler_input, -1)


class StartOverHandler(AbstractRequestHandler):
    """«vuelve a empezar» / «repite» (AMAZON.RepeatIntent): la canción actual desde el comienzo."""

    def can_handle(self, handler_input):
        return _es("AMAZON.StartOverIntent", "AMAZON.RepeatIntent")(handler_input)

    def handle(self, handler_input):
        d, _token, _ = _cola_y_pos(handler_input)
        if not d:
            return handler_input.response_builder.speak(SPEAK_NADA_SONANDO).response
        try:
            n = _api("GET", f"/api/v1/alexa/cola/{d['c']}/pista", params={"i": d["i"], "t": d["t"], "paso": 0})
        except OrbyteError as e:
            return handler_input.response_builder.speak(_hablar_error(e)).response
        if n.get("error"):
            return handler_input.response_builder.speak(SPEAK_NADA_SONANDO).response
        return handler_input.response_builder.add_directive(
            _play(PlayBehavior.REPLACE_ALL, n["cola"], n["i"], n["track"], d["s"])).response


class ShuffleHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return _es("AMAZON.ShuffleOnIntent", "AMAZON.ShuffleOffIntent", "AleatorioOnIntent")(handler_input)

    def handle(self, handler_input):
        on = not is_intent_name("AMAZON.ShuffleOffIntent")(handler_input)
        return _cambiar_modo(handler_input, "Aleatorio activado." if on else "Aleatorio desactivado; sigo en orden.",
                             aleatorio=on)


class LoopHandler(AbstractRequestHandler):
    """«repite» la cola / «deja de repetir». Repetir la cola es lo normal."""

    def can_handle(self, handler_input):
        return _es("AMAZON.LoopOnIntent", "AMAZON.LoopOffIntent")(handler_input)

    def handle(self, handler_input):
        on = is_intent_name("AMAZON.LoopOnIntent")(handler_input)
        return _cambiar_modo(handler_input, "Repetiré la lista." if on else "Ya no repito: al terminar la lista, paro.",
                             repetir="cola" if on else "no")


class RepeatSongIntentHandler(AbstractRequestHandler):
    """«repite esta canción»: la misma una y otra vez (hasta «siguiente» o «deja de repetir»)."""

    def can_handle(self, handler_input):
        return is_intent_name("RepeatSongIntent")(handler_input)

    def handle(self, handler_input):
        return _cambiar_modo(handler_input, "Repitiendo esta canción.", repetir="una")


class InfinitoIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return _es("InfinitoOnIntent", "InfinitoOffIntent")(handler_input)

    def handle(self, handler_input):
        on = is_intent_name("InfinitoOnIntent")(handler_input)
        texto = ("Modo infinito activado: al terminar la lista sigo con música parecida." if on
                 else "Modo infinito desactivado.")
        return _cambiar_modo(handler_input, texto, infinito=on)


class NowPlayingIntentHandler(AbstractRequestHandler):
    """«qué está sonando», «qué canción es»."""

    def can_handle(self, handler_input):
        return is_intent_name("NowPlayingIntent")(handler_input)

    def handle(self, handler_input):
        d, _t, _o = _cola_y_pos(handler_input)
        rb = handler_input.response_builder
        if not d:
            return rb.speak(SPEAK_NADA_SONANDO).response
        try:
            e = _api("GET", f"/api/v1/alexa/cola/{d['c']}", params={"i": d["i"], "t": d["t"]})
        except OrbyteError as err:
            return rb.speak(_hablar_error(err)).response
        t = e.get("track") or {}
        if not t.get("title"):
            return rb.speak(SPEAK_NADA_SONANDO).response
        modos = []
        if e.get("aleatorio"):
            modos.append("en aleatorio")
        modos.append({"cola": "repitiendo la lista", "una": "repitiendo esta canción"}.get(e.get("repetir"), "sin repetir"))
        if e.get("infinito"):
            modos.append("con modo infinito")
        disco = f", del disco {_x(t.get('album_name'))}" if t.get("album_name") else ""
        return rb.speak(f"Está sonando {_x(t['title'])}, de {_x(t.get('artist_name'))}{disco}. "
                        f"Canción {e.get('i', 0) + 1} de {e.get('total')}, {', '.join(modos)}.").response


# ── Handlers: eventos de AudioPlayer ───────────────────────────────────────

class PlaybackNearlyFinishedHandler(AbstractRequestHandler):
    """Encola la que sigue según la cola del servidor (aleatorio, repetir, infinito)."""

    def can_handle(self, handler_input):
        return is_request_type("AudioPlayer.PlaybackNearlyFinished")(handler_input)

    def handle(self, handler_input):
        token = handler_input.request_envelope.request.token
        d = parse_token(token)
        rb = handler_input.response_builder
        if not d or not d.get("c"):
            return rb.response
        n = None
        for intento in (1, 2):                         # un reintento antes de dejar que la música se corte
            try:
                n = _api("GET", f"/api/v1/alexa/cola/{d['c']}/pista",
                         params={"i": d["i"], "t": d["t"], "paso": 1, "auto": 1}, timeout=(2.5, 3.0))
                break
            except OrbyteError as e:
                logger.warning("PlaybackNearlyFinished: intento %d falló (%s)", intento, e)
        logger.info("PlaybackNearlyFinished: token=%s → %s", token,
                    "fin" if not n or n.get("fin") else f"i={n.get('i')} t={n['track']['id']}")
        if not n or n.get("fin") or n.get("error"):
            return rb.response
        return rb.add_directive(_play(PlayBehavior.ENQUEUE, n["cola"], n["i"], n["track"], d["s"], anterior=token)).response


class PlaybackStoppedHandler(AbstractRequestHandler):
    """Guarda token + posición para «continúa» (persistente: estos eventos no traen sesión)."""

    def can_handle(self, handler_input):
        return is_request_type("AudioPlayer.PlaybackStopped")(handler_input)

    def handle(self, handler_input):
        req = handler_input.request_envelope.request
        attrs = handler_input.attributes_manager.persistent_attributes
        d = parse_token(req.token) or {}
        if d.get("s") != attrs.get("session_nonce"):
            logger.warning("PlaybackStopped IGNORADO (nonce viejo): %s", req.token)
            return handler_input.response_builder.response
        attrs["stopped_token"] = req.token
        attrs["stopped_offset_ms"] = req.offset_in_milliseconds
        handler_input.attributes_manager.persistent_attributes = attrs
        handler_input.attributes_manager.save_persistent_attributes()
        return handler_input.response_builder.response


class PlaybackStartedOrFinishedHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return _es("AudioPlayer.PlaybackStarted", "AudioPlayer.PlaybackFinished")(handler_input)

    def handle(self, handler_input):
        req = handler_input.request_envelope.request
        attrs = handler_input.attributes_manager.persistent_attributes
        d = parse_token(req.token) or {}
        if d.get("s") != attrs.get("session_nonce"):
            return handler_input.response_builder.response
        attrs["last_token"] = req.token
        if is_request_type("AudioPlayer.PlaybackStarted")(handler_input):
            attrs.pop("stopped_token", None)
            attrs.pop("stopped_offset_ms", None)
        handler_input.attributes_manager.persistent_attributes = attrs
        handler_input.attributes_manager.save_persistent_attributes()
        return handler_input.response_builder.response


class PlaybackFailedHandler(AbstractRequestHandler):
    """Si una pista falla, salta a la siguiente en vez de dejar silencio."""

    def can_handle(self, handler_input):
        return is_request_type("AudioPlayer.PlaybackFailed")(handler_input)

    def handle(self, handler_input):
        req = handler_input.request_envelope.request
        logger.error("AudioPlayer.PlaybackFailed: %s", getattr(req, "error", None))
        d = parse_token(getattr(req, "token", None))
        rb = handler_input.response_builder
        if not d or not d.get("c"):
            return rb.response
        try:
            n = _api("GET", f"/api/v1/alexa/cola/{d['c']}/pista", params={"i": d["i"], "t": d["t"], "paso": 1})
        except OrbyteError:
            return rb.response
        if n.get("fin") or n.get("error"):
            return rb.response
        return rb.add_directive(_play(PlayBehavior.REPLACE_ALL, n["cola"], n["i"], n["track"], d["s"])).response


class PlaybackControllerOtrosHandler(AbstractRequestHandler):
    """Otros botones (Echo Show) que no requieren nada."""

    def can_handle(self, handler_input):
        return is_request_type("PlaybackController")(handler_input) or \
            str(getattr(handler_input.request_envelope.request, "object_type", "")).startswith("PlaybackController")

    def handle(self, handler_input):
        return handler_input.response_builder.response


# ── Handlers: varios ───────────────────────────────────────────────────────

class HelpIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.HelpIntent")(handler_input)

    def handle(self, handler_input):
        return handler_input.response_builder.speak(AYUDA).ask(MENU_CORTO).response


class FallbackIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.FallbackIntent")(handler_input)

    def handle(self, handler_input):
        modo = _sesion(handler_input).get("modo")
        texto = {"orbitron": "Empieza con «arma una playlist de». Por ejemplo: arma una playlist de jazz para leer.",
                 "buscar": "No te entendí. Repite el nombre.",
                 "playlists": "Di el número de la playlist, «más», o «menú»."}.get(modo, "No entendí eso. " + MENU_CORTO)
        return handler_input.response_builder.speak(texto).ask(texto).response


class CancelOrStopIntentHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return _es("AMAZON.CancelIntent", "AMAZON.StopIntent")(handler_input)

    def handle(self, handler_input):
        return handler_input.response_builder.add_directive(StopDirective()).set_should_end_session(True).response


class SessionEndedRequestHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        return is_request_type("SessionEndedRequest")(handler_input)

    def handle(self, handler_input):
        return handler_input.response_builder.response


class CatchAllExceptionHandler(AbstractExceptionHandler):
    def can_handle(self, handler_input, exception):
        return True

    def handle(self, handler_input, exception):
        logger.error("Excepción no manejada: %s", exception, exc_info=True)
        try:
            tipo = handler_input.request_envelope.request.object_type
        except AttributeError:
            tipo = ""
        if str(tipo).startswith(("AudioPlayer", "PlaybackController")):
            return handler_input.response_builder.response     # estos eventos no pueden hablar
        return handler_input.response_builder.speak(SPEAK_GENERIC_ERROR).response


sb = CustomSkillBuilder(persistence_adapter=dynamodb_adapter)
for h in (
    LaunchRequestHandler(), MenuIntentHandler(), MenuTouchHandler(), PlaylistTouchHandler(),
    OrbitronIntentHandler(), PlayPlaylistIntentHandler(), ListPlaylistsIntentHandler(), ChoosePlaylistIntentHandler(),
    MorePlaylistsIntentHandler(),          # antes que NextHandler: «siguiente» mientras se lee el listado
    MasDeIntentHandler(), BuscarIntentHandler(), BandaIntentHandler(), PlayMusicIntentHandler(), YesIntentHandler(), NoIntentHandler(),
    PauseHandler(), ResumeHandler(), NextHandler(), PreviousHandler(), StartOverHandler(),
    ShuffleHandler(), LoopHandler(), RepeatSongIntentHandler(), InfinitoIntentHandler(), NowPlayingIntentHandler(),
    PlaybackNearlyFinishedHandler(), PlaybackStoppedHandler(), PlaybackStartedOrFinishedHandler(),
    PlaybackFailedHandler(), PlaybackControllerOtrosHandler(),
    HelpIntentHandler(), FallbackIntentHandler(), CancelOrStopIntentHandler(), SessionEndedRequestHandler(),
):
    sb.add_request_handler(h)
sb.add_exception_handler(CatchAllExceptionHandler())

_lambda_handler = sb.lambda_handler()


def handler(event, context):
    try:
        return _lambda_handler(event, context)
    finally:
        _arranque_en_frio[0] = False
