import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import render_smoke_test as smoke

BASE_URL = "https://example.onrender.com"


class FakeRequest:
    def __init__(self, navigation=True):
        self._navigation = navigation

    def is_navigation_request(self):
        return self._navigation


class FakeResponse:
    def __init__(self, status, url, frame=None, navigation=True, payload=None):
        self.status = status
        self.url = url
        self.frame = frame
        self.request = FakeRequest(navigation=navigation)
        self._payload = payload or {}

    async def json(self):
        return self._payload


class FakePage:
    def __init__(self, statuses):
        self.main_frame = object()
        self.statuses = list(statuses)
        self.responses = []
        self.handlers = []
        self.goto_calls = 0
        self.error_message = ""
        self.search_complete = False
        self.request = FakeRequestContext(statuses)

    def locator(self, selector):
        if selector != "#status":
            raise AssertionError(f"Unexpected selector: {selector}")
        return FakeStatusLocator(self.error_message)

    async def wait_for_function(self, expression, timeout):
        if self.error_message.startswith("Error:") or self.search_complete:
            return None
        raise TimeoutError("search completion not reached")

    def on(self, event, handler):
        if event == "response":
            self.handlers.append(handler)

    async def goto(self, url, wait_until, timeout):
        self.goto_calls += 1
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        response = FakeResponse(
            status,
            f"{BASE_URL}/",
            frame=self.main_frame,
            navigation=True,
        )
        self.responses.append(response)
        for handler in self.handlers:
            handler(response)
        return response if response.status < 500 else None


class FakeStatusLocator:
    def __init__(self, text):
        self.text = text

    async def inner_text(self):
        return self.text


class FakeRequestContext:
    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.calls = 0

    async def get(self, url, timeout):
        self.calls += 1
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        payload = {"worker_ready": status == 200}
        return FakeResponse(status, url, payload=payload)


