"""Descubrir — recitales de las ticketeras chilenas sin API (02-12-2026, pedido de Niko).

Ticketmaster (Discovery API) casi no trae eventos de Chile, así que se suman las carteleras públicas de:
- Puntoticket: /Landing/ListadoEventosTodos/1000 (todo el calendario en una sola página, ~240 eventos);
- Ticketplus: /taxons/musica;
- Passline: fuera por ahora (su sitio bloquea las lecturas automáticas con 403).

Una sola lectura por fuente y por día (la recolección diaria de Descubrir), con pausa entre consultas. Solo HTTP y
lectura del HTML; nada de base de datos (eso lo decide app.py). Nunca lanza por errores de red: devuelve [] y anota
el problema en descubrir_fuentes.ultimo_error[fuente].

Cada evento sale como {id, nombre, artistas, slug, fecha (AAAA-MM-DD), recinto, comuna, enlace, imagen, fuente,
categoria}. Para cotejar con la biblioteca: candidatos_artista(nombre, slug).

Si una ticketera cambia el diseño de su sitio, su lector deja de encontrar eventos: tools/diagnostico_eventos.py lo
muestra (cuántos trajo cada fuente).
"""
import html as _html
import http.cookiejar
import json
import re
import urllib.parse
import urllib.request
from datetime import date, timedelta
from html.parser import HTMLParser

import descubrir_fuentes as f

UA_WEB = 'Mozilla/5.0 (X11; Linux x86_64) Orbyte/1.0 (servidor de musica personal; uso personal)'
f._PAUSA.update({'puntoticket': 3.0, 'ticketplus': 3.0, 'passline': 3.0})

_MESES = {'enero': 1, 'febrero': 2, 'marzo': 3, 'abril': 4, 'mayo': 5, 'junio': 6, 'julio': 7, 'agosto': 8,
          'septiembre': 9, 'setiembre': 9, 'octubre': 10, 'noviembre': 11, 'diciembre': 12}
_MESES_CORTOS = {'ene': 1, 'jan': 1, 'feb': 2, 'mar': 3, 'abr': 4, 'apr': 4, 'may': 5, 'jun': 6, 'jul': 7,
                 'ago': 8, 'aug': 8, 'sep': 9, 'set': 9, 'oct': 10, 'nov': 11, 'dic': 12, 'dec': 12}


def obtener_html(fuente, url):
    f._esperar(fuente)
    try:
        req = urllib.request.Request(url, headers={'User-Agent': UA_WEB, 'Accept': 'text/html,application/xhtml+xml',
                                                   'Accept-Language': 'es-CL,es;q=0.9'})
        # con galletas: Passline fija una y redirige; sin guardarla, la redirección se repite sin fin (02-12-2026)
        abridor = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        with abridor.open(req, timeout=20) as r:
            texto = r.read().decode(r.headers.get_content_charset() or 'utf-8', 'replace')
        f.ultimo_error.pop(fuente, None)
        return texto
    except Exception as e:  # noqa: BLE001 - una ticketera caída no frena la recolección
        f.ultimo_error[fuente] = f'{type(e).__name__}: {e}'[:200]
        return ''


# ------------------------------------------------------------------ lectura del HTML

