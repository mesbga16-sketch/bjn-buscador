import sys
import threading
import types
import unittest
from unittest.mock import patch


class _FakeFastMCP:
    def __init__(self, *args, **kwargs):
        pass

    def tool(self):
        return lambda function: function

    def streamable_http_app(self):
        async def app(scope, receive, send):
            return None
        return app


def _load_server_without_background_integrations():
    original_start = threading.Thread.start

    def start_unless_playwright_worker(thread, *args, **kwargs):
        if thread.name in {'playwright-worker', 'bjn-job-worker'}:
            return None
        return original_start(thread, *args, **kwargs)

    fake_mcp = types.ModuleType('mcp')
    fake_mcp.__path__ = []
    fake_mcp_server = types.ModuleType('mcp.server')
    fake_mcp_server.__path__ = []
    fake_fastmcp_module = types.ModuleType('mcp.server.fastmcp')
    fake_fastmcp_module.FastMCP = _FakeFastMCP
    stubs = {
        'mcp': fake_mcp,
        'mcp.server': fake_mcp_server,
        'mcp.server.fastmcp': fake_fastmcp_module,
    }

    with patch.dict(sys.modules, stubs), patch.object(
        threading.Thread, 'start', new=start_unless_playwright_worker
    ):
        import server

    return server


server = _load_server_without_background_integrations()


