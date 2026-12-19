"""Browser half of the Phase 4 gate: first paint under 2 s on a warm cache.

RUN THIS ON A MACHINE WITH NETWORK ACCESS. It needs two things some sandboxes lack:

1. the `playwright` Python package (a `pyproject.toml` dev dependency) plus its
   Chromium browser (`uv run playwright install chromium`). One known CI sandbox
   pre-installs Chromium at a fixed `/opt/pw-browsers` instead of the default
   per-user cache; if that directory exists we point Playwright at it (and skip
   re-downloading), otherwise Playwright resolves its own default cache location
   (e.g. `~/Library/Caches/ms-playwright` on macOS) -- don't hardcode one path for
   every machine this runs on.
2. `unpkg.com` (maplibre-gl, deck.gl) and `tiles.openfreemap.org` (basemap tiles),
   reachable outbound. Without them the page cannot paint a map at all, so the
   number would be meaningless and is never guessed.

Both conditions are checked at runtime and the tests skip with a reason naming what is
missing. `test_page_degrades_when_the_map_libraries_are_blocked` needs only playwright:
it blocks the CDN on purpose and asserts our own code still renders honest status pills.

    uv run playwright install chromium   # first time only, if not already present
    uv run pytest tests/dash/test_first_paint.py -s

The measured number is printed as `first-contentful-paint (warm cache): NNN ms`.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

_CI_SANDBOX_BROWSERS = Path("/opt/pw-browsers")
if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ and _CI_SANDBOX_BROWSERS.is_dir():
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_CI_SANDBOX_BROWSERS)
# A sandbox's pre-installed Chromium build need not match the one the pinned playwright
# package expects (e.g. playwright wants headless_shell-1234, the sandbox ships 1243), so
# the default launch fails with "Executable doesn't exist". This stable symlink points at
# whatever build the sandbox ships; it is used only when the expected build is missing.
_CI_SANDBOX_CHROMIUM = _CI_SANDBOX_BROWSERS / "chromium"


def launch_chromium(pw: object) -> Any:
    """Launch headless Chromium, falling back to the sandbox's own build if needed."""
    chromium = pw.chromium  # type: ignore[attr-defined]
    if not Path(chromium.executable_path).exists() and _CI_SANDBOX_CHROMIUM.exists():
        return chromium.launch(executable_path=str(_CI_SANDBOX_CHROMIUM))
    return chromium.launch()


pytestmark = pytest.mark.slow

FIRST_PAINT_BUDGET_MS = 2000.0
# Layer pills are waited on as `attached`, not visible: since the Phase 7 sidebar tabs the
# Layers list is hidden behind its tab on load, and the assertion is the pill's status.
CDN_PROBES = (
    "https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.js",
    "https://unpkg.com/deck.gl@9.0.0/dist.min.js",
    "https://tiles.openfreemap.org/styles/dark",
)
BLOCKED_PATTERNS = ("**unpkg.com/**", "**tiles.openfreemap.org/**")


def playwright_api() -> object:
    return pytest.importorskip(
        "playwright.sync_api",
        reason=(
            "playwright is not installed; run `uv sync --group dev` then "
            "`uv run playwright install chromium`."
        ),
    )


def require_cdn() -> None:
    for url in CDN_PROBES:
        host = httpx.URL(url).host
        try:
            response = httpx.head(url, timeout=8.0, follow_redirects=True)
        except Exception as exc:
            pytest.skip(f"{host} is unreachable from this machine ({exc}); cannot measure paint")
        if response.status_code >= 400:
            pytest.skip(
                f"{host} returned HTTP {response.status_code} for {url}; the map libraries and "
                "basemap tiles are blocked here, so first paint cannot be measured"
            )


@contextmanager
def serve(app: FastAPI) -> Iterator[str]:
    """Run the app under uvicorn on an ephemeral port for the duration of the test."""
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        if not server.started:
            raise RuntimeError("uvicorn did not start")
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def first_contentful_paint_ms(page: object) -> float | None:
    return page.evaluate(  # type: ignore[attr-defined]
        "() => {const e = performance.getEntriesByName('first-contentful-paint')[0];"
        " return e ? e.startTime : null;}"
    )