class _Anclas(HTMLParser):
    """Cada <a href> con sus trozos de texto en orden (y cuáles van en negrita) y la primera imagen."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anclas = []
        self._pila = []          # anclas abiertas (pueden anidarse mal en HTML real)
        self._negrita = 0
        self.jsonld = []
        self._en_jsonld = False
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'a' and a.get('href'):
            self._pila.append({'href': a['href'], 'trozos': [], 'negritas': [], 'imagen': ''})
        elif tag in ('b', 'strong'):
            self._negrita += 1
        elif tag == 'img' and self._pila and not self._pila[-1]['imagen']:
            self._pila[-1]['imagen'] = a.get('data-src') or a.get('src') or ''
        elif tag == 'script' and (a.get('type') or '').lower() == 'application/ld+json':
            self._en_jsonld = True
            self._buf = []

    def handle_endtag(self, tag):
        if tag == 'a' and self._pila:
            self.anclas.append(self._pila.pop())
        elif tag in ('b', 'strong') and self._negrita:
            self._negrita -= 1
        elif tag == 'script' and self._en_jsonld:
            self._en_jsonld = False
            self.jsonld.append(''.join(self._buf))

    def handle_data(self, data):
        if self._en_jsonld:
            self._buf.append(data)
            return
        t = ' '.join(data.split())
        if t and self._pila:
            ancla = self._pila[-1]
            ancla['trozos'].append(t)
            if self._negrita:
                ancla['negritas'].append(t)


def _leer(html):
    p = _Anclas()
    try:
        p.feed(html or '')
    except Exception:  # noqa: BLE001 - HTML roto: lo que se alcanzó a leer
        pass
    return p


def _absoluta(base, href):
    return urllib.parse.urljoin(base, _html.unescape(href or ''))


def _eventos_jsonld(textos, fuente, base):
    """Eventos publicados como datos estructurados (schema.org Event), si la página los trae."""
    out = []

    def recorrer(x):
        if isinstance(x, list):
            for y in x:
                recorrer(y)
        elif isinstance(x, dict):
            tipo = x.get('@type')
            tipos = tipo if isinstance(tipo, list) else [tipo]
            if any(isinstance(t, str) and t.endswith('Event') for t in tipos):
                lugar = x.get('location') or {}
                if isinstance(lugar, list):
                    lugar = lugar[0] if lugar else {}
                dire = lugar.get('address') or {} if isinstance(lugar, dict) else {}
                comuna = dire.get('addressLocality', '') if isinstance(dire, dict) else ''
                artistas = x.get('performer') or []
                artistas = artistas if isinstance(artistas, list) else [artistas]
                img = x.get('image')
                img = img[0] if isinstance(img, list) and img else img
                url = _absoluta(base, x.get('url') or '')
                out.append({'id': url or x.get('name'), 'nombre': x.get('name') or '',
                            'artistas': [a.get('name') for a in artistas if isinstance(a, dict) and a.get('name')],
                            'slug': _slug(url), 'fecha': str(x.get('startDate') or '')[:10],
                            'recinto': lugar.get('name', '') if isinstance(lugar, dict) else '', 'comuna': comuna,
                            'enlace': url, 'imagen': img if isinstance(img, str) else '', 'fuente': fuente,
                            'categoria': ''})
            for v in x.values():
                if isinstance(v, (list, dict)):
                    recorrer(v)

    for t in textos:
        try:
            recorrer(json.loads(t))
        except (ValueError, TypeError):
            continue
    return [e for e in out if re.fullmatch(r'\d{4}-\d{2}-\d{2}', e['fecha'] or '')]


def _slug(url):
    p = urllib.parse.urlparse(url or '')
    partes = [x for x in p.path.split('/') if x]
    return partes[-1] if partes else ''


# ------------------------------------------------------------------ fechas en español

def fecha_es(texto, hoy=None):
    """«16 de abril 2027», «04 de diciembre 2026 - 05 de diciembre 2026» (la primera), «Domingo 28 de febrero»,
    «03/10/2026», «07 NOV» → AAAA-MM-DD. Sin año: la próxima vez que llega esa fecha."""
    hoy = hoy or date.today()
    t = f.normalizar(texto)
    m = re.search(r'\b(\d{1,2}) de ([a-z]+)(?: de)?(?: (\d{4}))?\b', t)
    if m and m.group(2) in _MESES:
        return _armar(int(m.group(1)), _MESES[m.group(2)], m.group(3), hoy)
    m = re.search(r'\b(\d{1,2})/(\d{1,2})/(\d{4})\b', texto or '')
    if m:
        return _armar(int(m.group(1)), int(m.group(2)), m.group(3), hoy)
    m = re.search(r'\b(\d{1,2}) ([a-z]{3})\b', t)
    if m and m.group(2) in _MESES_CORTOS:
        return _armar(int(m.group(1)), _MESES_CORTOS[m.group(2)], None, hoy)
    return ''


def _armar(dia, mes, anio, hoy):
    try:
        if anio:
            return date(int(anio), mes, dia).isoformat()
        d = date(hoy.year, mes, dia)
        if d < hoy - timedelta(days=1):
            d = date(hoy.year + 1, mes, dia)
        return d.isoformat()
    except ValueError:
        return ''


def _es_fecha(trozo):
    return bool(fecha_es(trozo))


# ------------------------------------------------------------------ Puntoticket

PUNTOTICKET = 'https://www.puntoticket.com/Landing/ListadoEventosTodos/1000'


def puntoticket_eventos():
    """Cada evento es un enlace «ticket · Recinto - Comuna · / Categoría · Nombre · fecha»."""
    html = obtener_html('puntoticket', PUNTOTICKET)
    if not html:
        return []
    p = _leer(html)
    out, vistos = [], set()
    for a in p.anclas:
        trozos = [t for t in a['trozos'] if t.lower() != 'ticket']
        idx_fecha = next((i for i, t in enumerate(trozos) if _es_fecha(t)), None)
        if idx_fecha is None or not any('/' in t for t in trozos[:idx_fecha]):
            continue
        antes = trozos[:idx_fecha]
        i_cat = next(i for i, t in enumerate(antes) if '/' in t)
        lugar = a['negritas'][0] if a['negritas'] else (antes[i_cat - 1] if i_cat > 0 else '')
        cat_y_mas = antes[i_cat]
        if cat_y_mas.startswith('/'):
            categoria = cat_y_mas[1:].strip()
        else:                                    # «Recinto - Comuna / Categoría» en un solo trozo
            lugar_t, _, categoria = cat_y_mas.partition('/')
            lugar = lugar or lugar_t.strip()
            categoria = categoria.strip()
        nombre = ' '.join(antes[i_cat + 1:]).strip()
        enlace = _absoluta(PUNTOTICKET, a['href'])
        if enlace in vistos:
            continue
        vistos.add(enlace)
        recinto, _, comuna = lugar.rpartition(' - ') if ' - ' in lugar else (lugar, '', '')
        if not comuna and ',' in lugar:
            recinto, _, comuna = lugar.rpartition(',')
        out.append({'id': _slug(enlace), 'nombre': nombre or _slug(enlace).replace('-', ' '), 'artistas': [],
                    'slug': _slug(enlace), 'fecha': fecha_es(trozos[idx_fecha]), 'recinto': recinto.strip(),
                    'comuna': comuna.strip(), 'enlace': enlace, 'imagen': a['imagen'], 'fuente': 'Puntoticket',
                    'categoria': categoria})
    return out or _eventos_jsonld(p.jsonld, 'Puntoticket', PUNTOTICKET)


# ------------------------------------------------------------------ Ticketplus

TICKETPLUS = 'https://ticketplus.cl/taxons/musica'


def ticketplus_eventos():
    """Tarjetas con título, recinto, fecha «07 NOV» (sin año) y precio; enlaces …/events/<slug>."""
    html = obtener_html('ticketplus', TICKETPLUS)
    if not html:
        return []
    p = _leer(html)
    por_enlace = {}
    for a in p.anclas:
        if '/events/' not in a['href']:
            continue
        enlace = _absoluta(TICKETPLUS, a['href'])
        enlace = re.sub(r'\?locale=[a-z]{2}/?', '/', enlace).replace('//events', '/events')
        d = por_enlace.setdefault(enlace, {'trozos': [], 'imagen': ''})
        d['trozos'] += [t for t in a['trozos'] if t not in d['trozos']]
        d['imagen'] = d['imagen'] or a['imagen']
    out = []
    for enlace, d in por_enlace.items():
        trozos = [t for t in d['trozos'] if not re.match(r'(?i)^(desde|from|comprar|info)', t) and 'CLP' not in t]
        idx_fecha = next((i for i, t in enumerate(trozos) if _es_fecha(t)), None)
        if idx_fecha is None or not trozos:
            continue
        nombre = trozos[0] if idx_fecha != 0 else _slug(enlace).replace('-', ' ')
        recinto = trozos[idx_fecha - 1] if idx_fecha >= 2 else ''
        out.append({'id': _slug(enlace), 'nombre': nombre, 'artistas': [], 'slug': _slug(enlace),
                    'fecha': fecha_es(trozos[idx_fecha]), 'recinto': recinto, 'comuna': '', 'enlace': enlace,
                    'imagen': d['imagen'], 'fuente': 'Ticketplus', 'categoria': 'Música'})
    return out or _eventos_jsonld(p.jsonld, 'Ticketplus', TICKETPLUS)


# ------------------------------------------------------------------ Passline

PASSLINE = ('https://www.passline.com/', 'https://www.passline.com/eventos')


def passline_eventos():
    """Enlaces /eventos/<slug> con nombre y fecha (o datos estructurados, si los trae)."""
    out, vistos = [], set()
    for url in PASSLINE:
        html = obtener_html('passline', url)
        if not html:
            continue
        p = _leer(html)
        hallados = _eventos_jsonld(p.jsonld, 'Passline', url)
        for a in p.anclas:
            if '/eventos/' not in a['href']:
                continue
            enlace = _absoluta(url, a['href']).split('?')[0]
            idx_fecha = next((i for i, t in enumerate(a['trozos']) if _es_fecha(t)), None)
            if idx_fecha is None:
                continue
            otros = [t for i, t in enumerate(a['trozos']) if i != idx_fecha]
            hallados.append({'id': _slug(enlace), 'nombre': otros[0] if otros else _slug(enlace).replace('-', ' '),
                             'artistas': [], 'slug': _slug(enlace), 'fecha': fecha_es(a['trozos'][idx_fecha]),
                             'recinto': otros[1] if len(otros) > 1 else '', 'comuna': otros[2] if len(otros) > 2 else '',
                             'enlace': enlace, 'imagen': a['imagen'], 'fuente': 'Passline', 'categoria': ''})
        for e in hallados:
            if e['enlace'] not in vistos:
                vistos.add(e['enlace'])
                out.append(e)
    return out


# ------------------------------------------------------------------ cotejo con la biblioteca

_RUIDO = re.compile(r'\b(19|20)\d{2}\b|\b(world|latin america|latinoamerica|south america|sudamerica)?\s*tour\b|'
                    r'\ben (chile|santiago|vina del mar|valparaiso|concepcion)\b|\bgira\b|\bconcierto\b|'
                    r'\blive\b|\ben vivo\b|\bshow\b|\bpresenta(n)?\b|\boficial\b|\bsold out\b')
_NO_ARTISTA = {'festival', 'concierto', 'fiesta', 'noche', 'gran', 'gala', 'tributo', 'tribute', 'homenaje', 'live',
               'musica', 'opera', 'ballet', 'sinfonica', 'orquesta', 'coro', 'show', 'especial', 'experiencia',
               'candlelight', 'tour'}
CATEGORIAS_FUERA = ('humor', 'stand', 'futbol', 'deporte', 'teatro', 'infantil', 'familia', 'exhibicion',
                    'patinaje', 'ilusionismo', 'cultura', 'gamer', 'comedia', 'magia', 'charla', 'feria', 'fonda',
                    'cerveza', 'cervecero', 'fan meeting')


def es_tributo(nombre):
    return bool(re.search(r'\b(tributo|tribute|homenaje|cover|candlelight|sinfonico a)\b', f.normalizar(nombre)))


def candidatos_artista(nombre, slug=''):
    """Nombres normalizados que podrían ser el artista: el nombre limpio (sin año, tour, «en Chile»…), cada trozo
    separado por « - », « + », « y », « en », comas… y los prefijos del nombre (para «Def Leppard Live 2026»)."""
    out = []

    def sumar(t):
        t = ' '.join(_RUIDO.sub(' ', t).split())
        if t and t not in out:
            out.append(t)

    for base in (f.normalizar(nombre), f.normalizar((slug or '').replace('-', ' '))):
        if not base:
            continue
        sumar(base)
        crudo = unicode_partes(nombre) if base == f.normalizar(nombre) else [base]
        for parte in crudo:
            sumar(parte)
        palabras = ' '.join(_RUIDO.sub(' ', base).split()).split()
        # prefijos de 2 palabras o más («def leppard live» → «def leppard»); uno de una sola palabra daba falsos
        # positivos («Jardineros del Space» no es «Jardineros»)
        for n in range(min(6, len(palabras)), 1, -1):
            sumar(' '.join(palabras[:n]))
    return out


def unicode_partes(nombre):
    """Trozos del nombre original (antes de normalizar, para no perder « - » ni las comas)."""
    crudo = (nombre or '').replace('–', '-').replace('—', '-')
    return [f.normalizar(p) for p in re.split(r'\s+-\s+|\s+\+\s+|\s*&\s*|,|:|\||/|•|·|\s+(?:y|and|x|feat\.?|ft\.?|con|en|vs\.?)\s+',
                                              crudo, flags=re.I) if f.normalizar(p)]


def artista_de(evento, por_nombre):
    """El artista de la biblioteca (id) de un evento, o None."""
    if es_tributo(evento.get('nombre', '')):
        return None
    cat = f.normalizar(evento.get('categoria', ''))
    if cat and any(x in cat for x in CATEGORIAS_FUERA):
        return None
    for a in evento.get('artistas') or []:
        n = f.normalizar(a)
        if n in por_nombre:
            return por_nombre[n]
    for c in candidatos_artista(evento.get('nombre', ''), evento.get('slug', '')):
        if c in por_nombre and c not in _NO_ARTISTA:
            return por_nombre[c]
    return None


# ------------------------------------------------------------------ ciudad

_CIUDADES_EN_TEXTO = {
    'antofagasta': 'Antofagasta', 'iquique': 'Iquique', 'arica': 'Arica', 'calama': 'Calama', 'copiapo': 'Copiapó',
    'la serena': 'La Serena/Coquimbo', 'coquimbo': 'La Serena/Coquimbo', 'valparaiso': 'Valparaíso',
    'vina del mar': 'Viña del Mar', 'concon': 'Viña del Mar', 'rancagua': 'Rancagua', 'talca': 'Talca',
    'chillan': 'Chillán', 'concepcion': 'Concepción', 'talcahuano': 'Concepción', 'temuco': 'Temuco',
    'valdivia': 'Valdivia', 'osorno': 'Osorno', 'puerto montt': 'Puerto Montt', 'chiloe': 'Chiloé',
    'punta arenas': 'Punta Arenas', 'san felipe': 'San Felipe', 'los andes': 'Los Andes', 'curico': 'Curicó',
}


def ciudad_evento(evento):
    """Ciudad de Descubrir: de la comuna si la trae; si no, de un nombre de ciudad en el recinto o el nombre del
    evento; si no, Santiago (donde se hace casi todo)."""
    if evento.get('comuna'):
        return f.ciudad_descubrir(evento['comuna'], evento.get('recinto', ''))
    texto = f.normalizar(' '.join([evento.get('recinto', ''), evento.get('nombre', '')]))
    for clave, ciudad in _CIUDADES_EN_TEXTO.items():
        if re.search(r'\b' + clave + r'\b', texto):
            return ciudad
    return f.ciudad_descubrir('', evento.get('recinto', ''))


# Passline queda fuera (02-12-2026): su sitio responde 403 a lecturas automáticas (protección contra bots), y esa
# protección no se intenta saltar. passline_eventos() se deja por si algún día publican una cartelera abierta.
FUENTES = (('Puntoticket', puntoticket_eventos), ('Ticketplus', ticketplus_eventos))
