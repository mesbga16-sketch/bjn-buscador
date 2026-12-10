"""
BJN Buscador - Servidor Flask + API pública del BJN
Adaptador del endpoint JSON público del BJN con timeouts y extracción de texto.
- POST /api/buscar  -> devuelve {job_id} inmediatamente (no bloquea)
- GET  /api/job/:id -> devuelve {status:'pending'|'done'|'error', ...}
- POST /api/detalle -> idem
- POST /api/pagina  -> idem
"""

from flask import Flask, request, jsonify, send_from_directory
import re, os, uuid, threading, queue, time, unicodedata, html, subprocess
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from urllib.parse import parse_qs, quote_plus, unquote, urlencode, urlparse
import httpx
from bs4 import BeautifulSoup
from citations import extraer_citas

app = Flask(__name__, static_folder='public')
PORT = int(os.environ.get('PORT', 3737))

BJN_BASE_URL = os.environ.get(
    'BJN_BASE_URL', 'https://bjn.poderjudicial.gub.uy'
).rstrip('/')
BJN_SIMPLE = f'{BJN_BASE_URL}/'
BJN_API_SEARCH = f'{BJN_BASE_URL}/api/search'
BJN_PAGE_SIZE = 10
BJN_API_TIMEOUT_SECONDS = float(os.environ.get('BJN_API_TIMEOUT_SECONDS', '60'))
IMPO_BASE = 'https://impo.com.uy/bases'
IMPO_TIPO_PATH = {'ley': 'leyes', 'decreto': 'decretos', 'decreto_ley': 'decretos-ley'}

_BJN_SEARCH_TYPE_MAP = {
    'TODAS_LAS_PALABRAS': 'todos',
    'FRASE_EXACTA': 'frase',
    'ALGUNA_PALABRA': 'alguna',
    'MAXIMIZAR_RESULTADOS': 'maximizar',
    'TODOS': 'todos',
    'FRASE': 'frase',
    'ALGUNA': 'alguna',
    'MAXIMIZAR': 'maximizar',
}
_BJN_SORT_MAP = {
    'RELEVANCIA': 'Relevancia',
    'FECHA_DESCENDENTE': 'Fecha descendente',
    'FECHA_ASCENDENTE': 'Fecha ascendente',
}


def _bjn_build_search_payload(data: dict, page: int = 1) -> dict:
    """Translate the app's legacy controls into the current public BJN API."""
    tipo = str(data.get('tipoBusqueda') or 'TODAS_LAS_PALABRAS').strip().upper()
    orden = str(data.get('ordenar') or 'RELEVANCIA').strip().upper()
    try:
        page_number = max(1, int(page))
    except (TypeError, ValueError):
        page_number = 1
    payload = {
        'searchQuery': re.sub(r'\s+', ' ', str(data.get('texto') or '')).strip(),
        'tipoBusqueda': _BJN_SEARCH_TYPE_MAP.get(tipo, 'todos'),
        'ordenarPor': _BJN_SORT_MAP.get(orden, 'Relevancia'),
        'page': page_number,
        'size': BJN_PAGE_SIZE,
    }
    if 'sinonimos' in data:
        payload['sinonimos'] = bool(data.get('sinonimos'))
    return payload


def _bjn_page_info(payload: dict, page: int) -> dict:
    hits_block = payload.get('hits') or {}
    total_block = hits_block.get('total', 0)
    if isinstance(total_block, dict):
        total = int(total_block.get('value') or 0)
        relation = str(total_block.get('relation') or 'eq').lower()
    else:
        total = int(total_block or 0)
        relation = 'eq'
    page_number = max(1, int(page))
    has_next = page_number * BJN_PAGE_SIZE < total
    if relation == 'gte' and total >= 10_000:
        has_next = True
    return {
        'hasNext': has_next,
        'hasPrev': page_number > 1,
        'pageText': f'Página {page_number} · {total:,} resultados'.replace(',', '.'),
    }


def _bjn_fetch_search_page(data: dict, page: int = 1) -> tuple[list[dict], dict]:
    """Fetch one page from the BJN's current public JSON search endpoint."""
    request_data = _bjn_build_search_payload(data, page=page)
    response = httpx.post(
        BJN_API_SEARCH,
        json=request_data,
        headers={
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'Origin': BJN_BASE_URL,
            'Referer': BJN_SIMPLE,
            'User-Agent': 'BJN-Buscador/2.0',
        },
        timeout=httpx.Timeout(BJN_API_TIMEOUT_SECONDS, connect=10.0),
    )
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code == 429 and payload.get('requiresCaptcha'):
        raise RuntimeError(
            'El BJN solicitó una verificación CAPTCHA para esta búsqueda. '
            'No se pudo continuar automáticamente.'
        )
    if response.status_code < 200 or response.status_code >= 300:
        message = payload.get('message') or payload.get('error') or response.text[:300]
        raise RuntimeError(f'La API actual del BJN respondió HTTP {response.status_code}: {message}')
    hits_block = payload.get('hits')
    if not isinstance(hits_block, dict) or not isinstance(hits_block.get('hits'), list):
        raise RuntimeError('La API actual del BJN devolvió un formato de resultados no reconocido.')
    return hits_block['hits'], _bjn_page_info(payload, page)


def _bjn_plain_text(markup: str) -> str:
    soup = BeautifulSoup(str(markup or ''), 'html.parser')
    for tag in soup(['script', 'style', 'head']):
        tag.decompose()
    text = re.sub(r'\s+', ' ', soup.get_text(separator=' ', strip=True)).strip()
    return re.sub(r'\s+([,.;:!?])', r'\1', text)


