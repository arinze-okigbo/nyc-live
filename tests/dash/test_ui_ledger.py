"""Feed ledger (Feeds tab, js/ledger.js) and the print stylesheet (css/print.css).

Static checks read the shipped files. Browser checks serve the real app over the fake
registry from tests/dash/conftest.py (synthetic records, never shown as NYC data) with
the CDN and SSE stream blocked, so they run offline. The registry is primed through
the real cache before serving, so every row, state and history point on screen comes
from the app's own GET /api/ledger.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from nyc_dash import STATIC_DIR
from nyc_dash.app import create_app
from nyc_live.config import Settings
from nyc_live.contracts import FeedName
from tests.dash.conftest import build_fakes, make_services
from tests.dash.test_first_paint import BLOCKED_PATTERNS, launch_chromium, playwright_api, serve

LEDGER_JS = (STATIC_DIR / "js" / "ledger.js").read_text()
LEDGER_CSS = (STATIC_DIR / "css" / "ledger.css").read_text()
PRINT_CSS = (STATIC_DIR / "css" / "print.css").read_text()
INDEX = (STATIC_DIR / "index.html").read_text()


# --------------------------------------------------------------------------- static


def test_ledger_assets_are_linked_and_print_css_is_print_only() -> None:
    assert '<script defer src="/js/ledger.js"></script>' in INDEX
    assert re.search(r'<link rel="stylesheet" href="/css/print.css" media="print"\s*/?>', INDEX)
    assert 'id="ledger-section"' in INDEX and 'id="tab-feeds-count"' in INDEX


def test_ledger_js_reads_only_its_endpoints_and_honours_pause() -> None:
    fetched = set(re.findall(r'"(/api/[a-z_/]+)"', LEDGER_JS))
    assert fetched == {"/api/ledger", "/api/health"}
    assert "updatesPaused" in LEDGER_JS
    # Never draws a line from fewer than two history points.
    assert "history.length < 2" in LEDGER_JS
    # Real table semantics, restated with roles for the grid layout.
    for needle in ("<caption", 'scope="col"', 'scope="row"', 'role="rowheader"', "aria-expanded"):
        assert needle in LEDGER_JS, needle
    # External source links never get window.opener.
    assert 'rel="noopener noreferrer external"' in LEDGER_JS


def test_ledger_css_has_compact_layout_and_wide_table() -> None:
    assert "@container ledger (min-width: 600px)" in LEDGER_CSS
    assert "prefers-reduced-motion" in LEDGER_CSS


def test_print_css_hides_map_and_forces_every_tabpanel_visible() -> None:
    for selector in ("#map", ".maplibregl-control-container", "#sheet-handle", ".search-box"):
        assert selector in PRINT_CSS, selector
    for panel in ("#tabpanel-now", "#tabpanel-alerts", "#tabpanel-feeds"):
        assert panel in PRINT_CSS, panel
    assert "display: block !important" in PRINT_CSS
    assert 'content: " (" attr(href) ")"' in PRINT_CSS


# --------------------------------------------------------------------------- browser


def primed_app(settings: Settings, now: datetime) -> FastAPI:
    """Real cache over fakes: one stale, one down, one awaiting key, Citi Bike with
    four history points and every other feed with exactly one."""
    fakes = build_fakes(now, born_stale={FeedName.NYC_311}, down={FeedName.WEATHER})

    async def prime() -> None:
        await fakes.registry.refresh_all()
        for _ in range(3):
            await fakes.registry[FeedName.CITIBIKE].get(force=True)

    asyncio.run(prime())
    fakes.kill(FeedName.NYC_311)  # keeps its last good (already expired) snapshot: stale
    services = make_services(settings, httpx.AsyncClient(), fakes, None)
    return create_app(services)


@contextmanager
def ledger_page(
    app: FastAPI, *, viewport: tuple[int, int] = (1280, 800), mobile: bool = False
) -> Iterator[tuple[Any, str, list[str]]]:
    api: Any = playwright_api()
    with serve(app) as base, api.sync_playwright() as pw:
        browser: Any = launch_chromium(pw)
        try:
            context = browser.new_context(
                viewport={"width": viewport[0], "height": viewport[1]},
                is_mobile=mobile,
                has_touch=mobile,
            )
            page = context.new_page()
            errors: list[str] = []
            page.on(
                "console",
                lambda m: (
                    errors.append(m.text)
                    if m.type == "error" and "Failed to load resource" not in m.text
                    else None
                ),
            )
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            for pattern in (*BLOCKED_PATTERNS, "**/api/stream**"):
                page.route(pattern, lambda route: route.abort())
            page.goto(base + "/", wait_until="load")
            page.wait_for_function("() => typeof selectSidebarTab === 'function'")
            page.click("#tab-feeds")
            page.wait_for_selector("#ledger-body tr.ledger-row")
            yield page, base, errors
        finally:
            browser.close()


def row_state(page: Any, feed: str) -> str:
    return page.get_attribute(f'tr.ledger-row[data-feed="{feed}"]', "data-state")


@pytest.mark.slow
def test_ledger_renders_one_row_per_feed_with_honest_states(
    settings: Settings, frozen_now: datetime
) -> None:
    app = primed_app(settings, frozen_now)
    with ledger_page(app) as (page, base, errors):
        body = httpx.get(base + "/api/ledger").json()
        feeds = [f["feed"] for f in body["feeds"]]
        rows = page.eval_on_selector_all(
            "#ledger-body tr.ledger-row", "rs => rs.map(r => r.dataset.feed)"
        )
        assert sorted(rows) == sorted(feeds)
        assert len(rows) == len(feeds) == 10

        # Problems first: down, then stale, then awaiting key.
        assert rows[0] == "weather" and row_state(page, "weather") == "down"
        assert rows[1] == "nyc_311" and row_state(page, "nyc_311") == "stale"
        assert {rows[2], rows[3]} == {"mta_bus", "ny511_cameras"}

        bus = page.inner_text('tr.ledger-row[data-feed="mta_bus"] .ledger-status')
        assert "Awaiting key" in bus and "Down" not in bus
        stale = page.inner_text('tr.ledger-row[data-feed="nyc_311"] .ledger-status')
        assert "Stale" in stale and "last good" in stale
        down = page.inner_text('tr.ledger-row[data-feed="weather"] .ledger-status')
        assert "Down" in down and "HTTP 403" in down

        # Badge: down + stale only, never awaiting key.
        assert page.inner_text("#tab-feeds-count") == "2"
        summary = page.inner_text("#ledger-summary")
        assert summary.startswith("10 feeds · 6 live · 1 stale · 1 down · 2 awaiting key")

        # One history point: words, no line. Four: an SVG line.
        one = 'tr.ledger-row[data-feed="dohmh_inspections"] .ledger-hist'
        assert page.query_selector(f"{one} svg") is None
        assert page.inner_text(one).startswith("collecting since ")
        many = 'tr.ledger-row[data-feed="citibike"] .ledger-hist'
        assert page.query_selector(f"{many} svg polyline") is not None
        assert re.match(
            r"\d+ refreshes since \d\d:\d\d, 0 failed, count 2",
            page.text_content(f"{many} .ledger-sr") or "",
        )

        # Disclosure: click expands a detail row with the source and the error verbatim.
        toggle = 'tr.ledger-row[data-feed="weather"] .ledger-toggle'
        assert page.get_attribute(toggle, "aria-expanded") == "false"
        page.click(toggle)
        assert page.get_attribute(toggle, "aria-expanded") == "true"
        detail = page.inner_text("#ledger-detail-weather")
        assert "upstream_http" in detail and "HTTP 403 from https://fake.test/weather" in detail
        page.focus('tr.ledger-row[data-feed="citibike"] .ledger-toggle')
        page.keyboard.press("Enter")
        assert page.is_visible("#ledger-detail-citibike")
        link = page.query_selector("#ledger-detail-citibike a.ledger-url")
        assert link is not None and "noopener" in (link.get_attribute("rel") or "")

        # Paused: a scheduled refresh does not fetch; resuming fetches the ledger now.
        seen: list[str] = []
        page.on("request", lambda r: seen.append(r.url) if "/api/ledger" in r.url else None)
        page.evaluate("() => { updatesPaused = true; scheduledLedgerRefresh(); }")
        page.wait_for_timeout(300)
        assert seen == []
        page.evaluate("() => { updatesPaused = false; tickLedgerAges(); }")
        page.wait_for_timeout(500)
        assert len(seen) == 1
        assert errors == []


@pytest.mark.slow
def test_ledger_has_no_horizontal_overflow_at_390px(
    settings: Settings, frozen_now: datetime
) -> None:
    app = primed_app(settings, frozen_now)
    with ledger_page(app, viewport=(390, 844), mobile=True) as (page, _base, errors):
        for _ in range(3):  # sheet to full height
            page.focus("#sheet-handle")
            page.keyboard.press("ArrowUp")
        page.click('tr.ledger-row[data-feed="weather"] .ledger-toggle')
        page.wait_for_timeout(400)
        overflow = page.evaluate(
            """() => {
              const doc = document.documentElement;
              const panel = document.getElementById('panel');
              const right = panel.getBoundingClientRect().right;
              const cells = [...document.querySelectorAll('#ledger-table th, #ledger-table td')]
                .filter((c) => c.getClientRects().length)
                .filter((c) => c.getBoundingClientRect().right > right + 0.5)
                .map((c) => c.className);
              return {doc: doc.scrollWidth - doc.clientWidth,
                      panel: panel.scrollWidth - panel.clientWidth, cells};
            }"""
        )
        assert overflow == {"doc": 0, "panel": 0, "cells": []}
        assert errors == []


@pytest.mark.slow
def test_print_media_shows_ledger_and_hides_map(settings: Settings, frozen_now: datetime) -> None:
    app = primed_app(settings, frozen_now)
    with ledger_page(app) as (page, _base, errors):
        page.click("#tab-now")  # print must not depend on the Feeds tab being selected
        page.emulate_media(media="print")
        shown = page.evaluate(
            """() => Object.fromEntries(
              ['map', 'tabpanel-feeds', 'tabpanel-alerts', 'tabpanel-now', 'sheet-handle',
               'pause-button', 'ledger-detail-citibike']
                .map((id) => [id, getComputedStyle(document.getElementById(id)).display]))"""
        )
        assert shown["map"] == "none"
        assert shown["sheet-handle"] == "none" and shown["pause-button"] == "none"
        assert shown["tabpanel-feeds"] == "block" and shown["tabpanel-alerts"] == "block"
        assert shown["tabpanel-now"] == "block"
        assert shown["ledger-detail-citibike"] == "table-row"  # every detail row prints
        assert errors == []
