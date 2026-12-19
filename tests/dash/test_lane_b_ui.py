"""Browser checks for three dashboard UI bugs (detail panel, search, bus-route highlight).

Every record used here comes from the dashboard API served by the `app` fixture (the
synthetic test records in tests/dash/conftest.py); the tests only derive error /
stale / truncated envelope variants from them, never invent records of their own.

No CDN is needed: maplibre/deck.gl are blocked, which the page already handles (no map,
pills and sidebar still live). Two page modes:

* `harness`: the real index.html minus data-sync.js and app.js, so no poll or SSE tick
  can call refreshOpenDetailPanel behind the test's back. Used for the detail panel.
* `full`: the real page, every script, with the SSE stream blocked (polling fallback,
  first refresh 15 s out). Used where app.js's Escape handling has to be in the loop.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi import FastAPI

from tests.dash.test_first_paint import BLOCKED_PATTERNS, launch_chromium, playwright_api, serve

pytestmark = pytest.mark.slow

HARNESS_PATH = "/__lane_b_harness"
STRIPPED_SCRIPTS = re.compile(
    r'<script defer src="(?:https://unpkg\.com/[^"]+|/js/data-sync\.js|/js/app\.js)"></script>'
)


@contextmanager
def open_page(app: FastAPI, *, harness: bool) -> Iterator[Any]:
    api: Any = playwright_api()
    with serve(app) as base, api.sync_playwright() as pw:
        browser: Any = launch_chromium(pw)
        try:
            page = browser.new_page()
            for pattern in (*BLOCKED_PATTERNS, "**/api/stream**"):
                page.route(pattern, lambda route: route.abort())
            if harness:
                index = page.request.get(base + "/").text()
                html = STRIPPED_SCRIPTS.sub("", index)
                assert '<script defer src="/js/data-sync.js">' not in html
                assert '<script defer src="/js/app.js">' not in html
                page.route(
                    "**" + HARNESS_PATH,
                    lambda route: route.fulfill(status=200, content_type="text/html", body=html),
                )
                page.goto(base + HARNESS_PATH, wait_until="load")
                page.wait_for_function("() => typeof refreshOpenDetailPanel === 'function'")
            else:
                page.goto(base, wait_until="load")
                page.wait_for_selector(
                    '#pill-citibike[data-status="fresh"]', state="attached", timeout=15_000
                )
            yield page
        finally:
            browser.close()


def panel_text(page: Any) -> str:
    return page.text_content("#detail-panel-body") or ""


# --- Bug 1: detail panel ------------------------------------------------------------

OPEN_BIKE_PANEL = """async () => {
  const env = await (await fetch('/api/citibike')).json();
  window.__env = env;
  const rec = env.records.find((r) => r.station_id === 's1');
  bikeDetail(rec);
  return env;
}"""

REFRESH_WITH = """(variant) => {
  const env = structuredClone(window.__env);
  if (variant === 'error') {
    Object.assign(env, {status: 'error', fetched_at: null, stale_after: null, records: [],
      error: {kind: 'http', message: 'HTTP 503 from upstream'}});
  } else if (variant === 'truncated') {
    env.records = env.records.filter((r) => r.station_id !== 's1');
    env.truncated = true;
  } else if (variant === 'stale-missing') {
    env.records = env.records.filter((r) => r.station_id !== 's1');
    env.total_before_filter = env.records.length;
    env.status = 'stale';
  } else if (variant === 'fresh-missing') {
    env.records = env.records.filter((r) => r.station_id !== 's1');
    env.total_before_filter = env.records.length;
    env.truncated = false;
  }
  refreshOpenDetailPanel('citibike', env);
}"""


def test_detail_panel_errored_envelope_is_not_reported_as_gone_and_recovers(
    app: FastAPI,
) -> None:
    with open_page(app, harness=True) as page:
        env = page.evaluate(OPEN_BIKE_PANEL)
        assert env["status"] == "fresh", env
        assert "Bikes" in panel_text(page)

        page.evaluate(REFRESH_WITH, "error")
        text = panel_text(page)
        assert "no longer" not in text
        assert "unavailable" in text and "HTTP 503 from upstream" in text

        page.evaluate(REFRESH_WITH, "good")
        text = panel_text(page)
        assert "Bikes" in text and "unavailable" not in text


def test_detail_panel_truncated_or_stale_envelope_is_partial_not_gone(app: FastAPI) -> None:
    with open_page(app, harness=True) as page:
        page.evaluate(OPEN_BIKE_PANEL)
        for variant in ("truncated", "stale-missing"):
            page.evaluate(REFRESH_WITH, variant)
            text = panel_text(page)
            assert "no longer" not in text, variant
            assert "Not in the current feed page" in text, variant
            page.evaluate(REFRESH_WITH, "good")
            assert "Bikes" in panel_text(page), variant


def test_detail_panel_fresh_complete_absence_says_gone_and_does_not_latch(app: FastAPI) -> None:
    with open_page(app, harness=True) as page:
        page.evaluate(OPEN_BIKE_PANEL)
        page.evaluate(REFRESH_WITH, "fresh-missing")
        assert "no longer reporting" in panel_text(page)
        # the station comes back (it was briefly out of the feed): the panel follows it
        page.evaluate(REFRESH_WITH, "good")
        text = panel_text(page)
        assert "Bikes" in text and "no longer" not in text


def test_detail_panel_update_path_builder_recovers_too(app: FastAPI) -> None:
    """cameraDetail returns {cleanup, update}; recovery must rebuild, not call update."""
    with open_page(app, harness=True) as page:
        page.evaluate(
            """async () => {
              const env = await (await fetch('/api/dot_cameras')).json();
              window.__cam = env;
              cameraDetail(env.records.find((r) => r.is_online));
            }"""
        )
        before = panel_text(page)
        page.evaluate(
            """() => refreshOpenDetailPanel('dot_cameras', {...window.__cam, status: 'error',
                 records: [], error: {kind: 'timeout', message: 'timed out'}})"""
        )
        assert "feed is unavailable" in panel_text(page)
        page.evaluate("() => refreshOpenDetailPanel('dot_cameras', window.__cam)")
        after = panel_text(page)
        assert "feed is unavailable" not in after
        reason = page.evaluate(
            "() => document.getElementById('detail-panel-body').dataset.missingReason ?? null"
        )
        assert reason is None
        assert after.split()[:3] == before.split()[:3]


# --- Bug 2: search disarms on click-away ----------------------------------------------


def type_query(page: Any, text: str) -> None:
    page.fill("#search-input", text)
    page.wait_for_selector("#search-results:not([hidden]) .search-result")


def detail_open(page: Any) -> bool:
    return page.evaluate("() => !document.getElementById('detail-panel').hidden")


def test_search_click_away_then_click_back_never_enters_an_unseen_result(app: FastAPI) -> None:
    with open_page(app, harness=False) as page:
        type_query(page, "st")
        # click away (the header wordmark: the open results list overlays the sidebar
        # headings below the search box, so a sidebar heading is no longer clear of it)
        page.click("#topbar h1")  # the list hides
        assert page.is_hidden("#search-results")
        assert page.evaluate("() => currentSearchResults.length") == 0
        # The original repro: click back into the box (no input event) and press Enter.
        page.click("#search-input")
        visible = page.is_visible("#search-results")
        page.keyboard.press("Enter")
        # Either the list was re-shown (so Enter acted on a visible row) or nothing opened.
        assert visible or not detail_open(page)
        assert visible, "focusing a box with text should show its results again"


def test_search_enter_is_inert_while_results_are_hidden(app: FastAPI) -> None:
    with open_page(app, harness=False) as page:
        type_query(page, "st")
        page.click("#topbar h1")
        # Enter delivered to the input with the list hidden (no focus event to re-show it)
        page.dispatch_event("#search-input", "keydown", {"key": "Enter", "bubbles": True})
        assert not detail_open(page)


def test_search_tab_out_disarms(app: FastAPI) -> None:
    with open_page(app, harness=False) as page:
        type_query(page, "st")
        page.keyboard.press("ArrowDown")
        assert page.evaluate("() => highlightedResultIndex") == 0
        page.keyboard.press("Tab")
        assert page.is_hidden("#search-results")
        assert page.evaluate("() => [currentSearchResults.length, highlightedResultIndex]") == [
            0,
            -1,
        ]


def test_search_click_on_a_result_still_selects_it(app: FastAPI) -> None:
    with open_page(app, harness=False) as page:
        type_query(page, "41 st")
        page.click("#search-results .search-result")
        page.wait_for_selector("#detail-panel:not([hidden])")
        assert "W 41 St" in (page.text_content("#detail-panel-title") or "")


# --- Bug 3: bus-route highlight indicator ---------------------------------------------


def test_bus_route_highlight_has_indicator_and_clear_control(app: FastAPI) -> None:
    with open_page(app, harness=False) as page:
        assert page.is_hidden("#bus-route-filter")
        page.evaluate("() => selectBusRouteResult({kind: 'bus_route', route: 'M15'})")
        assert page.is_visible("#bus-route-filter")
        assert page.text_content("#bus-route-filter-label") == "M15"
        page.click("#bus-route-filter-clear")
        assert page.evaluate("() => highlightedBusRoute") is None
        assert page.is_hidden("#bus-route-filter")


def test_bus_route_escape_clears_but_detail_panel_closes_first(app: FastAPI) -> None:
    with open_page(app, harness=False) as page:
        page.evaluate("() => selectBusRouteResult({kind: 'bus_route', route: 'M15'})")
        type_query(page, "41 st")
        page.click("#search-results .search-result")
        page.wait_for_selector("#detail-panel.is-open")
        page.keyboard.press("Escape")  # closes the panel only
        assert page.evaluate("() => highlightedBusRoute") == "M15"
        page.wait_for_selector("#detail-panel", state="hidden")
        page.keyboard.press("Escape")  # nothing above it now: clears the highlight
        assert page.evaluate("() => highlightedBusRoute") is None
        assert page.is_hidden("#bus-route-filter")


def test_bus_route_escape_in_search_box_clears_text_before_highlight(app: FastAPI) -> None:
    with open_page(app, harness=False) as page:
        page.evaluate("() => selectBusRouteResult({kind: 'bus_route', route: 'M15'})")
        type_query(page, "st")
        page.keyboard.press("Escape")
        assert page.input_value("#search-input") == ""
        assert page.evaluate("() => highlightedBusRoute") == "M15"
        page.keyboard.press("Escape")
        assert page.evaluate("() => highlightedBusRoute") is None


# --- Bug 4: subway trip cache refreshes ---------------------------------------------


def count_trip_fetches(page: Any) -> list[str]:
    seen: list[str] = []
    page.on("request", lambda r: seen.append(r.url) if "/api/mta_subway?" in r.url else None)
    return seen


def test_subway_trip_cache_shares_inflight_and_refetches_when_stale(app: FastAPI) -> None:
    with open_page(app, harness=True) as page:
        seen = count_trip_fetches(page)
        trip_ids = page.evaluate(
            """async () => {
              const env = await (await fetch('/api/mta_subway?limit=5000')).json();
              return env.records.map((t) => t.trip_id);
            }"""
        )
        seen.clear()
        assert trip_ids
        # two concurrent callers share one request
        found = page.evaluate(
            """async (ids) => {
              const [a, b] = await Promise.all([loadSubwayTrip(ids[0]), loadSubwayTrip(ids[0])]);
              return [a.trip && a.trip.trip_id, b.trip && b.trip.trip_id, a.conclusive];
            }""",
            trip_ids,
        )
        assert found == [trip_ids[0], trip_ids[0], True]
        assert len(seen) == 1
        # a fresh cache is reused
        page.evaluate("(ids) => loadSubwayTrip(ids[0])", trip_ids)
        assert len(seen) == 1
        # past stale_after: rebuilt, and the map is replaced rather than grown
        page.evaluate(
            """async (ids) => {
              const before = subwayTripsCache.byTripId;
              subwayTripsCache.staleAtMs = 0;
              await loadSubwayTrip(ids[0]);
              window.__replaced = subwayTripsCache.byTripId !== before;
            }""",
            trip_ids,
        )
        assert len(seen) == 2
        assert page.evaluate("() => window.__replaced") is True
        assert seen[-1].endswith("/api/mta_subway?limit=5000")


def test_subway_trip_cache_refetches_on_miss_only_after_min_age(app: FastAPI) -> None:
    with open_page(app, harness=True) as page:
        seen = count_trip_fetches(page)
        result = page.evaluate("() => loadSubwayTrip('not-a-real-trip-id')")
        assert result == {"trip": None, "conclusive": True}
        assert len(seen) == 1
        page.evaluate("() => loadSubwayTrip('not-a-real-trip-id')")  # map < 5 s old
        assert len(seen) == 1
        page.evaluate(
            """async () => {
              subwayTripsCache.fetchedAtMs -= SUBWAY_TRIPS_MIN_AGE_MS;
              await loadSubwayTrip('not-a-real-trip-id');
            }"""
        )
        assert len(seen) == 2


def test_subway_trip_feed_error_is_not_cached_as_an_empty_map(app: FastAPI) -> None:
    with open_page(app, harness=True) as page:
        real = page.evaluate("async () => (await fetch('/api/mta_subway?limit=5000')).json()")
        errored = {
            **real,
            "status": "error",
            "records": [],
            "error": {"kind": "http", "message": "HTTP 503 from upstream"},
        }
        page.route(
            "**/api/mta_subway?limit=5000",
            lambda route: route.fulfill(json=errored),
        )
        message = page.evaluate(
            """async (tid) => {
              try { await loadSubwayTrip(tid); return 'resolved'; }
              catch (err) { return err.message; }
            }""",
            real["records"][0]["trip_id"],
        )
        assert message == "HTTP 503 from upstream"
        assert page.evaluate("() => subwayTripsCache") is None
        page.unroute("**/api/mta_subway?limit=5000")
        ok = page.evaluate(
            "async (tid) => (await loadSubwayTrip(tid)).trip !== null",
            real["records"][0]["trip_id"],
        )
        assert ok


def test_subway_panel_stop_list_rerenders_after_cache_goes_stale(app: FastAPI) -> None:
    with open_page(app, harness=True) as page:
        seen = count_trip_fetches(page)
        page.evaluate(
            """async () => {
              const env = await (await fetch('/api/subway_arrivals')).json();
              window.__arrivals = env;
              subwayDetail(env.records[0]);
            }"""
        )
        page.wait_for_selector("#subway-stop-list:not([aria-busy])")
        assert len(seen) == 1
        page.evaluate("() => refreshOpenDetailPanel('subway_arrivals', window.__arrivals)")
        assert len(seen) == 1  # cache still fresh: summary-only update
        page.evaluate(
            """() => { subwayTripsCache.staleAtMs = 0;
                       document.getElementById('subway-stop-list').dataset.marker = 'old'; }"""
        )
        page.evaluate("() => refreshOpenDetailPanel('subway_arrivals', window.__arrivals)")
        page.wait_for_function("() => subwayTripsCache && subwayTripsCache.staleAtMs > Date.now()")
        assert len(seen) == 2
        # the same list node is re-rendered in place (no skeleton, no panel rebuild)
        assert (
            page.evaluate("() => document.getElementById('subway-stop-list').dataset.marker")
            == "old"
        )