def test_first_paint_under_two_seconds_on_a_warm_cache(app: FastAPI) -> None:
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            context = browser.new_context()  # one context => the HTTP cache is reused
            page = context.new_page()
            page.goto(base, wait_until="load")  # cold load: fills the cache
            page.goto(base, wait_until="load")  # warm load: the measured one
            page.wait_for_function(
                "() => performance.getEntriesByName('first-contentful-paint').length > 0",
                timeout=15_000,
            )
            fcp = first_contentful_paint_ms(page)
            print(f"first-contentful-paint (warm cache): {fcp:.0f} ms")
            assert fcp is not None, "the browser reported no first-contentful-paint entry"
            assert fcp < FIRST_PAINT_BUDGET_MS, f"first paint {fcp:.0f} ms exceeds the 2 s gate"
            # the map and the live data must actually arrive, not just the shell
            page.wait_for_selector("#map canvas", timeout=15_000)
            page.wait_for_selector(
                '#pill-citibike[data-status="fresh"]', state="attached", timeout=15_000
            )
        finally:
            browser.close()


def test_updates_arrive_over_sse_without_a_page_refresh(app: FastAPI) -> None:
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page()
            page.goto(base, wait_until="load")
            page.wait_for_selector('#connection-badge[data-mode="live"]', timeout=15_000)
            before = page.text_content("#updated")
            page.wait_for_function(
                "(previous) => document.getElementById('updated').textContent !== previous",
                arg=before,
                timeout=30_000,
            )
        finally:
            browser.close()


def test_page_degrades_when_the_map_libraries_are_blocked(app: FastAPI) -> None:
    """No CDN needed: with unpkg/tiles blocked the pills and the banner must still render."""
    api = playwright_api()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page()
            for pattern in BLOCKED_PATTERNS:
                page.route(pattern, lambda route: route.abort())
            page.goto(base, wait_until="load")
            page.wait_for_selector("#banner:not([hidden])", timeout=15_000)
            assert "unpkg.com" in (page.text_content("#banner") or "")
            page.wait_for_selector(
                '#pill-citibike[data-status="fresh"]', state="attached", timeout=15_000
            )
            # density has no samples in the test store: the pill must say error, honestly
            page.wait_for_selector(
                '#pill-density[data-status="error"]', state="attached", timeout=15_000
            )
            assert "nyc-vision" in (page.text_content("#detail-density") or "")
            # updates still arrive over SSE with no map on the page
            page.wait_for_selector('#connection-badge[data-mode="live"]', timeout=15_000)
        finally:
            browser.close()


def test_polling_fallback_when_the_sse_stream_is_unavailable(app: FastAPI) -> None:
    """No CDN needed: with /api/stream blocked the page must fall back to polling."""
    api = playwright_api()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page()
            for pattern in (*BLOCKED_PATTERNS, "**/api/stream**"):
                page.route(pattern, lambda route: route.abort())
            page.goto(base, wait_until="load")
            page.wait_for_selector('#connection-badge[data-mode="polling"]', timeout=15_000)
            page.wait_for_selector(
                '#pill-citibike[data-status="fresh"]', state="attached", timeout=15_000
            )
        finally:
            browser.close()


def test_wheel_zoom_through_every_tier_with_all_layers_on_logs_no_errors(app: FastAPI) -> None:
    """Every layer switches representation at the zoom tiers (city clusters/hexbins,
    neighbourhood dots, street disc+glyph). A deck.gl id reused across layer classes
    throws mid-draw and blanks every layer (commit 9f30fc6), so a full wheel cycle with
    all layers on must produce no console error and no uncaught exception."""
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            errors: list[str] = []
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            # The page opens fitted to the five boroughs (zoom ~9.9 at 1280x800); start
            # at the old default city zoom via the hash so the wheel cycle crosses all
            # three tiers as before.
            page.goto(f"{base}/#11.20/40.74840/-73.98550", wait_until="load")
            page.wait_for_selector("#map.ready", timeout=15_000)
            page.wait_for_selector(
                '#pill-citibike[data-status="fresh"]', state="attached", timeout=15_000
            )
            page.evaluate(
                "() => { for (const f of FEEDS) {"
                " const c = document.getElementById(`toggle-${f.key}`);"
                " if (!c.checked) c.click(); } }"
            )
            box = page.locator("#map").bounding_box()
            assert box is not None
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            tiers: set[str] = set()
            for direction in (-1, 1, -1):
                for _ in range(25):
                    page.mouse.wheel(0, direction * 120)
                    page.wait_for_timeout(40)
                    tiers.add(page.evaluate("() => zoomTier(map.getZoom())"))
                page.wait_for_timeout(500)
            assert tiers == {"city", "neighbourhood", "street"}, tiers
            assert errors == [], errors
        finally:
            browser.close()
