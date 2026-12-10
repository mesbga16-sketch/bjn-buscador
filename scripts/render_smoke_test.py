#!/usr/bin/env python3
"""Hourly post-deploy smoke test for the three public BJN instances.

Checks service/worker readiness, searches for more than 10 results, opens the
second result card, and asserts that its identifier matches the detail title.
A 5xx during initial startup is retried for up to 120 seconds; recovered 5xx
responses are reported as transient. Persistent 5xx and functional failures
still fail the run.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

TARGETS = [
    "https://bjn-buscador.onrender.com",
    "https://alucionacion-buscador-uy.onrender.com",
    "https://bjn-buscador-1.onrender.com",
]
SEARCH_TEXT = "despido abusivo"
RESULT_LIMIT = "20 resultados"
SEARCH_TIMEOUT_MS = 120_000
STARTUP_TIMEOUT_SECONDS = 120
HOME_RETRY_INTERVAL_SECONDS = 5
WORKER_READY_POLL_SECONDS = 5


@dataclass
class CheckResult:
    url: str
    checks: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    http_5xx: list[dict[str, Any]] = field(default_factory=list)
    transient_http_5xx: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "result": "PASS" if not self.errors and not self.http_5xx else "FAIL",
            "checks": self.checks,
            "errors": self.errors,
            "http_5xx": self.http_5xx,
            "transient_http_5xx": self.transient_http_5xx,
        }


def normalized_id(value: str) -> str:
    return re.sub(r"\s+", "", value).upper()


def first_sentence_id(text: str) -> str | None:
    """Extract the ID from a card or title like '194/2026 DEFINITIVA ...'."""
    match = re.match(
        r"^\s*([^\s]+)\s+(?:DEFINITIVA|INTERLOCUTORIA)\b",
        text.replace("\n", " "),
        flags=re.IGNORECASE,
    )
    return normalized_id(match.group(1)) if match else None


def detail_sentence_id(text: str) -> str | None:
    """Extract an ID only from the detail panel's explicit title."""
    match = re.match(
        r"^\s*Sentencia\s+N[.º°]*\s+([A-Z0-9][A-Z0-9.-]*/\d{4})\s*$",
        text or "",
        flags=re.IGNORECASE,
    )
    return normalized_id(match.group(1)) if match else None


def _add_unique(items: list[dict[str, Any]], item: dict[str, Any]) -> None:
    if item not in items:
        items.append(item)


def _is_home_navigation(response: Any, page: Any, base_url: str) -> bool:
    """Return true only for the main-frame navigation to the service root."""
    try:
        if not response.request.is_navigation_request():
            return False
        if response.frame != page.main_frame:
            return False
        target = urlsplit(base_url)
        requested = urlsplit(response.url)
        return (
            requested.scheme.lower() == target.scheme.lower()
            and requested.netloc.lower() == target.netloc.lower()
            and requested.path in ("", "/")
        )
    except Exception:
        return False


def record_http_response(
    response: Any,
    page: Any,
    base_url: str,
    result: CheckResult,
    home_5xx: list[dict[str, Any]] | None = None,
) -> None:
    """Buffer only the initial root navigation's 5xx for bounded retry."""
    if response.status < 500:
        return

    item = {"status": response.status, "url": response.url}
    if home_5xx is not None and _is_home_navigation(response, page, base_url):
        _add_unique(home_5xx, item)
        return
    _add_unique(result.http_5xx, item)


def _finalize_home_5xx(
    result: CheckResult,
    home_5xx: list[dict[str, Any]],
    *,
    recovered: bool,
) -> None:
    destination = result.transient_http_5xx if recovered else result.http_5xx
    for item in home_5xx:
        _add_unique(destination, item)