def _bjn_extract_snippet(text: str, query: str, limit: int = 400) -> str:
    plain = _bjn_plain_text(text)
    if len(plain) <= limit:
        return plain
    query_terms = [term for term in re.findall(r'\w+', query or '', flags=re.UNICODE) if len(term) > 1]
    phrase_pattern = r'(?<!\w)' + r'\s+'.join(re.escape(term) for term in query_terms) + r'(?!\w)'
    phrase_match = re.search(phrase_pattern, plain, flags=re.IGNORECASE) if query_terms else None
    positions = ([phrase_match.start()] if phrase_match else [
        match.start() for term in query_terms
        if (match := re.search(re.escape(term), plain, flags=re.IGNORECASE))
    ])
    start = max(0, min(positions, default=0) - limit // 3)
    end = min(len(plain), start + limit)
    if end < len(plain):
        end = plain.rfind(' ', start, end) or end
    snippet = plain[start:end].strip()
    return ('…' if start else '') + snippet + ('…' if end < len(plain) else '')


def _bjn_map_hit_to_result(hit: dict, query: str = '') -> dict:
    source = hit.get('_source') or {}
    number = str(source.get('numero') or '').strip()
    decision_type = str(source.get('tipo') or '').strip()
    court = str(source.get('sede') or '').strip()
    procedure = str(source.get('procedimiento') or '').strip()
    full_text = str(source.get('textoSensible') or '')
    title = f'Sentencia N.º {number}' if number else 'Sentencia sin identificador'
    return {
        'index': 0,
        'titulo': title,
        'numero': number,
        'tipo': decision_type,
        'tribunal': court,
        'proceso': procedure,
        'iue': str(source.get('ficha') or '').strip(),
        'extracto': _bjn_extract_snippet(full_text, query),
        '_bjn_id': str(hit.get('_id') or ''),
    }


def _bjn_detail_from_hit(hit: dict) -> dict:
    source = hit.get('_source') or {}
    number = str(source.get('numero') or '').strip()
    title = f'Sentencia N.º {number}' if number else 'Sentencia sin identificador'
    return {
        'titulo': title,
        'detalle': _bjn_plain_text(source.get('textoSensible') or ''),
        'popup_url': BJN_SIMPLE,
    }

# IA opcional: la clave permanece en las variables del servidor y nunca se envía al frontend.
AI_API_KEY = os.environ.get('OPENAI_API_KEY', '').strip()
AI_API_BASE = os.environ.get('OPENAI_API_BASE', 'https://api.openai.com/v1').rstrip('/')
AI_MODEL = os.environ.get('BJN_AI_MODEL', 'gpt-4o-mini').strip()
AI_MAX_INPUT_CHARS = int(os.environ.get('BJN_AI_MAX_INPUT_CHARS', '6000'))
AI_WINDOW_SECONDS = int(os.environ.get('BJN_AI_WINDOW_SECONDS', '60'))
AI_MAX_REQUESTS_PER_WINDOW = int(os.environ.get('BJN_AI_MAX_REQUESTS_PER_WINDOW', '8'))
_ai_requests = {}
_ai_requests_lock = threading.Lock()

# ─── Job store ────────────────────────────────────────────────────────────────
JOB_TTL_SECONDS = int(os.environ.get('JOB_TTL_SECONDS', '300'))
_jobs      = {}
_jobs_lock = threading.Lock()
_BJN_HIT_CACHE = {}
_BJN_HIT_CACHE_TTL = int(os.environ.get('BJN_HIT_CACHE_TTL', '300'))
_BJN_HIT_CACHE_MAX = 250


def _purge_jobs():
    """Elimina jobs vencidos para que una instancia de Render no crezca sin límite."""
    now = time.monotonic()
    with _jobs_lock:
        expired = []
        for jid, job in _jobs.items():
            reference = job.get('completed_at') or job.get('created_at', now)
            if now - reference > JOB_TTL_SECONDS:
                expired.append(jid)
        for jid in expired:
            _jobs.pop(jid, None)


def _new_job():
    _purge_jobs()
    jid = str(uuid.uuid4())
    with _jobs_lock:
        _jobs[jid] = {
            'status': 'pending',
            'result': None,
            'error': None,
            'created_at': time.monotonic(),
        }
    return jid


def _finish_job(jid, result=None, error=None):
    with _jobs_lock:
        if jid in _jobs:
            _jobs[jid]['status'] = 'done' if result is not None else 'error'
            _jobs[jid]['result'] = result
            _jobs[jid]['error']  = error
            _jobs[jid]['completed_at'] = time.monotonic()


def _bjn_cache_hit(hit: dict) -> None:
    hit_id = str(hit.get('_id') or '').strip()
    if not hit_id:
        return
    now = time.monotonic()
    with _jobs_lock:
        expired = [
            key for key, (created, _) in _BJN_HIT_CACHE.items()
            if now - created > _BJN_HIT_CACHE_TTL
        ]
        for key in expired:
            _BJN_HIT_CACHE.pop(key, None)
        _BJN_HIT_CACHE[hit_id] = (now, hit)
        while len(_BJN_HIT_CACHE) > _BJN_HIT_CACHE_MAX:
            oldest = min(_BJN_HIT_CACHE, key=lambda key: _BJN_HIT_CACHE[key][0])
            _BJN_HIT_CACHE.pop(oldest, None)


def _bjn_get_cached_hit(hit_id: str | None) -> dict | None:
    key = str(hit_id or '').strip()
    if not key:
        return None
    now = time.monotonic()
    with _jobs_lock:
        entry = _BJN_HIT_CACHE.get(key)
        if not entry:
            return None
        created, hit = entry
        if now - created > _BJN_HIT_CACHE_TTL:
            _BJN_HIT_CACHE.pop(key, None)
            return None
        _BJN_HIT_CACHE[key] = (now, hit)
        return hit

# ─── Worker thread dedicado para Playwright ───────────────────────────────────
_task_queue = queue.Queue()

_state = {
    'page': None,
    'ctx':  None,
    'ready': False,
    'error': None,
}
_state_lock = threading.Lock()

def _bjn_job_worker():
    """Process searches directly against the current public BJN JSON API."""
    current_bjn_page = 0
    current_bjn_hits = []
    current_bjn_pagination = {'hasNext': False, 'hasPrev': False, 'pageText': ''}
    last_search_data = {}

    with _state_lock:
        _state['ready'] = True
        _state['error'] = None

    def normalize_bjn_query(value):
        text = unicodedata.normalize('NFKC', str(value or '')).replace('\u00a0', ' ')
        return re.sub(r'\s+', ' ', text).strip()

    def result_identity(result):
        number = normalize_bjn_query(result.get('numero', '')).casefold()
        title = normalize_bjn_query(result.get('titulo', '')).casefold()
        return number or title

    def tag_page_results(results, page_number):
        return [
            {**result, 'index': index, '_bjn_page': page_number, '_bjn_index': index}
            for index, result in enumerate(results)
        ]

    def do_search(data):
        nonlocal current_bjn_page, current_bjn_hits, current_bjn_pagination, last_search_data
        query = normalize_bjn_query(data.get('texto', ''))
        request_data = {**data, 'texto': query}
        hits, pagination = _bjn_fetch_search_page(request_data, page=1)
        current_bjn_hits = hits
        current_bjn_page = 1
        current_bjn_pagination = pagination
        last_search_data = dict(request_data)
        for hit in hits:
            _bjn_cache_hit(hit)
        results = [_bjn_map_hit_to_result(hit, query) for hit in hits]
        return results, pagination

    def do_pagina(direction):
        nonlocal current_bjn_page, current_bjn_hits, current_bjn_pagination
        if not last_search_data or current_bjn_page < 1:
            raise ValueError('Primero realizá una búsqueda en el BJN.')
        if direction not in ('next', 'prev'):
            raise ValueError("La dirección debe ser 'next' o 'prev'.")
        target_page = current_bjn_page + (1 if direction == 'next' else -1)
        if target_page < 1:
            raise ValueError('Ya estás en la primera página de resultados.')
        if direction == 'next' and not current_bjn_pagination.get('hasNext'):
            raise ValueError('No hay más páginas.')
        if direction == 'prev' and not current_bjn_pagination.get('hasPrev'):
            raise ValueError('Ya estás en la primera página de resultados.')
        hits, pagination = _bjn_fetch_search_page(last_search_data, page=target_page)
        if not hits:
            raise ValueError('El BJN no devolvió resultados para esa página.')
        current_bjn_hits = hits
        current_bjn_page = target_page
        current_bjn_pagination = pagination
        for hit in hits:
            _bjn_cache_hit(hit)
        results = [_bjn_map_hit_to_result(hit, last_search_data.get('texto', '')) for hit in hits]
        return tag_page_results(results, target_page), pagination

    def do_search_pages(data):
        try:
            requested = int(data.get('paginas', 1))
        except (TypeError, ValueError):
            requested = 1
        requested = max(1, min(5, requested))
        results, pagination = do_search(data)
        combined = tag_page_results(results, 1)
        seen = {result_identity(result) for result in combined}
        loaded = 1
        pagination_warning = None
        while loaded < requested and pagination.get('hasNext'):
            try:
                next_results, pagination = do_pagina('next')
            except Exception as exc:
                pagination_warning = (
                    f'Se entregó el primer lote ({len(combined)} resultado(s)); '
                    f'la carga de páginas adicionales falló: {exc}'
                )
                break
            loaded += 1
            for result in next_results:
                identity = result_identity(result)
                if identity not in seen:
                    seen.add(identity)
                    combined.append(result)
        return combined, pagination, loaded, pagination_warning

    def do_detalle(index, page_number=None, bjn_id=None):
        nonlocal current_bjn_page, current_bjn_hits, current_bjn_pagination
        try:
            target_page = max(1, int(page_number or current_bjn_page or 1))
        except (TypeError, ValueError):
            target_page = max(1, current_bjn_page or 1)
        hit = _bjn_get_cached_hit(bjn_id) if bjn_id else None
        if hit is None:
            if not last_search_data:
                raise ValueError('No hay una búsqueda activa para recuperar esta sentencia.')
            if target_page != current_bjn_page or not current_bjn_hits:
                current_bjn_hits, current_bjn_pagination = _bjn_fetch_search_page(
                    last_search_data, page=target_page
                )
                current_bjn_page = target_page
                for cached_hit in current_bjn_hits:
                    _bjn_cache_hit(cached_hit)
            try:
                hit = current_bjn_hits[int(index)]
            except (IndexError, TypeError, ValueError):
                raise ValueError('Resultado no encontrado en la página seleccionada.')
            if bjn_id and str(hit.get('_id') or '') != str(bjn_id):
                raise ValueError(
                    'La sentencia seleccionada ya no coincide con los resultados actuales. '
                    'Volvé a realizar la búsqueda y elegí nuevamente el resultado.'
                )
        return _bjn_detail_from_hit(hit)


    def _bjn_query_variants(cita):
        """Construye consultas canónicas sin perder el identificador original."""
        numero = str(cita.get('numero') or '').strip()
        anio = str(cita.get('anio') or '').strip()
        base = f'{numero}/{anio}'
        variantes = [base]
        if '-' in numero:
            partes = numero.split('-')
            padded = '-'.join(
                parte.zfill(4 if indice == 0 else 6)
                for indice, parte in enumerate(partes)
            )
            variantes.append(f'{padded}/{anio}')
        prefijo = str(cita.get('prefijo') or '').strip()
        if prefijo and prefijo not in {'SENTENCIA', 'FALLO'}:
            variantes.append(f'{prefijo} {base}')
        return list(dict.fromkeys(variantes))

    _BJN_TRIBUNAL_ALIASES = {
        'SCJ': ('suprema corte de justicia', 'suprema corte'),
        'TCA': ('tribunal de lo contencioso administrativo', 'contencioso administrativo'),
        'TAT': ('tribunal de apelaciones de trabajo', 'tribunal apelaciones trabajo', 'tribunal de apelaciones del trabajo'),
        'TAC': ('tribunal de apelaciones civil', 'tribunal apelaciones civil'),
        'TAP': ('tribunal de apelaciones penal', 'tribunal apelaciones penal'),
    }

    def _bjn_tribunal_matches(cita, resultado):
        """Evita verificar una cita con otro tribunal cuando el prefijo es explícito."""
        prefijo = str(cita.get('prefijo') or '').upper().strip()
        if not prefijo or prefijo in {'SENTENCIA', 'FALLO'}:
            return True
        aliases = _BJN_TRIBUNAL_ALIASES.get(prefijo)
        if not aliases:
            # Para SEF, DFA y otros identificadores, el propio título suele incluir
            # el prefijo; el identificador normalizado sigue siendo el criterio disponible.
            return True
        tribunal = _normalizar_texto(resultado.get('tribunal', ''))
        return any(_normalizar_texto(alias) in tribunal for alias in aliases)

    def _normalizar_texto(value: str) -> str:
        normalized = unicodedata.normalize('NFKD', value or '')
        normalized = ''.join(ch for ch in normalized if not unicodedata.combining(ch))
        return re.sub(r'[^a-z0-9]', '', normalized.lower())

    def _bjn_result_matches(cita, resultado):
        objetivo = _normalizar_identificador(f"{cita['numero']}/{cita['anio']}")
        titulo = resultado.get('titulo', '')
        if not (objetivo in _normalizar_identificador(titulo)
                or _normalizar_identificador(resultado.get('numero', '')) == objetivo):
            return False
        return _bjn_tribunal_matches(cita, resultado)

    _BJN_VERIFY_MAX_SECONDS = int(os.environ.get('BJN_VERIFY_MAX_SECONDS', '150'))

    def _buscar_bjn_identificador(cita, deadline=None):
        """Busca en las primeras páginas con un límite global por verificación."""
        for query in _bjn_query_variants(cita):
            if deadline is not None and time.monotonic() >= deadline:
                return None, None
            raw, pagination = do_search({
                'texto': query,
                'tipoBusqueda': 'FRASE_EXACTA',
                'ordenar': 'RELEVANCIA',
                '_verificacion_bjn': True,
            })
            for page_number in range(BJN_VERIFY_MAX_PAGES + 1):
                if deadline is not None and time.monotonic() >= deadline:
                    return None, None
                coincidencia = next(
                    (
                        resultado for resultado in process_raw_results(raw)
                        if _bjn_result_matches(cita, resultado)
                    ),
                    None,
                )
                if coincidencia:
                    return coincidencia, query
                if not pagination.get('hasNext') or page_number >= BJN_VERIFY_MAX_PAGES:
                    break
                raw, pagination = do_pagina('next')
        return None, None

    def verificar_jurisprudencia(cita, deadline=None):
        """Busca la sentencia por identificador canónico con un límite de tiempo."""
        if cita.get('jurisprudencia_extranjera'):
            jurisdiccion = cita.get('jurisdiccion') or 'extranjera'
            return {**cita, 'fuente': 'Fuente jurisprudencial ' + str(jurisdiccion),
                    'estado': 'no_verificable',
                    'detalle': 'La referencia fue detectada, pero no corresponde al BJN uruguayo. Debe cotejarse en la fuente judicial de su jurisdicción.',
                    'url': 'https://www.poderjudicial.es/'}
        if not cita.get('anio') or not cita.get('numero'):
            return {**cita, 'fuente': 'BJN', 'estado': 'no_verificable',
                    'detalle': 'La referencia no contiene número y año suficientes para consultar el BJN.',
                    'url': BJN_SIMPLE}
        try:
            coincidencia, query = _buscar_bjn_identificador(cita, deadline=deadline)
        except Exception as exc:
            return {**cita, 'fuente': 'BJN', 'estado': 'no_verificable',
                    'detalle': f'No se pudo consultar el BJN: {exc}', 'url': BJN_SIMPLE}
        if coincidencia:
            return {**cita, 'fuente': 'BJN', 'estado': 'verificada',
                    'detalle': coincidencia.get('titulo', ''), 'url': BJN_SIMPLE,
                    'consulta_bjn': query}
        if deadline is not None and time.monotonic() >= deadline:
            return {**cita, 'fuente': 'BJN', 'estado': 'no_verificable',
                    'detalle': 'El BJN no respondió dentro del tiempo disponible; no se afirma que la sentencia no exista.',
                    'url': BJN_SIMPLE}
        return {**cita, 'fuente': 'BJN', 'estado': 'no_encontrada',
                'detalle': 'No se encontró una sentencia con ese identificador en las páginas consultadas del BJN.',
                'url': BJN_SIMPLE}

    def do_verificar(texto):
        citas = extraer_citas(texto)
        resultados = []
        verify_deadline = time.monotonic() + _VERIFY_MAX_SECONDS
        for cita in citas:
            if time.monotonic() >= verify_deadline:
                if cita.get('jurisprudencia_extranjera'):
                    fuente = 'Fuente jurisprudencial ' + str(cita.get('jurisdiccion') or 'extranjera')
                    url = 'https://www.poderjudicial.es/'
                else:
                    fuente = 'BJN' if cita['tipo'] == 'jurisprudencia' else 'IMPO'
                    url = BJN_SIMPLE if fuente == 'BJN' else None
                resultados.append({**cita, 'fuente': fuente, 'estado': 'no_verificable',
                                   'detalle': 'Se alcanzó el tiempo máximo de verificación; no se afirma que la referencia no exista.',
                                   'url': url})
            elif cita['tipo'] == 'jurisprudencia':
                resultados.append(verificar_jurisprudencia(cita, deadline=verify_deadline))
            else:
                resultados.append(verificar_impo(cita, deadline=verify_deadline))
        return resultados

    # ── Loop principal del worker ─────────────────────────────────────────────

    while True:
        task = _task_queue.get()
        if task is None:
            break
        jid = task.get('jid')
        try:
            t = task['type']
            if t == 'status':
                _finish_job(jid, result={'ok': True})
            elif t == 'search':
                raw, pagination, pages_loaded, pagination_warning = do_search_pages(task['data'])
                results = process_raw_results(raw)
                result = {
                    'results': results, 'total': len(results),
                    'query': task['data'].get('texto', ''),
                    'pagination': pagination,
                    'pages_loaded': pages_loaded,
                }
                if pagination_warning:
                    result['pagination_warning'] = pagination_warning
                _finish_job(jid, result=result)
            elif t == 'pagina':
                raw, pagination = do_pagina(task['direction'])
                results = process_raw_results(raw)
                _finish_job(jid, result={
                    'results': results, 'total': len(results),
                    'pagination': pagination,
                    'pages_loaded': current_bjn_page,
                })
            elif t == 'detalle':
                res = do_detalle(task['index'], task.get('page'), task.get('bjn_id'))
                _finish_job(jid, result=res)
            elif t == 'verificar':
                citas = do_verificar(task['texto'])
                _finish_job(jid, result={'citas': citas, 'total': len(citas)})
        except Exception as e:
            _finish_job(jid, error=str(e))


# ─── Helpers de resultados ────────────────────────────────────────────────────

def parse_title(titulo: str) -> dict:
    """Descompone títulos numéricos y títulos SEF conservando el identificador completo."""
    m = re.match(
        r'^(?P<numero>(?:(?:SEF|DFA|IUE)\s+)?'
        r'(?:\d[\d.-]*|[A-Z][A-Z0-9-]*)/\d{4})\s+'
        r'(?P<tipo>DEFINITIVA|INTERLOCUTORIA)\s+-\s+(?P<resto>.+)$',
        titulo or '', re.IGNORECASE,
    )
    if m:
        tribunal, sep, proceso = m.group('resto').partition(' - ')
        return {
            'numero': m.group('numero').strip(),
            'tipo': m.group('tipo').strip(),
            'tribunal': tribunal.strip(),
            'proceso': proceso.strip() if sep else '',
        }
    return {'numero': '', 'tipo': '', 'tribunal': '', 'proceso': titulo}

def process_raw_results(raw: list) -> list:
    processed = []
    for result in raw:
        item = {**parse_title(result.get('titulo', '')), **result}
        for field in ('numero', 'tipo', 'tribunal', 'proceso'):
            if result.get(field):
                item[field] = result[field]
        processed.append(item)
    return processed


def _normalizar_identificador(value: str) -> str:
    """Normaliza identificadores para comparar citas sin depender de puntos o guiones."""
    normalized = unicodedata.normalize('NFKD', value or '')
    normalized = ''.join(ch for ch in normalized if not unicodedata.combining(ch))
    return re.sub(r'[^a-z0-9]', '', normalized.lower())


_IMPO_RESOLVE_CACHE = {}
_IMPO_RESOLVE_CACHE_TTL = int(os.environ.get('IMPO_RESOLVE_CACHE_TTL', '21600'))
_IMPO_RESOLVE_LOCK = threading.Lock()
_IMPO_RESOLVE_CHUNK = 18
_IMPO_MIN_YEAR = 1830
_IMPO_MAX_YEAR = time.gmtime().tm_year


def _impo_years_to_try(numero: str) -> list[int]:
    """Ordena los años probables por la numeración histórica de las leyes uruguayas."""
    digits = re.sub(r'\D', '', str(numero or ''))
    try:
        value = int(digits)
    except ValueError:
        value = 0
    if value >= 18000:
        inicio = 1995
    elif value >= 16000:
        inicio = 1980
    elif value >= 14000:
        inicio = 1965
    elif value >= 12000:
        inicio = 1945
    elif value >= 10000:
        inicio = 1925
    elif value >= 8000:
        inicio = 1905
    else:
        inicio = _IMPO_MIN_YEAR
    primarios = list(range(_IMPO_MAX_YEAR, max(_IMPO_MIN_YEAR, inicio) - 1, -1))
    secundarios = list(range(min(_IMPO_MAX_YEAR, inicio - 1), _IMPO_MIN_YEAR - 1, -1))
    return primarios + secundarios


def _impo_path(cita: dict, anio: str) -> str:
    tipo_path = IMPO_TIPO_PATH.get(cita['tipo'])
    return f"{IMPO_BASE}/{tipo_path}/{cita['numero']}-{anio}"


def _impo_content_matches(content: str, cita: dict) -> bool:
    """Comprueba el título y el número para no confundir la pantalla de ingreso con una norma."""
    content = content[:12000]
    if re.search(r'<title[^>]*>\s*(?:Ingreso|Página no encontrada)', content, re.IGNORECASE):
        return False
    number = re.sub(r'[^0-9]', '', str(cita.get('numero') or ''))
    compact = re.sub(r'[^a-z0-9]', '', content.lower())
    if not number or number not in compact:
        return False
    if cita.get('tipo') == 'ley':
        return bool(re.search(r'\bley\b', content, re.IGNORECASE))
    if cita.get('tipo') == 'decreto_ley':
        return bool(re.search(r'decreto[\s-]*ley', content, re.IGNORECASE))
    return bool(re.search(r'\bdecreto\b', content, re.IGNORECASE))


def _impo_page_matches(response: httpx.Response, cita: dict) -> bool:
    return response.status_code == 200 and _impo_content_matches(response.text, cita)


def _impo_search_queries(cita: dict) -> list[str]:
    tipo = cita.get('tipo')
    numero = cita.get('numero', '')
    if tipo == 'ley':
        return [
            f'site:impo.com.uy/bases/leyes {numero}',
            f'site:impo.com.uy/bases/leyes "Ley N° {numero}"',
        ]
    if tipo == 'decreto_ley':
        return [
            f'site:impo.com.uy/bases/decretos-ley {numero}',
            f'site:impo.com.uy/bases/decretos-ley "Decreto-Ley N° {numero}"',
        ]
    return [
        f'site:impo.com.uy/bases/decretos {numero}',
        f'site:impo.com.uy/bases/decretos "Decreto N° {numero}"',
        f'site:impo.com.uy/bases/decretos {numero}/',
        f'site:impo.com.uy/bases/decretos "Decreto N° {numero}/"',
        f'site:impo.com.uy/bases/decretos "Decreto {numero}/"',
    ]


def _curl_get(url: str, timeout: int = 20):
    """Obtiene una URL con curl y devuelve un Response compatible con httpx."""
    marker = b'\n__BJN_STATUS__'
    try:
        completed = subprocess.run(
            [
                'curl', '-4', '-LsS', '--retry', '2', '--retry-all-errors', '--retry-delay', '1',
                '--max-time', str(timeout), '--connect-timeout', '8',
                '-A', 'BJN-Buscador/1.0', '-w', '\n__BJN_STATUS__%{http_code}', url,
            ],
            capture_output=True,
            timeout=timeout + 3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    body, separator, status_text = completed.stdout.rpartition(marker)
    if not separator:
        return None
    try:
        status = int(status_text.decode('ascii', errors='ignore').strip())
    except ValueError:
        return None
    return httpx.Response(status, content=body, request=httpx.Request('GET', url))


def _impo_search_links(cita: dict, time_budget: int = 10) -> list[dict]:
    """Lee resultados públicos de Bing con un presupuesto corto y devuelve URLs canónicas."""
    path_prefix = {
        'ley': '/bases/leyes/',
        'decreto': '/bases/decretos/',
        'decreto_ley': '/bases/decretos-ley/',
    }.get(cita.get('tipo'), '')
    number = re.sub(r'\D', '', str(cita.get('numero') or ''))
    links = []
    deadline = time.monotonic() + max(1, time_budget)
    for search_query in _impo_search_queries(cita):
        query = quote_plus(search_query)
        endpoints = [
            f'https://www.bing.com/search?format=rss&q={query}',
            f'https://www.bing.com/search?q={query}',
        ]
        for endpoint in endpoints:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return links
            response = _curl_get(endpoint, timeout=max(1, min(8, int(remaining))))
            if response is None or response.status_code != 200:
                continue
            raw_links = re.findall(r'<link>(https?://[^<]+)</link>', response.text, re.IGNORECASE)
            raw_links.extend(re.findall(r'href=["\'](https?://[^"\']+)["\']', response.text, re.IGNORECASE))
            for raw_link in raw_links:
                candidate = html.unescape(raw_link)
                parsed = urlparse(candidate)
                if parsed.netloc.lower() not in {'www.impo.com.uy', 'impo.com.uy'}:
                    continue
                match = re.match(re.escape(path_prefix) + r'(\d+)-(\d{4})$', parsed.path)
                if not match or match.group(1) != number:
                    continue
                item = {'anio': match.group(2), 'url': f'https://www.impo.com.uy{parsed.path}'}
                if item not in links:
                    links.append(item)
            if links:
                break
        if links:
            break
    return links


def _impo_request(url: str, params: dict, timeout: httpx.Timeout):
    """Consulta IMPO con curl y prueba HTTPX como respaldo."""
    query = urlencode(params or {})
    candidatos = [url, url.replace('https://www.impo.com.uy', 'https://impo.com.uy')]
    for candidato in dict.fromkeys(candidatos):
        target = f'{candidato}?{query}' if query else candidato
        response = _curl_get(target, timeout=20)
        if response is not None and response.status_code == 200:
            return response
    for candidato in dict.fromkeys(candidatos):
        try:
            return httpx.get(
                candidato,
                params=params,
                timeout=timeout,
                follow_redirects=True,
                headers={'User-Agent': 'BJN-Buscador/1.0'},
            )
        except httpx.HTTPError:
            continue
    return None


def _impo_get_candidate(cita: dict, anio: int):
    url = _impo_path(cita, str(anio))
    response = _impo_request(
        url,
        params={'json': 'true'},
        timeout=httpx.Timeout(8.0, connect=4.0),
    )
    if response is not None and _impo_page_matches(response, cita):
        return {'anio': str(anio), 'url': url}
    return None


_IMPO_RESOLVE_MAX_SECONDS = int(os.environ.get('IMPO_RESOLVE_MAX_SECONDS', '30'))
_VERIFY_MAX_SECONDS = int(os.environ.get('VERIFY_MAX_SECONDS', '150'))


def _resolver_impo_por_numero(cita: dict, deadline: float | None = None) -> dict:
    """Resuelve el año de una norma sin bloquear el worker por un sondeo histórico."""
    cache_key = (cita.get('tipo'), cita.get('numero'))
    now = time.monotonic()
    with _IMPO_RESOLVE_LOCK:
        cached = _IMPO_RESOLVE_CACHE.get(cache_key)
        if cached and now - cached['at'] < _IMPO_RESOLVE_CACHE_TTL:
            return {'matches': list(cached['matches']), 'complete': True}

    local_deadline = time.monotonic() + _IMPO_RESOLVE_MAX_SECONDS
    if deadline is not None:
        local_deadline = min(local_deadline, deadline)
    links_budget = max(1, min(10, int(local_deadline - time.monotonic())))
    matches = _impo_search_links(cita, time_budget=links_budget)
    if matches:
        with _IMPO_RESOLVE_LOCK:
            _IMPO_RESOLVE_CACHE[cache_key] = {'at': time.monotonic(), 'matches': list(matches)}
        return {'matches': matches, 'complete': True}

    years = _impo_years_to_try(cita.get('numero'))
    matches = []
    complete = True
    for start in range(0, len(years), _IMPO_RESOLVE_CHUNK):
        remaining = local_deadline - time.monotonic()
        if remaining <= 0:
            complete = False
            break
        chunk = years[start:start + _IMPO_RESOLVE_CHUNK]
        executor = ThreadPoolExecutor(max_workers=9)
        futures = [executor.submit(_impo_get_candidate, cita, anio) for anio in chunk]
        try:
            for future in futures:
                remaining = local_deadline - time.monotonic()
                if remaining <= 0:
                    complete = False
                    break
                try:
                    match = future.result(timeout=remaining)
                except FuturesTimeoutError:
                    complete = False
                    break
                except Exception:
                    continue
                if match:
                    matches.append(match)
        finally:
            for future in futures:
                future.cancel()
            executor.shutdown(wait=False, cancel_futures=True)
        if matches or not complete:
            break

    if complete:
        with _IMPO_RESOLVE_LOCK:
            _IMPO_RESOLVE_CACHE[cache_key] = {'at': time.monotonic(), 'matches': list(matches)}
    return {'matches': matches, 'complete': complete}


def verificar_impo(cita: dict, deadline: float | None = None) -> dict:
    """Consulta IMPO y resuelve el año cuando la cita no lo trae."""
    if cita.get('anio'):
        url = _impo_path(cita, cita['anio'])
        try:
            response = _impo_request(
                url,
                params={'json': 'true'},
                timeout=httpx.Timeout(10.0, connect=5.0),
            )
            if response is None:
                raise httpx.ConnectError('No se pudo establecer conexión con IMPO')
        except httpx.HTTPError as exc:
            return {**cita, 'fuente': 'IMPO', 'estado': 'no_verificable',
                    'detalle': f'No se pudo consultar IMPO: {exc}', 'url': url}
        if _impo_page_matches(response, cita):
            return {**cita, 'fuente': 'IMPO', 'estado': 'verificada',
                    'detalle': 'Norma encontrada en IMPO.', 'url': url}
        return {**cita, 'fuente': 'IMPO', 'estado': 'no_encontrada',
                'detalle': 'IMPO no tiene registrada una norma con ese número y año.', 'url': url}

    resolution = _resolver_impo_por_numero(cita, deadline=deadline)
    matches = resolution['matches']
    if not resolution['complete']:
        return {**cita, 'fuente': 'IMPO', 'estado': 'no_verificable',
                'detalle': 'IMPO no respondió dentro del tiempo disponible para resolver el año; no se afirma que la norma no exista.',
                'url': matches[0]['url'] if matches else None}
    if len(matches) == 1 and cita.get('tipo') == 'decreto':
        resolved = matches[0]
        return {**cita, 'anio': resolved['anio'], 'fuente': 'IMPO',
                'estado': 'no_verificable',
                'detalle': f"Se localizó el Decreto {cita.get('numero')} en IMPO para {resolved['anio']}, pero falta el año en la cita y el número puede repetirse.",
                'url': resolved['url']}
    if len(matches) == 1:
        resolved = matches[0]
        return {**cita, 'anio': resolved['anio'], 'fuente': 'IMPO',
                'estado': 'verificada',
                'detalle': f"Norma encontrada en IMPO. Año resuelto por número: {resolved['anio']}.",
                'url': resolved['url']}
    if len(matches) > 1:
        years = ', '.join(match['anio'] for match in matches)
        return {**cita, 'fuente': 'IMPO', 'estado': 'no_verificable',
                'detalle': f'El número aparece en más de una norma de IMPO ({years}); falta el año en la cita.',
                'url': matches[0]['url']}
    return {**cita, 'fuente': 'IMPO', 'estado': 'no_encontrada',
            'detalle': 'No se localizó una norma pública de IMPO con ese tipo y número.',
            'url': None}


# ─── Rutas ────────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return send_from_directory('public', 'index.html')

@app.route('/verificador')
def verificador_page():
    return send_from_directory('public', 'verificador.html')

@app.route('/api/job/<jid>', methods=['GET'])
def get_job(jid):
    _purge_jobs()
    with _jobs_lock:
        job = _jobs.get(jid)
    if not job:
        return jsonify({'status': 'not_found'}), 404
    if job['status'] == 'pending':
        return jsonify({'status': 'pending'})
    if job['status'] == 'error':
        with _jobs_lock:
            _jobs.pop(jid, None)
        return jsonify({'status': 'error', 'error': job['error']}), 500
    result = job['result']
    with _jobs_lock:
        _jobs.pop(jid, None)
    return jsonify({'status': 'done', **result})

def _submit_job(task_dict):
    jid = _new_job()
    task_dict['jid'] = jid
    _task_queue.put(task_dict)
    return jid

@app.route('/api/buscar', methods=['POST'])
def buscar():
    data = request.get_json() or {}
    if not data.get('texto', '').strip():
        return jsonify({'error': 'Ingrese un texto para buscar.'}), 400
    jid = _submit_job({'type': 'search', 'data': data})
    return jsonify({'job_id': jid})

@app.route('/api/pagina', methods=['POST'])
def pagina():
    data      = request.get_json() or {}
    direction = data.get('direction', 'next')
    if direction not in ('next', 'prev'):
        return jsonify({'error': "La dirección debe ser 'next' o 'prev'."}), 400
    jid = _submit_job({'type': 'pagina', 'direction': direction})
    return jsonify({'job_id': jid})

@app.route('/api/detalle', methods=['POST'])
def detalle():
    data = request.get_json() or {}
    try:
        index = int(data.get('index', 0))
    except (TypeError, ValueError):
        return jsonify({'error': 'El índice de la sentencia no es válido.'}), 400
    if index < 0:
        return jsonify({'error': 'El índice de la sentencia no es válido.'}), 400
    try:
        page = int(data.get('page', 1))
    except (TypeError, ValueError):
        return jsonify({'error': 'La página de la sentencia no es válida.'}), 400
    if page < 1:
        return jsonify({'error': 'La página de la sentencia no es válida.'}), 400
    task = {'type': 'detalle', 'index': index, 'page': page}
    bjn_id = str(data.get('bjn_id') or '').strip()
    if bjn_id:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', bjn_id):
            return jsonify({'error': 'El identificador de sentencia no es válido.'}), 400
        task['bjn_id'] = bjn_id
    jid = _submit_job(task)
    return jsonify({'job_id': jid})

@app.route('/api/verificar', methods=['POST'])
def verificar():
    data  = request.get_json() or {}
    texto = data.get('texto', '').strip()
    if not texto:
        return jsonify({'error': 'Ingrese un texto para verificar.'}), 400
    jid = _submit_job({'type': 'verificar', 'texto': texto})
    return jsonify({'job_id': jid})

@app.route('/api/ia/estado', methods=['GET'])
def ia_estado():
    """Indica si existe una configuración de IA generativa sin revelar secretos."""
    return jsonify({
        'configured': bool(AI_API_KEY),
        'mode': 'server' if AI_API_KEY else 'local',
        'provider_configured': bool(AI_API_KEY),
    })


def _ia_rate_allowed(client_id):
    now = time.monotonic()
    with _ai_requests_lock:
        recent = [stamp for stamp in _ai_requests.get(client_id, []) if now - stamp < AI_WINDOW_SECONDS]
        if len(recent) >= AI_MAX_REQUESTS_PER_WINDOW:
            _ai_requests[client_id] = recent
            return False
        recent.append(now)
        _ai_requests[client_id] = recent
        # Evita que una instancia pública acumule identificadores inactivos.
        if len(_ai_requests) > 500:
            for key, stamps in list(_ai_requests.items()):
                if not stamps or now - stamps[-1] >= AI_WINDOW_SECONDS:
                    _ai_requests.pop(key, None)
        return True


@app.route('/api/ia/consulta', methods=['POST'])
def ia_consulta():
    """Genera una sugerencia de búsqueda solo si el servicio fue configurado por su administrador."""
    if not AI_API_KEY:
        return jsonify({
            'error': 'La IA generativa no está configurada en este servicio. Podés usar el asistente local gratuito o tu cuenta externa.',
            'mode': 'local',
        }), 503

    data = request.get_json(silent=True) or {}
    intention = str(data.get('intention', '')).strip()
    if not intention:
        return jsonify({'error': 'Describí primero la búsqueda que querés formular.'}), 400
    if len(intention) > AI_MAX_INPUT_CHARS:
        return jsonify({'error': f'La descripción no puede superar {AI_MAX_INPUT_CHARS} caracteres.'}), 413

    client_id = request.headers.get('X-Forwarded-For', request.remote_addr or 'anonymous').split(',')[0].strip()
    if not _ia_rate_allowed(client_id):
        return jsonify({'error': 'Se alcanzó el límite temporal de consultas de IA. Esperá un momento y reintentá.'}), 429

    system_prompt = (
        'Sos un asistente de formulación de búsquedas para la Base de Jurisprudencia Nacional de Uruguay. '
        'No sos juez, no das asesoramiento jurídico, no predices resultados y no recomendás qué resolver. '
        'Convertí la intención en una propuesta revisable: términos principales, sinónimos, órganos o procesos solo si surgen, '
        'rango temporal solo si aparece y una advertencia sobre datos faltantes. No inventes normas, sentencias, hechos, órganos ni fechas. '
        'Respondé en español claro, con secciones breves y sin afirmar que una cita fue verificada.'
    )
    body = {
        'model': AI_MODEL,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': intention},
        ],
        'temperature': 0.2,
        'max_tokens': 700,
    }
    try:
        with httpx.Client(timeout=45.0) as client:
            response = client.post(
                f'{AI_API_BASE}/chat/completions',
                headers={'Authorization': f'Bearer {AI_API_KEY}', 'Content-Type': 'application/json'},
                json=body,
            )
        response.raise_for_status()
        payload = response.json()
        content = ((payload.get('choices') or [{}])[0].get('message') or {}).get('content', '')
        if isinstance(content, list):
            content = ''.join(part.get('text', '') for part in content if isinstance(part, dict))
        content = str(content).strip()
        if not content:
            return jsonify({'error': 'La IA no devolvió una propuesta legible.'}), 502
        return jsonify({'ok': True, 'mode': 'server', 'answer': content[:12000]})
    except httpx.HTTPStatusError:
        return jsonify({'error': 'El proveedor de IA rechazó la consulta. La búsqueda del BJN sigue disponible.'}), 502
    except Exception:
        return jsonify({'error': 'No fue posible consultar la IA generativa en este momento. La búsqueda del BJN sigue disponible.'}), 502


@app.route('/healthz', methods=['GET'])
def healthz():
    """Health check del proceso; incluye la disponibilidad del worker de Playwright."""
    with _state_lock:
        ready = _state['ready']
        error = _state['error']
    return jsonify({'ok': True, 'worker_ready': ready, 'worker_error': error})


@app.route('/api/status', methods=['GET'])
def status():
    with _state_lock:
        ready = _state['ready']
        error = _state['error']
    return jsonify({'ok': ready, 'worker_ready': ready, 'error': error})


# ─── MCP Server (Streamable HTTP) ─────────────────────────────────────────────
# Expone las herramientas de búsqueda en /mcp para usar desde Claude Code.
# Configuración en ~/.claude/settings.json:
#   { "mcpServers": { "bjn": { "type": "http", "url": "https://bjn-buscador.onrender.com/mcp" } } }

import httpx as _httpx
from mcp.server.fastmcp import FastMCP as _FastMCP

_mcp = _FastMCP(
    'BJN Jurisprudencia',
    instructions=(
        'Buscador de sentencias del Poder Judicial de Uruguay (BJN). '
        'Usa buscar_jurisprudencia para encontrar sentencias. '
        'Usa obtener_detalle con el index del resultado para leer el texto completo. '
        'Usa navegar_pagina con next o prev para paginar resultados. '
        'Usa verificar_texto para detectar citas legales (leyes, decretos, jurisprudencia) '
        'alucinadas por IA, verificándolas contra IMPO y el BJN.'
    ),
)

_LOCAL = f'http://127.0.0.1:{PORT}'

_TIPO_MAP = {
    'todas': 'TODAS_LAS_PALABRAS',
    'frase': 'FRASE_EXACTA',
    'alguna': 'ALGUNA_PALABRA',
    'maximizar': 'MAXIMIZAR_RESULTADOS',
}
_ORDEN_MAP = {
    'relevancia': 'RELEVANCIA',
    'fecha': 'FECHA_DESCENDENTE',
    'fecha_descendente': 'FECHA_DESCENDENTE',
    'fecha_ascendente': 'FECHA_ASCENDENTE',
}


def _poll_local(job_id: str, timeout: int = 90) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = _httpx.get(f'{_LOCAL}/api/job/{job_id}', timeout=30)
        r.raise_for_status()
        data = r.json()
        if data.get('status') in ('done', 'error'):
            return data
        time.sleep(3)
    raise TimeoutError(f'Job {job_id} no termino en {timeout}s')


def _fmt(results: list) -> str:
    lines = []
    for r in results:
        num = r.get('numero') or r.get('titulo', '?')
        lines.append(
            f"[index={r.get('index','?')}] **{num}** — {r.get('tipo','')} | {r.get('tribunal','')}\n"
            f"{r.get('proceso','')}\n{r.get('extracto','')[:400]}\n"
        )
    return '\n'.join(lines)


@_mcp.tool()
def buscar_jurisprudencia(texto: str, modo: str = 'todas', orden: str = 'relevancia', sinonimos: bool = False) -> str:
    """
    Busca sentencias en la Base de Jurisprudencia Nacional (BJN) de Uruguay.

    Args:
        texto: Palabras clave o frase a buscar.
        modo: 'todas' (todas las palabras), 'frase' (frase exacta) o 'alguna' (alguna palabra).
        orden: 'relevancia', 'fecha', 'fecha_descendente' o 'fecha_ascendente'.
        sinonimos: si es true, habilita los sinónimos del BJN.

    Returns:
        Lista de sentencias con su index, número, tribunal y extracto.
    """
    payload = {
        'texto': texto,
        'tipoBusqueda': _TIPO_MAP.get(modo, 'TODAS_LAS_PALABRAS'),
        'ordenar': _ORDEN_MAP.get(orden, 'RELEVANCIA'),
        'sinonimos': bool(sinonimos),
    }
    r = _httpx.post(f'{_LOCAL}/api/buscar', json=payload, timeout=30)
    r.raise_for_status()
    data = _poll_local(r.json()['job_id'])
    if data.get('status') == 'error':
        return f"Error: {data.get('error', 'desconocido')}"
    results = data.get('results', [])
    if not results:
        return f"No se encontraron sentencias para: {texto!r}"
    extra = '\n(Hay más resultados — usa navegar_pagina("next"))' if data.get('pagination', {}).get('hasNext') else ''
    return f"Se encontraron {data.get('total', len(results))} sentencias para '{texto}':\n\n" + _fmt(results) + extra


@_mcp.tool()
def obtener_detalle(index: int) -> str:
    """
    Obtiene el texto completo de una sentencia. Usar después de buscar_jurisprudencia.

    Args:
        index: El número de index devuelto por buscar_jurisprudencia.

    Returns:
        Texto completo de la sentencia.
    """
    r = _httpx.post(f'{_LOCAL}/api/detalle', json={'index': index}, timeout=30)
    r.raise_for_status()
    data = _poll_local(r.json()['job_id'], timeout=120)
    if data.get('status') == 'error':
        return f"Error: {data.get('error', 'desconocido')}"
    detalle = data.get('detalle', '')
    if not detalle:
        return f'No hay texto publicado para la sentencia con index={index}.'
    return f"**{data.get('titulo', '')}**\n\n{detalle}"


@_mcp.tool()
def navegar_pagina(direccion: str = 'next') -> str:
    """
    Navega entre páginas de resultados. Usar después de buscar_jurisprudencia.

    Args:
        direccion: 'next' para la página siguiente, 'prev' para la anterior.

    Returns:
        Lista de sentencias de la nueva página.
    """
    if direccion not in ('next', 'prev'):
        return "La dirección debe ser 'next' o 'prev'."
    r = _httpx.post(f'{_LOCAL}/api/pagina', json={'direction': direccion}, timeout=30)
    r.raise_for_status()
    data = _poll_local(r.json()['job_id'])
    if data.get('status') == 'error':
        return f"Error: {data.get('error', 'desconocido')}"
    results = data.get('results', [])
    if not results:
        return 'No hay más resultados en esa dirección.'
    return _fmt(results)


_ESTADO_ICONO = {'verificada': '✅', 'no_encontrada': '❌', 'no_verificable': '⚠️'}


def _fmt_citas(citas: list) -> str:
    lines = []
    for c in citas:
        icono = _ESTADO_ICONO.get(c['estado'], '?')
        lines.append(
            f"{icono} **{c['cita']}** ({c['fuente']}) — {c['estado']}\n{c.get('detalle', '')}"
            + (f"\n{c['url']}" if c.get('url') else '')
        )
    return '\n\n'.join(lines)


@_mcp.tool()
def verificar_texto(texto: str) -> str:
    """
    Extrae citas legales uruguayas (leyes, decretos, jurisprudencia) de un texto y
    verifica contra fuentes oficiales (IMPO, BJN) si existen realmente. Sirve para
    detectar citas alucinadas por IA en escritos, dictámenes o resoluciones.

    Args:
        texto: Texto a analizar en busca de citas legales.

    Returns:
        Por cada cita: si fue verificada, no encontrada, o no se pudo verificar, con enlace.
    """
    r = _httpx.post(f'{_LOCAL}/api/verificar', json={'texto': texto}, timeout=30)
    r.raise_for_status()
    data = _poll_local(r.json()['job_id'], timeout=90)
    if data.get('status') == 'error':
        return f"Error: {data.get('error', 'desconocido')}"
    citas = data.get('citas', [])
    if not citas:
        return 'No se encontraron citas legales reconocibles en el texto.'
    return f"Se encontraron {len(citas)} cita(s):\n\n" + _fmt_citas(citas)


# App ASGI combinada: /mcp → MCP, todo lo demás → Flask
from a2wsgi import WSGIMiddleware as _WSGIMiddleware

_flask_asgi = _WSGIMiddleware(app)
_mcp_asgi   = _mcp.streamable_http_app()


async def combined_app(scope, receive, send):
    path = scope.get('path', '')
    if scope.get('type') in ('http', 'websocket') and path.startswith('/mcp'):
        await _mcp_asgi(scope, receive, send)
    else:
        await _flask_asgi(scope, receive, send)


# ─── Arranque ─────────────────────────────────────────────────────────────────

_worker_thread = threading.Thread(
    target=_bjn_job_worker, daemon=True, name='bjn-job-worker')
_worker_thread.start()

if __name__ == '__main__':
    import uvicorn
    print(f'\nBJN Buscador + MCP en http://localhost:{PORT}\n')
    uvicorn.run(combined_app, host='0.0.0.0', port=PORT)
