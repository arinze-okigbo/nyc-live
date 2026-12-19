"""Phase 7 map lane: legend, the 311 city grid, labelled controls, honest train dots.

Browser tests serve the real frontend against the synthetic fakes in conftest.py. The
`/api/nyc_311/grid` endpoint belongs to the api lane; until it lands these tests mock it
with `page.route`, using the contract §2 shape and cells binned from the app's own
`/api/nyc_311` records, so the numbers on screen are traceable to served records.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from typing import Any

import httpx
from fastapi import FastAPI

from nyc_dash import STATIC_DIR
from tests.dash.test_first_paint import launch_chromium, playwright_api, require_cdn, serve

JS = STATIC_DIR / "js"
LEGEND_JS = (JS / "legend.js").read_text()
MAP_LAYERS_JS = (JS / "map-layers.js").read_text()
DATA_SYNC_JS = (JS / "data-sync.js").read_text()

GRID_PATH = "/api/nyc_311/grid"


# --------------------------------------------------------------------------- no browser


def test_legend_is_wired_to_every_render_and_reads_the_map_constants() -> None:
    assert "function refreshLegend()" in LEGEND_JS
    assert 'if (typeof refreshLegend === "function") refreshLegend();' in MAP_LAYERS_JS
    # colours come from the constants the layers draw with, not new literals
    for name in ("STATUS_CRITICAL", "GRADE_B", "BIKE_HEX_RANGE", "ROUTE_COLORS"):
        assert name in LEGEND_JS, name


def test_train_dots_stay_at_the_next_stop() -> None:
    """subway_arrivals carries the next stop and its ETA only (no previous stop or
    departure time), so nothing may interpolate a position between stations."""
    assert "drawn at its next stop" in MAP_LAYERS_JS
    assert "estimated position between stops" not in MAP_LAYERS_JS


def test_grid_endpoint_is_feature_detected_not_probed() -> None:
    assert 'fetch("/openapi.json"' in DATA_SYNC_JS
    assert "GRID_311_PATH in doc.paths" in DATA_SYNC_JS


def test_recenter_control_uses_an_svg_icon_not_a_glyph() -> None:
    assert "⌖" not in MAP_LAYERS_JS
    assert 'controlButton("recenter"' in MAP_LAYERS_JS


# --------------------------------------------------------------------------- browser


def _bin(records: list[dict[str, Any]], zoom: int, borough: str | None) -> dict[str, Any]:
    """Contract §2 binning: 80 px screen cells at the integer zoom, centroid, top type."""
    scale = 512 * 2**zoom
    cells: dict[tuple[int, int], list[dict[str, Any]]] = {}
    total = located = 0
    for rec in records:
        if borough and str(rec.get("borough") or "").upper() != borough.upper():
            continue
        total += 1
        if rec.get("lat") is None or rec.get("lon") is None:
            continue
        located += 1
        sin = math.sin(math.radians(rec["lat"]))
        x = (rec["lon"] + 180) / 360 * scale
        y = (0.5 - math.log((1 + sin) / (1 - sin)) / (4 * math.pi)) * scale
        cells.setdefault((int(x // 80), int(y // 80)), []).append(rec)
    out = [
        {
            "lon": sum(r["lon"] for r in members) / len(members),
            "lat": sum(r["lat"] for r in members) / len(members),
            "count": len(members),
            "top_type": Counter(r["complaint_type"] for r in members).most_common(1)[0][0],
        }
        for members in cells.values()
    ]
    return {"total": total, "located": located, "cells": out}


def _mock_grid(page: Any, base: str) -> dict[str, Any]:
    env = httpx.get(f"{base}/api/nyc_311?limit=50000").json()
    seen: dict[str, Any] = {"calls": []}

    def openapi(route: Any) -> None:
        response = route.fetch()
        doc = response.json()
        doc["paths"][GRID_PATH] = {"get": {}}
        route.fulfill(response=response, body=json.dumps(doc))

    def grid(route: Any) -> None:
        url = httpx.URL(route.request.url)
        zoom = int(url.params["zoom"])
        borough = url.params.get("borough")
        seen["calls"].append((zoom, borough))
        binned = _bin(env["records"], zoom, borough)
        body = {
            "feed": "nyc_311",
            "status": env["status"],
            "fetched_at": env["fetched_at"],
            "stale_after": env["stale_after"],
            "upstream_generated_at": None,
            "error": env["error"],
            "zoom": zoom,
            "total_records": binned["total"],
            "located_records": binned["located"],
            "cells": binned["cells"],
        }
        route.fulfill(content_type="application/json", body=json.dumps(body))

    page.route("**/openapi.json", openapi)
    page.route(f"**{GRID_PATH}**", grid)
    seen["located"] = sum(1 for r in env["records"] if r.get("lat") is not None)
    return seen


def _boot(page: Any, base: str, hash_: str = "") -> list[str]:
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    page.goto(f"{base}/{hash_}", wait_until="load")
    page.wait_for_selector("#map.ready", timeout=15_000)
    page.wait_for_selector(
        '#pill-nyc_311:not([data-status="loading"])', state="attached", timeout=15_000
    )
    return errors


def _all_layers_on(page: Any) -> None:
    page.evaluate(
        "() => { for (const f of FEEDS) {"
        " const c = document.getElementById(`toggle-${f.key}`);"
        " if (!c.checked) c.click(); } }"
    )


def test_city_311_clusters_count_the_full_grid(app: FastAPI) -> None:
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            seen = _mock_grid(page, base)
            errors = _boot(page, base)
            page.evaluate(
                "() => document.getElementById('toggle-nyc_311').checked ||"
                " document.getElementById('toggle-nyc_311').click()"
            )
            page.wait_for_function(
                "() => window.nyc311GridInfo && window.nyc311GridInfo.source === 'grid'",
                timeout=10_000,
            )
            info = page.evaluate("() => window.nyc311GridInfo")
            assert info["clustered"] is True
            assert info["shown"] == info["located"] == seen["located"]
            assert seen["calls"] and seen["calls"][0][1] is None
            ids = page.evaluate("() => (overlay._props || overlay.props).layers.map((l) => l.id)")
            assert "nyc311-cluster" in ids
            # a borough change refetches with that borough
            page.evaluate("() => setSelectedBorough('Manhattan')")
            page.wait_for_function(
                "() => window.nyc311GridInfo.source === 'grid'"
                " && window.nyc311GridInfo.borough === 'Manhattan'",
                timeout=10_000,
            )
            assert any(b == "Manhattan" for _, b in seen["calls"])
            assert errors == [], errors
        finally:
            browser.close()


def test_without_the_grid_endpoint_311_falls_back_and_says_so(app: FastAPI) -> None:
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            grid_hits: list[str] = []
            page.on("request", lambda r: grid_hits.append(r.url) if GRID_PATH in r.url else None)

            def openapi_without_grid(route: Any) -> None:
                response = route.fetch()
                doc = response.json()
                doc["paths"].pop(GRID_PATH, None)  # a server without the api lane's route
                route.fulfill(response=response, body=json.dumps(doc))

            page.route("**/openapi.json", openapi_without_grid)
            errors = _boot(page, base)
            page.evaluate("() => document.getElementById('toggle-nyc_311').click()")
            page.wait_for_function(
                "() => window.nyc311GridInfo && window.nyc311GridInfo.problem",
                timeout=10_000,
            )
            info = page.evaluate("() => window.nyc311GridInfo")
            assert info["source"] == "page"
            assert GRID_PATH in info["problem"]
            assert grid_hits == []  # detected from OpenAPI, never probed into a 404
            assert errors == [], errors
        finally:
            browser.close()


def test_legend_follows_layers_and_tiers_and_collapses(app: FastAPI) -> None:
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.add_init_script("localStorage.clear()")
            errors = _boot(page, base)
            page.wait_for_selector("#map-legend:not([hidden]) .lg-row", timeout=10_000)
            names = page.eval_on_selector_all(
                "#map-legend .lg-name", "ns => ns.map(n => n.textContent)"
            )
            assert "Trains" in names and "Citi Bike" not in names
            _all_layers_on(page)
            page.wait_for_function(
                "() => [...document.querySelectorAll('#map-legend .lg-name')]"
                ".some((n) => n.textContent === 'Citi Bike')",
                timeout=5_000,
            )
            assert "City view" in page.text_content("#map-legend .lg-tier")
            # cameras/restaurants draw nothing at city zoom: footnote, not a row
            assert "Zoom in to see" in page.text_content("#map-legend .lg-foot")
            page.evaluate("() => map.jumpTo({zoom: 15.5})")
            page.wait_for_function(
                "() => document.querySelector('#map-legend .lg-tier').textContent === 'Street'",
                timeout=5_000,
            )
            assert page.locator("#map-legend .lg-disc").count() > 0
            page.click("#map-legend .lg-close")
            page.wait_for_selector("#map-legend.is-collapsed .lg-open", timeout=2_000)
            assert page.locator("#map-legend .lg-row").count() == 0
            page.click("#map-legend .lg-open")
            page.wait_for_selector("#map-legend .lg-row", timeout=2_000)
            assert errors == [], errors
        finally:
            browser.close()


def test_wheel_cycle_with_all_layers_and_the_grid_logs_no_errors(app: FastAPI) -> None:
    api = playwright_api()
    require_cdn()
    with serve(app) as base, api.sync_playwright() as pw:  # type: ignore[attr-defined]
        browser = launch_chromium(pw)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            _mock_grid(page, base)
            # Start at the old city-tier zoom via the deep-link hash: the page now opens
            # fitted to the five boroughs (zoom ~9.9 here), from which 25 wheel steps do
            # not reach the street tier this cycle is meant to cross.
            errors = _boot(page, base, "#11.20/40.74840/-73.98550")
            _all_layers_on(page)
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
            assert {"city", "neighbourhood", "street"} <= tiers, tiers
            assert errors == [], errors
        finally:
            browser.close()