async def navigate_home_until_ready(
    page: Any,
    base_url: str,
    result: CheckResult,
    deadline: float,
) -> Any | None:
    """Retry HTTP 5xx on the initial page load until the shared startup deadline."""
    home_5xx: list[dict[str, Any]] = []
    retry_active = [True]

    def on_response(response: Any) -> None:
        record_http_response(
            response,
            page,
            base_url,
            result,
            home_5xx if retry_active[0] else None,
        )

    page.on("response", on_response)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _finalize_home_5xx(result, home_5xx, recovered=False)
                status = home_5xx[-1]["status"] if home_5xx else "sin respuesta"
                result.errors.append(
                    "La página principal no quedó disponible dentro de "
                    f"{STARTUP_TIMEOUT_SECONDS}s; último HTTP={status}"
                )
                return None

            try:
                response = await page.goto(
                    base_url,
                    wait_until="domcontentloaded",
                    timeout=max(1, min(60_000, int(remaining * 1000))),
                )
            except Exception as exc:
                remaining = deadline - time.monotonic()
                if home_5xx and remaining > 0:
                    await asyncio.sleep(min(HOME_RETRY_INTERVAL_SECONDS, remaining))
                    continue
                if home_5xx:
                    _finalize_home_5xx(result, home_5xx, recovered=False)
                    result.errors.append(
                        "La página principal no se recuperó de HTTP "
                        f"{home_5xx[-1]['status']} dentro de "
                        f"{STARTUP_TIMEOUT_SECONDS}s"
                    )
                    return None
                _finalize_home_5xx(result, home_5xx, recovered=False)
                result.errors.append(
                    f"Error al cargar la página principal: {type(exc).__name__}: {exc}"
                )
                return None

            if response is None:
                remaining = deadline - time.monotonic()
                if home_5xx and remaining > 0:
                    await asyncio.sleep(min(HOME_RETRY_INTERVAL_SECONDS, remaining))
                    continue
                if home_5xx:
                    _finalize_home_5xx(result, home_5xx, recovered=False)
                    result.errors.append(
                        "La página principal no se recuperó de HTTP "
                        f"{home_5xx[-1]['status']} dentro de "
                        f"{STARTUP_TIMEOUT_SECONDS}s"
                    )
                    return None
                _finalize_home_5xx(result, home_5xx, recovered=False)
                result.errors.append("La página principal no devolvió una respuesta HTTP")
                return None

            if response.status == 200:
                # Playwright emits the response event before page.goto returns.
                _finalize_home_5xx(result, home_5xx, recovered=True)
                return response

            if response.status >= 500 and _is_home_navigation(response, page, base_url):
                # Defensive fallback in case a Playwright implementation omits
                # the page-level response event for the main navigation.
                record_http_response(response, page, base_url, result, home_5xx)
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    await asyncio.sleep(min(HOME_RETRY_INTERVAL_SECONDS, remaining))
                    continue

                _finalize_home_5xx(result, home_5xx, recovered=False)
                result.errors.append(
                    "La página principal siguió respondiendo HTTP "
                    f"{response.status} durante {STARTUP_TIMEOUT_SECONDS}s"
                )
                return None

            # Any non-200 response remains a functional failure; do not classify
            # an earlier 5xx as recovered unless the root actually returned 200.
            _finalize_home_5xx(result, home_5xx, recovered=False)
            result.errors.append(f"La página principal respondió {response.status}")
            return None
    finally:
        retry_active[0] = False


async def wait_for_worker_ready(
    page: Any,
    base_url: str,
    result: CheckResult,
    deadline: float,
) -> bool:
    """Poll /api/status until ready or the per-service startup deadline expires."""
    last_status: int | None = None
    last_data: dict[str, Any] = {}
    worker_5xx: list[dict[str, Any]] = []

    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        try:
            response = await page.request.get(
                f"{base_url}/api/status",
                timeout=max(1, min(10_000, int(remaining * 1000))),
            )
            last_status = response.status
            if response.status >= 500:
                _add_unique(
                    worker_5xx,
                    {"status": response.status, "url": response.url},
                )
            try:
                last_data = await response.json()
            except Exception:
                last_data = {}
            if response.status == 200 and last_data.get("worker_ready") is True:
                for item in worker_5xx:
                    _add_unique(result.transient_http_5xx, item)
                result.checks.append("/api/status HTTP 200 y worker_ready=true")
                return True
        except Exception as exc:
            last_data = {"request_error": f"{type(exc).__name__}: {exc}"}

        remaining = deadline - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(min(WORKER_READY_POLL_SECONDS, remaining))

    for item in worker_5xx:
        _add_unique(result.http_5xx, item)
    result.errors.append(
        "El worker no quedó listo dentro de "
        f"{STARTUP_TIMEOUT_SECONDS}s; último status HTTP={last_status}, "
        f"respuesta={json.dumps(last_data, ensure_ascii=False)}"
    )
    if worker_5xx:
        result.errors.append(
            "Se mantuvieron respuestas HTTP 5xx al consultar /api/status "
            "durante la ventana de arranque"
        )
    return False


