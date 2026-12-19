"""UI upgrade, Lane MAP: five-borough framing, shareable URL state, the detail drawer's
provenance footer, map symbology and the keyboard layer.

Browser tests serve the real frontend against the synthetic fakes in conftest.py (the
Citi Bike dock "s1" below is one of those fakes, not invented data).
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from nyc_dash import STATIC_DIR
from tests.dash.test_first_paint import launch_chromium, playwright_api, require_cdn, serve

JS = STATIC_DIR / "js"
APP_JS = (JS / "app.js").read_text()
MAP_LAYERS_JS = (JS / "map-layers.js").read_text()
DETAIL_JS = (JS / "detail-panel.js").read_text()
SEARCH_JS = (JS / "search.js").read_text()
DETAIL_CSS = (STATIC_DIR / "css" / "detail-panel.css").read_text()

# The five boroughs' land extent the page opens on (app.js NYC_BOUNDS).
NYC_WEST, NYC_SOUTH, NYC_EAST, NYC_NORTH = -74.26, 40.49, -73.70, 40.92


# --------------------------------------------------------------------------- no browser


def test_initial_view_fits_the_five_boroughs_and_the_hash_still_wins() -> None:
    assert "const NYC_BOUNDS = [" in APP_JS
    assert "[-74.26, 40.49]" in APP_JS and "[-73.7, 40.92]" in APP_JS
    # The hash is parsed first and the default fit only runs without one.
    init = APP_JS[APP_JS.index("function initMap() {") :]
    assert init.index("const initialView = parseHashView();") < init.index("if (!initialView) {")
    # Padding is measured at runtime from the sidebar / sheet, not hard-coded.
    assert 'const panel = el("panel");' in APP_JS
    assert "getBoundingClientRect()" in APP_JS
    # The home button and the H key use the same framing.
    assert "frameNyc({ animate: true })" in MAP_LAYERS_JS
    assert "h: recenterMap," in APP_JS


def test_url_state_uses_replace_state_and_keeps_tab_and_hash() -> None:
    assert "history.pushState(" not in APP_JS
    write = APP_JS[APP_JS.index("function writeUrlState() {") :]
    write = write[: write.index("\n}\n")]
    assert "new URL(location.href)" in write
    assert "url.hash" in write  # the map view is carried over untouched
    assert '"tab"' not in write  # layout.js's param is never touched here
    assert "history.replaceState(history.state" in write


def test_missing_style_images_are_supplied() -> None:
    assert 'map.on("styleimagemissing"' in APP_JS
    assert "map.addImage(ev.id, { width: 1, height: 1, data: new Uint8Array(4) });" in APP_JS


def test_route_colours_are_the_agency_gtfs_values_and_never_the_accent() -> None:
    # routes.txt route_color from the MTA's static GTFS, including the ids that used
    # to fall through to the amber accent.
    for route, rgb in {
        '"1":': "[216, 34, 51]",
        "A:": "[0, 98, 207]",
        "SI:": "[8, 23, 156]",
        "GS:": "[124, 133, 140]",
        '"7X":': "[154, 56, 161]",
    }.items():
        assert f"{route} {rgb}" in MAP_LAYERS_JS, route
    assert "const ROUTE_FALLBACK_COLOR = [244, 211, 94];" not in MAP_LAYERS_JS


def test_status_layers_use_shape_not_colour_alone() -> None:
    assert "function ringProps(" in MAP_LAYERS_JS
    for cue in (
        "status: (d) => !d.is_online,",
        "status: (d) => Boolean(d.is_upcoming),",
        "status: (d) => incidentColor(d.severity) === MUTED_INK,",
        "glyphText: (d) => (d.grade ===",
    ):
        assert cue in MAP_LAYERS_JS, cue


def test_unchanged_snapshots_keep_their_records_array_across_sse_ticks() -> None:
    assert "function stableEnvelope(key, envelope)" in MAP_LAYERS_JS
    assert "feed.build(stableEnvelope(feed.key, entry.envelope), zoom)" in MAP_LAYERS_JS
    # Per-request feeds are never reused.
    assert 'new Set(["subway_arrivals", "density"])' in MAP_LAYERS_JS


def test_detail_drawer_is_a_region_with_a_provenance_footer_and_no_emoji() -> None:
    assert 'panel.setAttribute("role", "region");' in DETAIL_JS
    assert 'id="detail-panel-provenance"' in DETAIL_JS
    for label in ('"Source"', '"Fetched"', '"Stale after"', '"Status"', "Published by agency at"):
        assert label in DETAIL_JS, label
    assert 'const LEDGER_URL = "/api/ledger";' in DETAIL_JS
    for emoji in ("\u26a0", "\U0001f4f7", "\u2705", "\U0001f687"):
        assert f'emptyStateHtml("{emoji}' not in DETAIL_JS
    # On a phone the drawer docks above the sheet and cannot overflow the viewport.
    assert "bottom: calc(var(--sheet-h, 220px) + 8px);" in DETAIL_CSS


def test_search_covers_lines_and_boroughs_with_freshness() -> None:
    assert "function searchLineResults(query)" in SEARCH_JS
    assert "function searchBoroughResults(query)" in SEARCH_JS
    assert "function searchFreshness(kind)" in SEARCH_JS
    assert "search-result-fresh" in SEARCH_JS


# --------------------------------------------------------------------------- browser


def _errors(page: Any) -> list[str]:
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    return errors


def test_initial_framing_is_within_nyc_and_writes_no_hash(app: FastAPI) -> None:
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = _errors(page)
            page.goto(base, wait_until="load")
            page.wait_for_selector("#map.ready", timeout=15_000)
            page.wait_for_timeout(1500)
            view = page.evaluate(
                "() => { const c = map.getCenter(); const b = map.getBounds();"
                " return { lon: c.lng, lat: c.lat, zoom: map.getZoom(),"
                " w: b.getWest(), s: b.getSouth(), e: b.getEast(), n: b.getNorth(),"
                " hash: location.hash }; }"
            )
            # The centre is inside the city's extent and the whole extent is on screen.
            assert NYC_WEST < view["lon"] < NYC_EAST, view
            assert NYC_SOUTH < view["lat"] < NYC_NORTH, view
            assert view["w"] <= NYC_WEST and view["e"] >= NYC_EAST, view
            assert view["s"] <= NYC_SOUTH and view["n"] >= NYC_NORTH, view
            # ...but not a regional view: the old default showed half of New Jersey.
            assert view["zoom"] > 9, view
            assert view["hash"] == "", view
            # A deep-link hash still takes precedence (a fresh page: a hash-only goto
            # would not reload the document).
            linked = browser.new_page(viewport={"width": 1440, "height": 900})
            linked.goto(f"{base}/#13.00/40.70000/-73.95000", wait_until="load")
            linked.wait_for_selector("#map.ready", timeout=15_000)
            linked.wait_for_timeout(1500)
            zoom = linked.evaluate("() => map.getZoom()")
            assert abs(zoom - 13) < 0.01, zoom
            assert errors == [], errors
        finally:
            browser.close()


def test_url_state_round_trip_restores_layers_and_selection(app: FastAPI) -> None:
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = _errors(page)
            page.goto(f"{base}/?tab=layers&layers=subway,citibike", wait_until="load")
            page.wait_for_selector(
                '#pill-citibike[data-status="fresh"]', state="attached", timeout=15_000
            )
            on = page.evaluate(
                "() => FEEDS.filter((f) => state.get(f.key).visible).map((f) => f.key)"
            )
            assert on == ["subway_arrivals", "citibike"], on
            # Open the fake dock through search, as a person would.
            page.fill("#search-input", "W 41 St")
            page.wait_for_selector("#search-results .search-result", timeout=5_000)
            page.press("#search-input", "Enter")
            page.wait_for_selector("#detail-panel.is-open", timeout=5_000)
            url = page.evaluate("() => location.href")
            assert "sel=citibike:s1" in url, url
            assert "tab=layers" in url, url
            assert "layers=subway,citibike" in url, url

            fresh = browser.new_page(viewport={"width": 1440, "height": 900})
            fresh_errors = _errors(fresh)
            fresh.goto(url, wait_until="load")
            fresh.wait_for_selector("#detail-panel.is-open", timeout=15_000)
            assert "W 41 St" in (fresh.text_content("#detail-panel-title") or "")
            on = fresh.evaluate(
                "() => FEEDS.filter((f) => state.get(f.key).visible).map((f) => f.key)"
            )
            assert on == ["subway_arrivals", "citibike"], on
            # Escape closes it and drops the selection from the URL, keeping the rest.
            fresh.keyboard.press("Escape")
            fresh.wait_for_function("() => !el('detail-panel').classList.contains('is-open')")
            after = fresh.evaluate("() => location.href")
            assert "sel=" not in after and "layers=subway,citibike" in after, after

            # A selection that no longer exists says so instead of failing silently.
            gone = browser.new_page(viewport={"width": 1440, "height": 900})
            gone.goto(f"{base}/?sel=citibike:no-such-dock", wait_until="load")
            gone.wait_for_selector("#map-note:not([hidden])", timeout=15_000)
            assert "Citi Bike" in (gone.text_content("#map-note") or "")
            assert errors == [] and fresh_errors == [], (errors, fresh_errors)
        finally:
            browser.close()


def test_detail_drawer_ends_with_a_provenance_footer(app: FastAPI) -> None:
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = _errors(page)
            page.goto(f"{base}/?sel=citibike:s1", wait_until="load")
            page.wait_for_selector("#detail-panel.is-open", timeout=15_000)
            assert page.get_attribute("#detail-panel", "role") == "region"
            assert page.get_attribute("#detail-panel", "aria-labelledby") == "detail-panel-title"
            page.wait_for_function(
                "() => { const n = el('detail-panel-provenance');"
                " return n && !/loading source/.test(n.textContent); }",
                timeout=10_000,
            )
            footer = page.inner_text("#detail-panel-provenance")
            for label in ("Source", "Fetched", "Stale after", "Status", "Published"):
                assert label in footer, footer
            assert "Live" in footer and " ET" in footer, footer
            assert page.locator("#detail-panel-provenance [data-status-glyph]").count() == 1
            assert errors == [], errors
        finally:
            browser.close()


def test_drawer_fits_a_390px_phone_above_the_sheet(app: FastAPI) -> None:
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
            page.goto(f"{base}/?sel=citibike:s1", wait_until="load")
            page.wait_for_selector("#detail-panel.is-open", timeout=15_000)
            page.wait_for_timeout(500)
            box = page.evaluate(
                "() => { const d = el('detail-panel').getBoundingClientRect();"
                " const s = el('panel').getBoundingClientRect();"
                " return { left: d.left, right: d.right, bottom: d.bottom, sheetTop: s.top,"
                " sw: document.documentElement.scrollWidth }; }"
            )
            assert box["left"] >= 0 and box["right"] <= 390, box
            assert box["bottom"] <= box["sheetTop"] + 1, box
            assert box["sw"] <= 390, box
        finally:
            browser.close()


def test_deck_wrapper_is_not_a_silent_tab_stop() -> None:
    app_js = (STATIC_DIR / "js" / "app.js").read_text()
    assert "function removeDeckTabStop()" in app_js
    assert 'wrapper.setAttribute("tabindex", "-1")' in app_js
    assert 'map.once("idle", removeDeckTabStop)' in app_js
