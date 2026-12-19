"""Browser checks for the Phase 7 layout lane: sidebar tabs, the bottom sheet, and the
demo badge.

Records come from the `app` fixture (tests/dash/conftest.py). The CDN is blocked, which
the page already handles (no map, sidebar still live), so these run offline. The one
mocked response is `GET /api` for the demo badge, built from the contract shape in
phase7-contract.md; it changes only the `demo` key of the real response.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi import FastAPI

from nyc_dash import STATIC_DIR
from tests.dash.test_first_paint import BLOCKED_PATTERNS, launch_chromium, playwright_api, serve

pytestmark = pytest.mark.slow

INDEX = (STATIC_DIR / "index.html").read_text()
FROZEN_IDS = (
    "demo-badge",
    "map-legend",
    "insights-section",
    "alerts-section",
    "layers",
    "detail-panel",
    "search-input",
    "search-results",
    "borough-filter",
    "shortcuts-overlay",
    "shortcuts-button",
    "shortcuts-body",
    "now-trains",
    "now-alerts",
    "now-bikes",
)


def test_frozen_mount_point_ids_survive_the_tab_restructure() -> None:
    for frozen in FROZEN_IDS:
        assert f'id="{frozen}"' in INDEX, frozen
    # #insights-section stays before #alerts-section, and #map-legend inside #map.
    assert INDEX.index('id="insights-section"') < INDEX.index('id="alerts-section"')
    map_block = INDEX[INDEX.index('<div id="map"') : INDEX.index('<aside id="panel">')]
    assert 'id="map-legend"' in map_block


def test_tabs_have_tablist_semantics_in_the_markup() -> None:
    assert 'role="tablist"' in INDEX
    for name in ("now", "alerts", "layers"):
        tab = re.search(rf'<button[^>]*id="tab-{name}"[^>]*>', INDEX, flags=re.DOTALL)
        assert tab, name
        assert 'role="tab"' in tab.group(0)
        assert f'aria-controls="tabpanel-{name}"' in tab.group(0)
        assert f'id="tabpanel-{name}" role="tabpanel" aria-labelledby="tab-{name}"' in INDEX
    # The tab shortcut is documented in the help overlay.
    assert 'id="shortcuts-tabs"' in INDEX


@contextmanager
def open_page(
    app: FastAPI,
    *,
    path: str = "/",
    viewport: tuple[int, int] = (1280, 800),
    mobile: bool = False,
    demo: dict[str, Any] | None = None,
    api_status: int | None = None,
) -> Iterator[tuple[Any, list[str]]]:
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
            # The CDN and the SSE stream are blocked on purpose; their failed loads are
            # expected noise. Anything else logged as an error is a failure.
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
            if demo is not None or api_status is not None:

                def handle_api(route: Any) -> None:
                    if api_status is not None:
                        route.fulfill(status=api_status, json={"detail": "Not Found"})
                        return
                    response = route.fetch()
                    body = response.json()
                    body["demo"] = demo
                    route.fulfill(response=response, json=body)

                page.route(re.compile(r".*/api$"), handle_api)
            page.goto(base + path, wait_until="load")
            page.wait_for_function("() => typeof selectSidebarTab === 'function'")
            yield page, errors
        finally:
            browser.close()


def selected_tab(page: Any) -> str:
    return page.evaluate(
        "() => document.querySelector('[role=tab][aria-selected=true]').dataset.tab"
    )


def visible_panels(page: Any) -> list[str]:
    return page.evaluate(
        "() => [...document.querySelectorAll('[role=tabpanel]')]"
        ".filter((p) => !p.hidden).map((p) => p.id)"
    )


def test_tabs_switch_by_click_arrow_keys_and_shift_digit(app: FastAPI) -> None:
    with open_page(app) as (page, errors):
        assert selected_tab(page) == "now"
        assert visible_panels(page) == ["tabpanel-now"]
        page.click("#tab-alerts")
        assert selected_tab(page) == "alerts"
        assert visible_panels(page) == ["tabpanel-alerts"]
        assert page.is_visible("#alerts-section") or page.evaluate(
            "() => !document.getElementById('tabpanel-alerts').hidden"
        )
        # Roving tabindex: only the selected tab is in the Tab order.
        assert page.evaluate(
            "() => [...document.querySelectorAll('[role=tab]')].map((t) => t.tabIndex)"
        ) == [-1, 0, -1, -1]  # four tabs since the orchestrator added Feeds
        page.focus("#tab-alerts")
        page.keyboard.press("ArrowRight")
        assert selected_tab(page) == "layers"
        assert page.evaluate("() => document.activeElement.id") == "tab-layers"
        page.keyboard.press("ArrowRight")
        assert selected_tab(page) == "feeds"
        page.keyboard.press("ArrowRight")  # wraps
        assert selected_tab(page) == "now"
        page.keyboard.press("End")
        assert selected_tab(page) == "feeds"
        page.keyboard.press("Home")
        assert selected_tab(page) == "now"
        # Shift+2 from the page body selects Alerts; a plain digit does not touch tabs.
        page.evaluate("() => document.activeElement.blur()")
        page.keyboard.press("Shift+Digit2")
        assert selected_tab(page) == "alerts"
        page.keyboard.press("Digit3")
        assert selected_tab(page) == "alerts"
        page.keyboard.press("Shift+Digit4")
        assert selected_tab(page) == "feeds"
        page.keyboard.press("Shift+Digit2")
        assert selected_tab(page) == "alerts"
        # ...and never while typing in the search box.
        page.focus("#search-input")
        page.keyboard.press("Shift+Digit3")
        assert selected_tab(page) == "alerts"
        assert errors == [], errors


def test_selected_tab_persists_in_the_url_without_touching_the_map_hash(app: FastAPI) -> None:
    deep_link = "/?tab=layers#13.00/40.75800/-73.98550"
    with open_page(app, path=deep_link) as (page, errors):
        assert selected_tab(page) == "layers"
        assert visible_panels(page) == ["tabpanel-layers"]
        page.click("#tab-alerts")
        url = page.evaluate("() => location.search + location.hash")
        assert url == "?tab=alerts#13.00/40.75800/-73.98550"
        page.click("#tab-now")
        # The default tab drops the param entirely; the map hash is untouched.
        assert page.evaluate("() => location.search + location.hash") == (
            "#13.00/40.75800/-73.98550"
        )
        assert errors == [], errors


def test_unknown_tab_param_falls_back_to_now(app: FastAPI) -> None:
    with open_page(app, path="/?tab=nonsense") as (page, _errors):
        assert selected_tab(page) == "now"


def test_alerts_badge_shows_lines_not_good_only_with_a_live_feed_status(app: FastAPI) -> None:
    with open_page(app) as (page, errors):
        page.wait_for_function(
            "() => ['fresh','stale'].includes(document.getElementById('now-alerts').dataset.status)",
            timeout=15_000,
        )
        # Pin the value: the alerts board republishes its own count on every render,
        # which would race this assertion under load.
        page.evaluate(
            "() => { window.__pinned = 4; Object.defineProperty(window, 'linesNotGood', "
            "{ configurable: true, get: () => window.__pinned, set: () => {} });"
            " document.dispatchEvent(new Event('lines-not-good')); }"
        )
        badge = page.locator("#tab-alerts-count")
        assert badge.is_visible()
        assert badge.text_content() == "4"
        label = page.get_attribute("#tab-alerts", "aria-label") or ""
        assert "4 lines not in good service" in label
        # Unset: no badge, never a guessed number.
        page.evaluate(
            "() => { window.__pinned = undefined; document.dispatchEvent(new Event('lines-not-good')); }"
        )
        assert not badge.is_visible()
        page.evaluate(
            "() => { window.__pinned = 4; document.dispatchEvent(new Event('lines-not-good')); }"
        )
        assert badge.is_visible()
        # Zero or a non-number hides it again.
        page.evaluate(
            "() => { window.__pinned = 0; document.dispatchEvent(new Event('lines-not-good')); }"
        )
        assert not badge.is_visible()
        page.evaluate(
            "() => { window.__pinned = 'x'; document.dispatchEvent(new Event('lines-not-good')); }"
        )
        assert not badge.is_visible()
        # A feed in error means no trustworthy count, so no badge.
        page.evaluate(
            "() => { window.__pinned = 3;"
            " document.getElementById('now-alerts').dataset.status = 'error';"
            " document.dispatchEvent(new Event('lines-not-good')); }"
        )
        assert not badge.is_visible()
        assert errors == [], errors


DEMO = {
    "enabled": True,
    "recorded_at": "2026-12-16T13:42:00+00:00",
    "source": "packages/nyc-dash/src/nyc_dash/demo_snapshot",
    "note": "Replaying a recorded snapshot of real envelopes.",
}


def test_demo_badge_is_shown_with_ny_time_and_opens_its_note(app: FastAPI) -> None:
    with open_page(app, demo=DEMO) as (page, errors):
        page.wait_for_selector("#demo-badge:not([hidden])", timeout=10_000)
        text = page.text_content("#demo-badge") or ""
        # 13:42 UTC on Dec 16 is 8:42 AM in New York (EST).
        assert "Demo" in text and "Dec 16, 8:42 AM ET" in text
        assert page.evaluate("() => document.body.classList.contains('is-demo')")
        assert (
            page.evaluate(
                "() => getComputedStyle(document.getElementById('map'), '::after').height"
            )
            == "2px"
        )
        assert not page.is_visible("#demo-popover")
        page.click("#demo-badge")
        assert page.is_visible("#demo-popover")
        assert page.get_attribute("#demo-badge", "aria-expanded") == "true"
        assert "Replaying a recorded snapshot" in (page.text_content("#demo-popover") or "")
        assert "Dec 16, 2026" in (page.text_content("#demo-popover-recorded") or "")
        page.keyboard.press("Escape")
        assert not page.is_visible("#demo-popover")
        assert errors == [], errors


def test_demo_badge_stays_hidden_on_live_data_and_on_a_failed_api(app: FastAPI) -> None:
    with open_page(app, demo=None) as (page, _errors):
        page.wait_for_timeout(500)
        assert not page.is_visible("#demo-badge")
        assert not page.evaluate("() => document.body.classList.contains('is-demo')")
    with open_page(app, api_status=404) as (page, _errors):
        page.wait_for_timeout(500)
        assert not page.is_visible("#demo-badge")


def test_phone_bottom_sheet_snaps_and_opens_for_keyboard_focus(app: FastAPI) -> None:
    with open_page(app, viewport=(390, 844), mobile=True) as (page, errors):
        handle = page.locator("#sheet-handle")
        assert handle.is_visible()

        def sheet() -> dict[str, Any]:
            return page.evaluate(
                "() => ({ snap: document.getElementById('panel').dataset.snap,"
                " h: document.getElementById('panel').getBoundingClientRect().height,"
                " main: document.querySelector('main').clientHeight })"
            )

        page.wait_for_timeout(400)  # height transition
        peek = sheet()
        assert peek["snap"] == "peek"
        # Peek shows the tab bar and the first lines of the Now tab: the first row of the
        # 2x2 Right-now grid (changed by the answer lane: the grid is no longer one
        # sideways-scrolling row, so the whole grid no longer fits a peek).
        row_bottom, viewport_h = page.evaluate(
            "() => [document.querySelector('.now-grid > .now-tile').getBoundingClientRect()"
            ".bottom, window.innerHeight]"
        )
        assert row_bottom <= viewport_h, (row_bottom, viewport_h, peek)
        assert page.is_visible("#tab-now")
        handle.click()
        page.wait_for_timeout(400)
        half = sheet()
        assert half["snap"] == "half"
        # Half is at least half the screen and at least halfway from peek to full, so the
        # middle snap is always a real step (it was 28 px above peek on a 390x844 phone).
        assert half["h"] >= half["main"] * 0.5 - 2, (half, peek)
        assert half["h"] - peek["h"] >= 100, (half, peek)
        assert page.get_attribute("#sheet-handle", "aria-expanded") == "true"
        page.focus("#sheet-handle")
        page.keyboard.press("ArrowUp")
        page.wait_for_timeout(400)
        full = sheet()
        assert full["snap"] == "full"
        assert full["h"] - half["h"] >= 50, (full, half)
        page.keyboard.press("End")
        page.wait_for_timeout(400)
        assert sheet()["snap"] == "peek"
        # Focusing a control the peeked sheet cuts off opens the sheet.
        page.evaluate("() => selectSidebarTab('layers', { persist: false })")
        page.wait_for_timeout(400)
        assert sheet()["snap"] == "half"
        page.evaluate("() => setSheetSnap('peek')")
        page.wait_for_timeout(400)
        page.focus('#borough-filter [data-borough="Bronx"]')
        page.wait_for_timeout(400)
        assert sheet()["snap"] != "peek"
        # Touch targets: tabs, borough chips and the help button are at least 44px tall
        # (the handle's 24px row carries a 44px hit area via ::before).
        heights = page.evaluate(
            "() => ['#tab-now', '#borough-filter .borough-chip', '#search-input']"
            ".map((s) => document.querySelector(s).getBoundingClientRect().height)"
        )
        assert all(h >= 44 for h in heights), heights
        assert errors == [], errors


def test_phone_header_compresses_to_wordmark_dot_and_help(app: FastAPI) -> None:
    with open_page(app, viewport=(390, 844), mobile=True) as (page, _errors):
        assert not page.is_visible("#health-badge")
        assert not page.is_visible(".shortcuts-button-label")
        assert page.is_visible("#connection-badge")
        # The words remain for assistive tech.
        assert (page.text_content("#connection-badge") or "").strip() != ""


def test_desktop_has_no_sheet_handle(app: FastAPI) -> None:
    with open_page(app, viewport=(1440, 900)) as (page, _errors):
        assert not page.is_visible("#sheet-handle")
        assert (
            page.evaluate(
                "() => document.querySelector('main').style.getPropertyValue('--sheet-h')"
            )
            == ""
        )


def test_dragging_the_handle_snaps_to_the_nearest_height(app: FastAPI) -> None:
    with open_page(app, viewport=(390, 844)) as (page, errors):
        page.wait_for_timeout(400)
        box = page.locator("#sheet-handle").bounding_box()
        assert box is not None
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        # Slow drag (no flick) until the sheet is at the half snap's height.
        # The distance is computed from the layout (the header height belongs to another
        # lane and changed), instead of a fixed 200 px.
        distance = page.evaluate(
            "() => sheetHeightFor('half')"
            " - document.getElementById('panel').getBoundingClientRect().height"
        )
        page.mouse.move(x, y)
        page.mouse.down()
        steps = 20
        for step in range(1, steps + 1):
            page.mouse.move(x, y - step * distance / steps)
            page.wait_for_timeout(40)
        page.wait_for_timeout(120)  # let the pointer come to rest: not a flick
        page.mouse.up()
        page.wait_for_timeout(400)
        snap = page.evaluate("() => document.getElementById('panel').dataset.snap")
        assert snap == "half", snap
        assert page.evaluate(
            "() => !document.getElementById('panel').classList.contains('is-dragging')"
        )
        assert errors == [], errors
