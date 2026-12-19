"""Browser checks for the panels lane: line status board, train detail, insights card,
sparklines and the 311 row.

Alert records used for classification are trimmed copies of the live
`/api/mta_subway_alerts` response recorded on 2026-12-17 (ids, headers and active periods
verbatim). The `effect` variants below are derived from those records by setting the one
field the MTA leaves unset, exactly as lane B's tests derive error/stale envelopes.
Semantic answers are mocked in the contract shape (phase7-contract.md section 1) because
those endpoints belong to another lane; their content is never presented as real data.

The page runs as a harness: the real index.html minus the CDN, data-sync.js and app.js,
so no poll or stream tick changes the DOM behind the test.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi import FastAPI

from tests.dash.test_first_paint import BLOCKED_PATTERNS, launch_chromium, playwright_api, serve

pytestmark = pytest.mark.slow

HARNESS_PATH = "/__panels_harness"
STRIPPED_SCRIPTS = re.compile(
    r'<script defer src="(?:https://unpkg\.com/[^"]+|/js/data-sync\.js|/js/app\.js)"></script>'
)

# Trimmed from the live feed, 2026-12-17.
LIVE_ALERTS: list[dict[str, Any]] = [
    {
        "id": "lmm:alert:280921:26",
        "header": "Downtown [6] trains are running with delays after we conducted an "
        "investigation at 103 St.",
        "active_from": "2026-12-17T21:43:39Z",
        "active_until": "2026-12-17T22:00:00Z",
        "routes": ["6"],
        "effect": None,
    },
    {
        "id": "lmm:alert:280922:25",
        "header": "Downtown [A] trains are running on the local track from 168 St to 145 St."
        "\n\nExpect delays on downtown [C] train service.",
        "active_from": "2026-12-17T21:46:22Z",
        "active_until": None,
        "routes": ["A"],
        "effect": None,
    },
    {
        "id": "lmm:alert:280922:26",
        "header": "Downtown [A] trains are running on the local track from 168 St to 145 St."
        "\n\nExpect delays on downtown [C] train service.",
        "active_from": "2026-12-17T21:46:22Z",
        "active_until": None,
        "routes": ["C"],
        "effect": None,
    },
    {
        "id": "lmm:planned_work:36498",
        "header": "Overnight [3] is suspended",
        "active_from": "2026-12-17T04:45:00Z",
        "active_until": "2026-12-18T10:00:00Z",
        "routes": ["3"],
        "effect": None,
    },
    {
        "id": "lmm:planned_work:37113",
        "header": "Downtown [1] trains are stopping at 116 St-Columbia University, Cathedral "
        "Pkwy-110 St, and 103 St, but real-time arrival information may be unavailable",
        "active_from": "2026-12-19T05:01:00Z",
        "active_until": "2026-12-21T10:00:00Z",
        "routes": ["1"],
        "effect": None,
    },
]
# 2026-12-17 21:55 UTC, when the records above were fetched.
LIVE_NOW_MS = 1_797_544_500_000


def missing(reason: str, message: str) -> dict[str, Any]:
    return {
        "kind": "missing",
        "feed": "warehouse:metric_samples",
        "reason": reason,
        "message": message,
        "provenance": None,
    }


def answer(tool: str, sections: dict[str, Any], summary: list[str]) -> dict[str, Any]:
    return {
        "semantic_version": "1.0",
        "tool": tool,
        "asked_at": "2026-12-17T21:55:00+00:00",
        "scope": {},
        "summary": summary,
        "sections": sections,
        "provenance": [],
        "counts": {},
    }


def history_answer(points: list[tuple[str, float]]) -> dict[str, Any]:
    series = [{"ts": ts, "value": v, "n_samples": 12} for ts, v in points]
    return answer(
        "history_query",
        {
            "history": {
                "kind": "section",
                "provenance": [
                    {
                        "feed": "warehouse:metric_samples",
                        "status": "fresh",
                        "fetched_at": None,
                        "stale_after": None,
                        "record_count": len(points),
                    }
                ],
                "data": {
                    "metric": "subway.trains_active",
                    "scope_type": "city",
                    "scope_id": "nyc",
                    "unit": "trains",
                    "bucket": "hour",
                    "agg": "avg",
                    "window": {},
                    "series": series,
                    "row_count": len(series),
                    "truncated": False,
                },
                "notes": [],
            }
        },
        [],
    )


Router = Callable[[Any], None]


@contextmanager
def open_harness(
    app: FastAPI,
    *,
    unusual: Any = 404,
    history: Any = 404,
) -> Iterator[Any]:
    """`unusual` / `history`: an int is an HTTP status with no answer, else a JSON body."""
    api: Any = playwright_api()
    with serve(app) as base, api.sync_playwright() as pw:
        browser: Any = launch_chromium(pw)
        try:
            page = browser.new_page()
            for pattern in (*BLOCKED_PATTERNS, "**/api/stream**"):
                page.route(pattern, lambda route: route.abort())

            def fulfil(body: Any) -> Router:
                def handler(route: Any) -> None:
                    if isinstance(body, int):
                        route.fulfill(status=body, json={"detail": "Not Found"})
                    else:
                        route.fulfill(status=200, json=body)

                return handler

            page.route("**/api/semantic/is_it_unusual**", fulfil(unusual))
            page.route("**/api/semantic/history**", fulfil(history))
            index = page.request.get(base + "/").text()
            html = STRIPPED_SCRIPTS.sub("", index)
            page.route(
                "**" + HARNESS_PATH,
                lambda route: route.fulfill(status=200, content_type="text/html", body=html),
            )
            page.goto(base + HARNESS_PATH, wait_until="load")
            page.wait_for_function("() => typeof classifyAlert === 'function'")
            yield page
        finally:
            browser.close()


# --- Line status classification -------------------------------------------------------


def test_effect_is_null_upstream_so_text_kind_and_period_classify(app: FastAPI) -> None:
    with open_harness(app) as page:
        got = page.evaluate(
            """([records, now]) => records.map((r) => {
                 const c = classifyAlert(r, now);
                 return [r.id, c.status, c.upcoming, c.planned];
               })""",
            [LIVE_ALERTS, LIVE_NOW_MS],
        )
    assert got == [
        ["lmm:alert:280921:26", "delays", False, False],
        ["lmm:alert:280922:25", "delays", False, False],
        ["lmm:alert:280922:26", "delays", False, False],
        # planned work in effect stays "planned": its active periods are collapsed
        ["lmm:planned_work:36498", "planned", False, True],
        ["lmm:planned_work:37113", None, True, True],
    ]


def test_upstream_effect_wins_when_it_is_set(app: FastAPI) -> None:
    base = {k: v for k, v in LIVE_ALERTS[1].items()}
    variants = {
        "NO_SERVICE": "suspended",
        "SIGNIFICANT_DELAYS": "delays",
        "REDUCED_SERVICE": "delays",
        "DETOUR": "change",
        "MODIFIED_SERVICE": "change",
    }
    with open_harness(app) as page:
        for effect, expected in variants.items():
            status = page.evaluate(
                "([r, now]) => classifyAlert(r, now).status",
                [{**base, "effect": effect}, LIVE_NOW_MS],
            )
            assert status == expected, effect


def test_board_groups_worst_first_and_counts_planned(app: FastAPI) -> None:
    with open_harness(app) as page:
        board = page.evaluate(
            """([records, now]) => {
                 const b = lineStatusBoard(records, ["1", "2", "3", "6", "A", "C"], now);
                 return { groups: b.groups.map((g) => [g.status, g.routes]), counts: b.counts };
               }""",
            [LIVE_ALERTS, LIVE_NOW_MS],
        )
    assert board["groups"] == [
        ["delays", ["6", "A", "C"]],
        ["planned", ["3"]],
        # 1 has only upcoming planned work, 2 has nothing: both are good service now
        ["good", ["1", "2"]],
    ]
    assert board["counts"]["plannedAlerts"] == 2
    assert board["counts"]["delays"] == 3
    assert board["counts"]["inEffectAlerts"] == 4


def test_board_renders_from_the_api_and_line_click_highlights(app: FastAPI) -> None:
    with open_harness(app) as page:
        page.evaluate("async () => { buildAlertsSection(); await fetchAlerts(); }")
        page.wait_for_selector(".line-group", state="attached")
        assert page.locator('.line-group[data-line-status="delays"] [data-route="G"]').count()
        assert page.locator('.line-group[data-line-status="change"] [data-route="1"]').count()
        page.evaluate("() => selectRoute('G')")
        assert page.evaluate("() => highlightedRoute") == "G"
        list_text = page.text_content("#alerts-list") or ""
        assert "G delays" in list_text
        assert page.evaluate("() => window.linesNotGood") == 2


# --- Train detail ---------------------------------------------------------------------


def test_train_detail_is_readable(app: FastAPI) -> None:
    with open_harness(app) as page:
        page.evaluate(
            """async () => {
              const env = await (await fetch('/api/subway_arrivals')).json();
              subwayDetail(env.records.find((r) => r.trip_id === 't1'));
            }"""
        )
        page.wait_for_selector("#subway-stop-list:not([aria-busy])", state="attached")
        title = page.text_content("#detail-panel-title") or ""
        body = page.text_content("#detail-panel-body") or ""
        title_attr = page.get_attribute("#detail-panel-title [title]", "title")
    assert title.startswith("1 train · Northbound")
    assert "to Times Sq-42 St" in title  # the trip's own last stop
    assert not re.search(r"\bN\b", title)
    assert "t1" not in title and "t1" not in body
    assert title_attr == "trip t1"
    assert not re.search(r"\d{1,2}:\d{2}:\d{2}", body), body  # no seconds anywhere
    assert "Next stop" in body


# --- Insights card --------------------------------------------------------------------


def test_insights_endpoint_missing_is_shown_plainly(app: FastAPI) -> None:
    with open_harness(app) as page:
        page.wait_for_selector('#insights-meta[data-status="error"]', state="attached")
        text = page.text_content("#insights-body") or ""
    # Wording changed by the answer lane: the card is now the "Unusual vs baseline" answer.
    assert "Baseline check unavailable: HTTP 404" in text


def test_insights_insufficient_history_state(app: FastAPI) -> None:
    body = answer(
        "is_it_unusual",
        {
            "subway.trains_active@city:nyc": missing(
                "insufficient_history",
                "only 2 same-slot sample(s) in metric_samples; need at least 6 for a baseline",
            )
        },
        ["Cannot tell yet: no metric has a baseline."],
    )
    with open_harness(app, unusual=body) as page:
        page.wait_for_selector(".insights-state", state="attached")
        state = page.get_attribute(".insights-state", "data-kind")
        text = page.text_content("#insights-body") or ""
    assert state == "insufficient_history"
    # Wording changed by the answer lane: say exactly what is missing (needs N, has M),
    # parsed from the service's own Missing message, instead of a generic sentence.
    assert "Can't tell yet: no figure has a baseline." in text
    assert "needs 6 same-slot samples" in text
    assert "the most any figure has is 2" in text


def test_insights_no_store_state(app: FastAPI) -> None:
    body = answer(
        "is_it_unusual",
        {"subway.trains_active@city:nyc": missing("no_store", "the DuckDB store is not open")},
        ["No history store is open: reporting 1 current value(s) without comparison."],
    )
    with open_harness(app, unusual=body) as page:
        page.wait_for_selector(".insights-state", state="attached")
        assert page.get_attribute(".insights-state", "data-kind") == "no_store"


def test_insights_lists_unusual_comparisons(app: FastAPI) -> None:
    data = {
        "metric": "subway.trains_active",
        "scope_type": "city",
        "scope_id": "nyc",
        "unit": "trains",
        "ts": "2026-12-17T21:00:00+00:00",
        "value": 512,
        "n_observations": 12,
        "verdict": "below usual",
        "ratio_to_median": 0.83,
        "baseline": {
            "slot": "Thu 16:00 America/New_York",
            "median": 615,
            "p10": 590,
            "p90": 640,
            "n_samples": 8,
            "window_start": "2026-10-22T00:00:00+00:00",
            "window_end": "2026-12-17T21:00:00+00:00",
        },
    }
    section = {"kind": "section", "provenance": [], "data": data, "notes": []}
    body = answer(
        "is_it_unusual",
        {"subway.trains_active@city:nyc": section},
        [
            "subway.trains_active @ city:nyc: 512 trains, below usual (usual 590 to 640)",
            "1 of 1 comparison(s) are unusual; 0 lacked enough history.",
        ],
    )
    with open_harness(app, unusual=body) as page:
        page.wait_for_selector(".insight-item", state="attached")
        text = page.text_content("#insights-body") or ""
    assert "Trains running" in text and "Citywide" in text
    assert "usual 590\u2013640" in text
    assert "8 same-weekday samples" in text
    assert "1 of 1 comparison(s) are unusual" in text
    assert "subway.trains_active @ city:nyc" not in text  # restated line dropped


# --- Sparklines -----------------------------------------------------------------------


def spark_states(page: Any) -> list[list[Any]]:
    page.wait_for_function(
        "() => [...document.querySelectorAll('.now-spark')].every((n) => n.dataset.state)"
    )
    return page.evaluate(
        """() => [...document.querySelectorAll('.now-spark')].map(
             (n) => [n.dataset.state, n.querySelectorAll('svg').length])"""
    )


def test_no_sparkline_when_history_is_missing(app: FastAPI) -> None:
    body = answer("history_query", {"history": missing("insufficient_history", "no samples")}, [])
    with open_harness(app, history=body) as page:
        states = spark_states(page)
        texts = page.evaluate(
            "() => [...document.querySelectorAll('.now-spark')].map((n) => n.textContent)"
        )
    assert states and all(s == ["missing", 0] for s in states), states
    assert all("no history yet" in t for t in texts)


def test_no_sparkline_when_the_endpoint_is_absent(app: FastAPI) -> None:
    with open_harness(app, history=404) as page:
        states = spark_states(page)
    assert states and all(s == ["missing", 0] for s in states), states


def test_no_sparkline_from_a_single_point(app: FastAPI) -> None:
    body = history_answer([("2026-12-17T21:00:00+00:00", 600)])
    with open_harness(app, history=body) as page:
        states = spark_states(page)
    assert all(s == ["missing", 0] for s in states), states


def test_sparkline_drawn_from_real_points_with_gaps_broken(app: FastAPI) -> None:
    body = history_answer(
        [
            ("2026-12-17T17:00:00+00:00", 580),
            ("2026-12-17T18:00:00+00:00", 600),
            # 19:00 and 20:00 missing: the line must break, not interpolate
            ("2026-12-17T21:00:00+00:00", 610),
            ("2026-12-17T22:00:00+00:00", 620),
        ]
    )
    with open_harness(app, history=body) as page:
        states = spark_states(page)
        polylines = page.evaluate(
            "() => document.querySelector('#now-trains .now-spark').querySelectorAll('polyline').length"
        )
        title = page.get_attribute("#now-trains .now-spark", "title") or ""
    assert all(s == ["ok", 1] for s in states), states
    assert polylines == 2
    assert "580\u2013620" in title


# --- 311 row --------------------------------------------------------------------------


def test_311_row_uses_grid_info_when_published(app: FastAPI) -> None:
    with open_harness(app) as page:
        texts = page.evaluate(
            """() => {
              window.nyc311GridInfo = null;
              const before = nyc311RowText();
              window.nyc311GridInfo = { source: "grid", total: 20412, located: 19880, shown: 19880 };
              const grid = nyc311RowText();
              window.nyc311GridInfo = { source: "page", total: 20412, located: 950, shown: 950 };
              const page = nyc311RowText();
              return [before, grid, page];
            }"""
        )
    assert texts[0] is None
    assert texts[1] == "20,412 requests (all), clustered"
    assert texts[2] == "showing 950 of 20,412 requests, clustered"