class BJNApiAdapterTests(unittest.TestCase):
    def test_extract_snippet_prioritizes_the_exact_contiguous_phrase(self):
        text = (
            'La discusión refiere a un accidente anterior y a la relación laboral. '
            + ('Antecedentes procesales extensos. ' * 30)
            + 'En el capítulo final se analiza el accidente laboral reclamado.'
        )

        snippet = server._bjn_extract_snippet(text, 'accidente laboral', limit=240)

        self.assertIn('accidente laboral', snippet.lower())

    def test_maps_legacy_search_modes_and_sort_orders(self):
        cases = [
            ('TODAS_LAS_PALABRAS', 'todos'),
            ('FRASE_EXACTA', 'frase'),
            ('ALGUNA_PALABRA', 'alguna'),
            ('MAXIMIZAR_RESULTADOS', 'maximizar'),
        ]
        for old_mode, new_mode in cases:
            with self.subTest(old_mode=old_mode):
                payload = server._bjn_build_search_payload(
                    {
                        'texto': 'despido abusivo',
                        'tipoBusqueda': old_mode,
                        'ordenar': 'FECHA_DESCENDENTE',
                    },
                    page=3,
                )
                self.assertEqual(payload['searchQuery'], 'despido abusivo')
                self.assertEqual(payload['tipoBusqueda'], new_mode)
                self.assertEqual(payload['ordenarPor'], 'Fecha descendente')
                self.assertEqual(payload['page'], 3)
                self.assertEqual(payload['size'], 10)

    def test_maps_official_hit_fields_and_extracts_query_context(self):
        hit = {
            '_id': '55762',
            '_source': {
                'numero': '458/2013',
                'textoSensible': '<p>VISTOS y RESULTANDO. Texto previo.</p>'
                '<p>La indemnización por despido abusivo se analiza en este caso.</p>'
                '<script>dato no visible</script>',
                'fecha': '1380164400000',
                'tipo': 'DEFINITIVA',
                'importancia': 'ALTA',
                'ficha': '2-12909/2007',
                'sede': 'Suprema Corte de Justicia',
                'procedimiento': 'RECURSO DE CASACIÓN',
                'materias': ['DERECHO LABORAL'],
            },
        }

        result = server._bjn_map_hit_to_result(hit, 'despido abusivo')

        self.assertEqual(result['numero'], '458/2013')
        self.assertEqual(result['tipo'], 'DEFINITIVA')
        self.assertEqual(result['tribunal'], 'Suprema Corte de Justicia')
        self.assertEqual(result['proceso'], 'RECURSO DE CASACIÓN')
        self.assertEqual(result['iue'], '2-12909/2007')
        self.assertIn('despido abusivo', result['extracto'].lower())
        self.assertNotIn('dato no visible', result['extracto'])
        self.assertEqual(result['_bjn_id'], '55762')

    def test_process_raw_results_preserves_official_api_metadata(self):
        result = server.process_raw_results([{
            'titulo': 'Sentencia N.º 458/2013',
            'numero': '458/2013',
            'tipo': 'DEFINITIVA',
            'tribunal': 'Suprema Corte de Justicia',
            'proceso': 'RECURSO DE CASACIÓN',
            'extracto': 'Texto del fallo',
        }])[0]

        self.assertEqual(result['numero'], '458/2013')
        self.assertEqual(result['tipo'], 'DEFINITIVA')
        self.assertEqual(result['tribunal'], 'Suprema Corte de Justicia')
        self.assertEqual(result['proceso'], 'RECURSO DE CASACIÓN')

    def test_worker_loads_the_exact_selected_hit_by_official_id(self):
        from queue import Queue

        hits = [
            {'_id': '100', '_source': {
                'numero': '100/2020',
                'textoSensible': '<p>Contenido de la primera sentencia.</p>',
            }},
            {'_id': '200', '_source': {
                'numero': '200/2020',
                'textoSensible': '<p>Contenido de la segunda sentencia.</p>',
            }},
        ]
        tasks = Queue()
        tasks.put({'type': 'search', 'jid': 'search-job', 'data': {
            'texto': 'despido abusivo', 'tipoBusqueda': 'TODAS_LAS_PALABRAS',
            'ordenar': 'RELEVANCIA', 'paginas': 1,
        }})
        tasks.put({'type': 'detalle', 'jid': 'detail-job', 'index': 1,
                   'page': 1, 'bjn_id': '200'})
        tasks.put(None)
        finished = {}

        def capture_job(jid, result=None, error=None):
            finished[jid] = {'result': result, 'error': error}

        server._BJN_HIT_CACHE.clear()
        try:
            with patch.object(server, '_task_queue', tasks), \
                 patch.object(server, '_finish_job', side_effect=capture_job), \
                 patch.object(server, '_bjn_fetch_search_page', return_value=(
                     hits, {'hasNext': False, 'hasPrev': False, 'pageText': 'Página 1'}
                 )):
                server._bjn_job_worker()
        finally:
            server._BJN_HIT_CACHE.clear()

        results = finished['search-job']['result']['results']
        detail = finished['detail-job']['result']
        self.assertEqual(results[1]['_bjn_id'], '200')
        self.assertEqual(results[1]['titulo'], detail['titulo'])
        self.assertIn('Contenido de la segunda sentencia.', detail['detalle'])
        self.assertNotIn('Contenido de la primera sentencia.', detail['detalle'])

    def test_strips_markup_from_full_text_for_detail(self):
        hit = {
            '_source': {
                'numero': '458/2013',
                'tipo': 'DEFINITIVA',
                'sede': 'Suprema Corte de Justicia',
                'textoSensible': '<p>VISTOS:</p><p>Texto <strong>completo</strong>.</p>'
                '<script>no mostrar</script><style>.x{}</style>',
            }
        }

        detail = server._bjn_detail_from_hit(hit)

        self.assertEqual(detail['titulo'], 'Sentencia N.º 458/2013')
        self.assertIn('VISTOS:', detail['detalle'])
        self.assertIn('Texto completo.', detail['detalle'])
        self.assertNotIn('no mostrar', detail['detalle'])
        self.assertNotIn('.x{}', detail['detalle'])
        self.assertTrue(detail['popup_url'].startswith('https://bjn.poderjudicial.gub.uy/'))

    def test_pagination_flags_and_page_label_follow_official_total(self):
        payload = {'hits': {'total': {'value': 31, 'relation': 'eq'}, 'hits': []}}

        self.assertEqual(
            server._bjn_page_info(payload, page=2),
            {'hasNext': True, 'hasPrev': True, 'pageText': 'Página 2 · 31 resultados'},
        )
        self.assertEqual(
            server._bjn_page_info(
                {'hits': {'total': {'value': 20, 'relation': 'eq'}, 'hits': []}},
                page=2,
            ),
            {'hasNext': False, 'hasPrev': True, 'pageText': 'Página 2 · 20 resultados'},
        )

    @patch.object(server.httpx, 'post')
    def test_fetch_posts_to_current_api_with_site_origin_and_parses_page(self, post):
        payload = {
            'hits': {
                'total': {'value': 21, 'relation': 'eq'},
                'hits': [{'_id': '55762', '_source': {'numero': '458/2013'}}],
            }
        }
        post.return_value = server.httpx.Response(
            200,
            json=payload,
            request=server.httpx.Request('POST', server.BJN_API_SEARCH),
        )

        hits, page_info = server._bjn_fetch_search_page(
            {'texto': 'despido abusivo', 'tipoBusqueda': 'FRASE_EXACTA'}, page=2
        )

        self.assertEqual(hits, payload['hits']['hits'])
        self.assertTrue(page_info['hasNext'])
        self.assertTrue(page_info['hasPrev'])
        args, kwargs = post.call_args
        self.assertEqual(args[0], server.BJN_API_SEARCH)
        self.assertEqual(kwargs['json']['searchQuery'], 'despido abusivo')
        self.assertEqual(kwargs['json']['tipoBusqueda'], 'frase')
        self.assertEqual(kwargs['json']['page'], 2)
        self.assertEqual(kwargs['headers']['Origin'], 'https://bjn.poderjudicial.gub.uy')

    @patch.object(server.httpx, 'post')
    def test_captcha_required_is_reported_as_a_clear_search_error(self, post):
        post.return_value = server.httpx.Response(
            429,
            json={'requiresCaptcha': True, 'message': 'captcha required'},
            request=server.httpx.Request('POST', server.BJN_API_SEARCH),
        )

        with self.assertRaisesRegex(RuntimeError, 'CAPTCHA'):
            server._bjn_fetch_search_page({'texto': 'despido abusivo'}, page=1)


if __name__ == '__main__':
    unittest.main()