class RenderSmokeRetryTests(unittest.IsolatedAsyncioTestCase):
    def test_detail_title_parser_accepts_the_actual_panel_title(self):
        self.assertEqual(smoke.detail_sentence_id("Sentencia N.º 226/2026"), "226/2026")

    def test_detail_title_parser_rejects_a_truncated_result_excerpt(self):
        self.assertIsNone(
            smoke.detail_sentence_id("…tencia definitiva de segunda instancia")
        )

    async def run_home_check(self, statuses):
        page = FakePage(statuses)
        result = smoke.CheckResult(url=BASE_URL)
        home_5xx = []
        page.on(
            "response",
            lambda response: smoke.record_http_response(
                response, page, BASE_URL, result, home_5xx
            ),
        )
        ready = await smoke.navigate_home_until_ready(
            page,
            BASE_URL,
            result,
            time.monotonic() + smoke.STARTUP_TIMEOUT_SECONDS,
        )
        return ready, page, result

    async def test_home_503_then_200_is_logged_as_transient(self):
        with patch.object(smoke, "STARTUP_TIMEOUT_SECONDS", 0.05), patch.object(
            smoke, "HOME_RETRY_INTERVAL_SECONDS", 0
        ):
            ready, page, result = await self.run_home_check([503, 200])

        self.assertTrue(ready)
        self.assertEqual(page.goto_calls, 2)
        self.assertEqual(result.http_5xx, [])
        self.assertEqual(
            result.transient_http_5xx,
            [{"status": 503, "url": f"{BASE_URL}/"}],
        )
        self.assertEqual(result.errors, [])
        self.assertEqual(result.as_dict()["result"], "PASS")

    async def test_persistent_home_503_fails_after_retry_window(self):
        with patch.object(smoke, "STARTUP_TIMEOUT_SECONDS", 0.02), patch.object(
            smoke, "HOME_RETRY_INTERVAL_SECONDS", 0.002
        ):
            ready, page, result = await self.run_home_check([503])

        self.assertFalse(ready)
        self.assertGreaterEqual(page.goto_calls, 2)
        self.assertEqual(result.transient_http_5xx, [])
        self.assertEqual(result.http_5xx, [{"status": 503, "url": f"{BASE_URL}/"}])
        self.assertTrue(any("503" in error for error in result.errors))
        self.assertEqual(result.as_dict()["result"], "FAIL")

    async def test_home_503_then_404_is_not_marked_as_recovered(self):
        with patch.object(smoke, "STARTUP_TIMEOUT_SECONDS", 0.05), patch.object(
            smoke, "HOME_RETRY_INTERVAL_SECONDS", 0
        ):
            ready, _, result = await self.run_home_check([503, 404])

        self.assertFalse(ready)
        self.assertEqual(result.transient_http_5xx, [])
        self.assertEqual(result.http_5xx, [{"status": 503, "url": f"{BASE_URL}/"}])
        self.assertTrue(any("404" in error for error in result.errors))
        self.assertEqual(result.as_dict()["result"], "FAIL")

    async def test_worker_status_503_then_ready_is_logged_as_transient(self):
        page = FakePage([200])
        page.request = FakeRequestContext([503, 200])
        result = smoke.CheckResult(url=BASE_URL)
        with patch.object(smoke, "STARTUP_TIMEOUT_SECONDS", 0.05), patch.object(
            smoke, "WORKER_READY_POLL_SECONDS", 0
        ):
            ready = await smoke.wait_for_worker_ready(
                page,
                BASE_URL,
                result,
                time.monotonic() + smoke.STARTUP_TIMEOUT_SECONDS,
            )

        self.assertTrue(ready)
        self.assertEqual(result.http_5xx, [])
        self.assertEqual(
            result.transient_http_5xx,
            [{"status": 503, "url": f"{BASE_URL}/api/status"}],
        )
        self.assertEqual(result.errors, [])

    async def test_persistent_worker_status_503_fails_and_remains_visible(self):
        page = FakePage([200])
        page.request = FakeRequestContext([503])
        result = smoke.CheckResult(url=BASE_URL)
        with patch.object(smoke, "STARTUP_TIMEOUT_SECONDS", 0.015), patch.object(
            smoke, "WORKER_READY_POLL_SECONDS", 0.001
        ):
            ready = await smoke.wait_for_worker_ready(
                page,
                BASE_URL,
                result,
                time.monotonic() + smoke.STARTUP_TIMEOUT_SECONDS,
            )

        self.assertFalse(ready)
        self.assertEqual(result.transient_http_5xx, [])
        self.assertEqual(
            result.http_5xx,
            [{"status": 503, "url": f"{BASE_URL}/api/status"}],
        )
        self.assertTrue(any("5xx" in error for error in result.errors))

    async def test_5xx_from_non_home_resource_remains_fatal(self):
        page = FakePage([200])
        result = smoke.CheckResult(url=BASE_URL)
        home_5xx = []
        response = FakeResponse(
            502,
            f"{BASE_URL}/api/buscar",
            frame=page.main_frame,
            navigation=False,
        )

        smoke.record_http_response(response, page, BASE_URL, result, home_5xx)

        self.assertEqual(result.http_5xx, [{"status": 502, "url": f"{BASE_URL}/api/buscar"}])
        self.assertEqual(home_5xx, [])
        self.assertEqual(result.as_dict()["result"], "FAIL")

    async def test_search_error_text_is_reported_immediately(self):
        page = FakePage([200])
        page.error_message = (
            'Error: Page.wait_for_selector: Timeout 15000ms exceeded; '
            'waiting for #formBusqueda\\:cajaQuery'
        )

        with self.assertRaisesRegex(
            RuntimeError,
            r"Page\.wait_for_selector: Timeout 15000ms exceeded",
        ):
            await smoke.wait_for_search_completion(page)

    async def test_search_results_complete_without_error(self):
        page = FakePage([200])
        page.search_complete = True

        await smoke.wait_for_search_completion(page)


if __name__ == "__main__":
    unittest.main()