async def wait_for_search_completion(page: Any) -> None:
    """Wait for search results or surface the UI's explicit search error."""
    await page.wait_for_function(
        """() => document.body.innerText.includes('resultados encontrados') ||
            (document.getElementById('status')?.innerText || '').trim().startsWith('Error:')""",
        timeout=SEARCH_TIMEOUT_MS,
    )
    status_text = (await page.locator("#status").inner_text()).strip()
    if status_text.startswith("Error:"):
        raise RuntimeError(
            f"Error de búsqueda reportado por la aplicación: {status_text}"
        )


async def run_one(browser: Any, base_url: str) -> CheckResult:
    result = CheckResult(url=base_url)
    page = await browser.new_page()
    startup_deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS

    try:
        home_response = await navigate_home_until_ready(
            page, base_url, result, startup_deadline
        )
        if not home_response:
            return result

        remaining = startup_deadline - time.monotonic()
        if remaining <= 0:
            result.errors.append(
                f"Se agotó la ventana de arranque de {STARTUP_TIMEOUT_SECONDS}s"
            )
            return result
        await page.locator("#s-texto").wait_for(
            timeout=max(1, min(30_000, int(remaining * 1000)))
        )
        if not await wait_for_worker_ready(
            page, base_url, result, startup_deadline
        ):
            return result

        await page.locator("#s-texto").fill(SEARCH_TEXT)
        await page.locator("#s-tipo").select_option(label="Frase exacta")
        await page.locator("#s-ordenar").select_option(
            label="Fecha (más reciente)"
        )
        await page.locator("#s-paginas").select_option(label=RESULT_LIMIT)
        await page.get_by_role("button", name="Buscar", exact=True).click(
            timeout=15_000
        )
        await wait_for_search_completion(page)

        body_text = await page.locator("body").inner_text()
        count_match = re.search(r"(\d+)\s+resultados encontrados", body_text)
        count = int(count_match.group(1)) if count_match else 0
        if count <= 10:
            result.errors.append(
                f"La búsqueda no devolvió más de 10 resultados (conteo={count})"
            )
            return result
        result.checks.append(f"Búsqueda devolvió {count} resultados (>10)")

        cards = await page.locator('[role="button"]').evaluate_all(
            """elements => elements.map((element, index) => ({
                index,
                text: (element.innerText || '').trim()
            })).filter(item => /^\\S+\\s+(?:DEFINITIVA|INTERLOCUTORIA)\\b/i.test(item.text))"""
        )
        if len(cards) < 2:
            result.errors.append(
                f"Se encontraron {len(cards)} tarjetas de sentencia; se requieren al menos 2"
            )
            return result

        second_card = cards[1]
        expected_id = first_sentence_id(second_card["text"])
        if not expected_id:
            result.errors.append(
                f"No se pudo extraer el identificador de la segunda tarjeta: {second_card['text'][:160]}"
            )
            return result
        result.checks.append(f"Segunda tarjeta: {expected_id}")

        await page.locator('[role="button"]').nth(second_card["index"]).click(
            timeout=15_000
        )
        await page.wait_for_function(
            "document.body.innerText.includes('Texto completo')",
            timeout=SEARCH_TIMEOUT_MS,
        )
        detail_title = (await page.locator("#detail-title").inner_text()).strip()
        detail_id = detail_sentence_id(detail_title)
        if expected_id != detail_id:
            result.errors.append(
                f"El detalle no coincide: tarjeta={expected_id}, título={detail_title!r}, "
                f"encabezado_detectado={detail_id!r}"
            )
        else:
            result.checks.append(f"Encabezado del detalle coincide: {expected_id}")
    except Exception as exc:
        result.errors.append(f"{type(exc).__name__}: {exc}")
    finally:
        await page.close()

    return result


async def main() -> int:
    async with async_playwright() as playwright:
        launch_options: dict[str, Any] = {}
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH") or shutil.which(
            "chromium"
        )
        if executable:
            launch_options["executable_path"] = executable
            launch_options["args"] = ["--no-sandbox", "--disable-dev-shm-usage"]
        browser = await playwright.chromium.launch(**launch_options)
        results = [await run_one(browser, url) for url in TARGETS]
        await browser.close()

    failed = False
    for result in results:
        data = result.as_dict()
        print(json.dumps(data, ensure_ascii=False))
        if data["result"] != "PASS":
            failed = True

    print("SMOKE TEST: FAIL" if failed else "SMOKE TEST: PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
