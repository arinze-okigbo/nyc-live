"""backfill: offline replay of real Socrata aggregates (tests/fixtures/collect/RECORD.md).

Fixture window is [2026-03-03, 2026-03-10), which contains the 2026-03-08 DST change. Tests
labelled "synthetic" stub a response shape to exercise logic (clamping, failure); they do not
stand in for upstream data.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from nyc_collect import backfill as bf
from nyc_collect.backfill import BACKFILL_COLLECTOR, backfill, ny_midnight_utc
from nyc_live.config import Settings
from nyc_live.http import make_client
from nyc_live.services.semantic.metrics import BOROUGHS
from nyc_live.store import Store

FIX = Path(__file__).parent.parent / "fixtures" / "collect"
END = date(2026, 3, 10)
START = date(2026, 3, 3)
URL_311 = "https://data.cityofnewyork.us/resource/erm2-nwe9.json"
URL_COL = "https://data.cityofnewyork.us/resource/h9gi-nx95.json"


def _fx(name: str) -> str:
    return (FIX / name).read_text()


@pytest.fixture(autouse=True)
def _fast_limiter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bf, "MIN_INTERVAL", timedelta(0))


def _kind(params: httpx.QueryParams) -> str:
    sel = params["$select"]
    if sel.startswith("max("):
        return "newest"
    if sel.startswith("complaint_type"):
        return "types"
    if "complaint_type" in sel:
        return "category"
    return "daily"


def _router(
    mock: respx.MockRouter,
    calls: list[tuple[str, httpx.QueryParams, dict[str, str]]],
    *,
    fail: set[str] | None = None,
) -> None:
    """Dispatch by query shape to the recorded response; `fail` makes a URL return HTTP 400."""

    def make(url_name: str, files: dict[str, str]) -> Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            params = request.url.params
            kind = _kind(params)
            calls.append((url_name, params, dict(request.headers)))
            if url_name in (fail or set()):
                return httpx.Response(400, json={"message": "boom"})
            return httpx.Response(200, text=_fx(files[kind]))

        return handler

    mock.get(URL_311).mock(
        side_effect=make(
            "311",
            {
                "newest": "nyc311_newest.json",
                "daily": "nyc311_daily_borough.json",
                "types": "nyc311_types_top20.json",
                "category": "nyc311_daily_borough_category.json",
            },
        )
    )
    mock.get(URL_COL).mock(
        side_effect=make(
            "col", {"newest": "collisions_newest.json", "daily": "collisions_daily_borough.json"}
        )
    )


async def _run(
    settings: Settings, store: Store, *, weeks: int = 1, end: date | None = END
) -> tuple[bf.BackfillReport, list[tuple[str, httpx.QueryParams, dict[str, str]]]]:
    calls: list[tuple[str, httpx.QueryParams, dict[str, str]]] = []
    async with make_client(settings) as client:
        with respx.mock(assert_all_called=False) as mock:
            _router(mock, calls)
            report = await backfill(client, settings, store, weeks=weeks, end=end)
    return report, calls


def _expected(fixture: str, key: str = "n") -> dict[tuple[str, str | None], int]:
    out: dict[tuple[str, str | None], int] = {}
    for row in json.loads(_fx(fixture)):
        k = (row["day"][:10], row.get("borough"))
        out[k] = out.get(k, 0) + int(row[key])
    return out


def _city(store: Store, metric: str) -> dict[str, float]:
    rows = store.execute(
        "SELECT CAST(ts AT TIME ZONE 'America/New_York' AS DATE), value FROM metric_samples "
        "WHERE metric = ? AND scope_type = 'city'",
        [metric],
    )
    return {r[0].isoformat(): r[1] for r in rows}


async def test_city_is_sum_of_all_boroughs_including_null(settings: Settings, store: Store) -> None:
    report, _ = await _run(settings, store)
    assert report.failures == {}
    # collisions fixture has rows with no borough key; 311 has "Unspecified"
    assert any("borough" not in r for r in json.loads(_fx("collisions_daily_borough.json")))
    assert any(
        r.get("borough") == "Unspecified" for r in json.loads(_fx("nyc311_daily_borough.json"))
    )
    for metric, fixture, key in (
        ("nyc311.requests", "nyc311_daily_borough.json", "n"),
        ("collisions.crashes", "collisions_daily_borough.json", "n"),
        ("collisions.injured", "collisions_daily_borough.json", "injured"),
    ):
        per_day: dict[str, int] = {}
        for (day, _b), v in _expected(fixture, key).items():
            per_day[day] = per_day.get(day, 0) + v
        assert _city(store, metric) == {d: float(v) for d, v in per_day.items()}
        assert len(per_day) == 7

    # boroughs use only the five spellings, and are <= city
    scopes = {
        r[0]
        for r in store.execute(
            "SELECT DISTINCT scope_id FROM metric_samples WHERE scope_type='borough'"
        )
    }
    assert scopes == set(BOROUGHS)
    over = store.execute(
        "SELECT count(*) FROM metric_samples b JOIN metric_samples c ON c.metric=b.metric "
        "AND c.ts=b.ts AND c.scope_type='city' WHERE b.scope_type='borough' AND b.value > c.value"
    )
    assert over[0][0] == 0


async def test_row_fields(settings: Settings, store: Store) -> None:
    await _run(settings, store)
    exp = _expected("collisions_daily_borough.json", "injured")
    exp_n = _expected("collisions_daily_borough.json", "n")
    rows = store.execute(
        "SELECT value, n, borough, nta, source_feed, collector FROM metric_samples "
        "WHERE metric='collisions.injured' AND scope_type='borough' AND scope_id='QUEENS' "
        "AND CAST(ts AT TIME ZONE 'America/New_York' AS DATE) = DATE '2026-03-04'"
    )
    assert rows == [
        (
            float(exp[("2026-03-04", "QUEENS")]),
            exp_n[("2026-03-04", "QUEENS")],  # n is the crash count for injured
            "QUEENS",
            None,
            "collisions",
            BACKFILL_COLLECTOR,
        )
    ]
    feeds = {
        r[0]: r[1]
        for r in store.execute(
            "SELECT metric, any_value(source_feed) FROM metric_samples GROUP BY 1"
        )
    }
    assert feeds["nyc311.requests"] == "nyc_311"


async def test_ts_is_new_york_midnight_in_utc_across_dst(settings: Settings, store: Store) -> None:
    await _run(settings, store)
    got = {
        r[0].astimezone(UTC): None
        for r in store.execute(
            "SELECT DISTINCT ts FROM metric_samples WHERE metric='nyc311.requests'"
        )
    }
    assert sorted(got) == [
        datetime(2026, 3, 3, 5, tzinfo=UTC),
        datetime(2026, 3, 4, 5, tzinfo=UTC),
        datetime(2026, 3, 5, 5, tzinfo=UTC),
        datetime(2026, 3, 6, 5, tzinfo=UTC),
        datetime(2026, 3, 7, 5, tzinfo=UTC),
        datetime(2026, 3, 8, 5, tzinfo=UTC),  # still EST: midnight before the 02:00 jump
        datetime(2026, 3, 9, 4, tzinfo=UTC),  # EDT
    ]


def test_ny_midnight_conversion_both_dst_edges() -> None:
    assert ny_midnight_utc(date(2026, 11, 1)) == datetime(2026, 11, 1, 4, tzinfo=UTC)  # EDT
    assert ny_midnight_utc(date(2026, 11, 2)) == datetime(2026, 11, 2, 5, tzinfo=UTC)  # EST
    assert ny_midnight_utc(date(2026, 3, 9)) == datetime(2026, 3, 9, 4, tzinfo=UTC)
    assert ny_midnight_utc(date(2026, 12, 15)).tzinfo is not None


async def test_top_15_categories_and_scope_ids(settings: Settings, store: Store) -> None:
    _, calls = await _run(settings, store)
    cat_where = next(
        p["$where"] for name, p, _ in calls if name == "311" and _kind(p) == "category"
    )
    types = json.loads(_fx("nyc311_types_top20.json"))
    top = [
        r["complaint_type"]
        for r in sorted(types, key=lambda r: (-int(r["n"]), r["complaint_type"]))[:15]
    ]
    assert len(top) == 15
    assert cat_where.endswith("complaint_type in (" + ", ".join(f"'{t}'" for t in top) + ")")
    assert "'Noise - Commercial'" in cat_where
    assert [r["complaint_type"] for r in types if r["complaint_type"] not in top]

    rows = store.execute(
        "SELECT scope_id, borough, value, n FROM metric_samples "
        "WHERE metric='nyc311.requests' AND scope_type='borough_category'"
    )
    assert rows
    expected_rows = [
        r
        for r in json.loads(_fx("nyc311_daily_borough_category.json"))
        if r.get("borough") in BOROUGHS
    ]
    assert len(rows) == len(expected_rows)
    for scope_id, borough, value, n in rows:
        b, _, cat = scope_id.partition("|")
        assert b == borough
        assert b in BOROUGHS
        assert cat in top
        assert value == n
    r0 = expected_rows[0]
    assert (
        f"{r0['borough']}|{r0['complaint_type']}",
        r0["borough"],
        float(r0["n"]),
        int(r0["n"]),
    ) in rows


def test_window_is_complete_days_only() -> None:
    # 311 newest 2026-12-16T02:53 -> that day is partial, last complete day is 12-15, end exclusive 12-16
    assert bf._window(date(2026, 12, 16), 1, None) == (date(2026, 12, 9), date(2026, 12, 16))
    assert bf._window(date(2026, 12, 16), 10, None) == (date(2026, 10, 7), date(2026, 12, 16))
    # an explicit end beyond the cap is clamped; one before it is honoured
    assert bf._window(date(2026, 12, 16), 1, date(2027, 1, 1))[1] == date(2026, 12, 16)
    assert bf._window(date(2026, 12, 16), 1, date(2026, 12, 1))[1] == date(2026, 12, 1)


async def test_cutoff_never_includes_newest_day(settings: Settings, store: Store) -> None:
    """Synthetic: end far in the future is clamped to the upstream's newest day, per source."""
    calls: list[tuple[str, httpx.QueryParams, dict[str, str]]] = []
    async with make_client(settings) as client:
        with respx.mock(assert_all_called=False) as mock:
            _router(mock, calls)
            report = await backfill(client, settings, store, weeks=1, end=date(2027, 1, 1))
    where_311 = [p["$where"] for n, p, _ in calls if n == "311" and _kind(p) == "daily"]
    where_col = [p["$where"] for n, p, _ in calls if n == "col" and _kind(p) == "daily"]
    assert where_311 == [
        "created_date >= '2026-12-09T00:00:00' AND created_date < '2026-12-16T00:00:00'"
    ]
    assert where_col == [
        "crash_date >= '2026-12-07T00:00:00' AND crash_date < '2026-12-14T00:00:00'"
    ]
    # the stubbed responses are the March fixtures, so only check the queries, not the rows
    assert report.failures == {}


async def test_idempotent_rerun(settings: Settings, store: Store) -> None:
    first, _ = await _run(settings, store)
    snap1 = store.execute("SELECT * FROM metric_samples ORDER BY 1, 2, 3, 4")
    second, _ = await _run(settings, store)
    snap2 = store.execute("SELECT * FROM metric_samples ORDER BY 1, 2, 3, 4")
    assert snap1 == snap2
    assert first.metric_rows == second.metric_rows
    assert len(snap1) == sum(first.metric_rows.values())
    assert first.days == [START + timedelta(days=i) for i in range(7)]


async def test_one_source_failing_still_writes_the_other(settings: Settings, store: Store) -> None:
    calls: list[tuple[str, httpx.QueryParams, dict[str, str]]] = []
    async with make_client(settings) as client:
        with respx.mock(assert_all_called=False) as mock:
            _router(mock, calls, fail={"311"})
            report = await backfill(client, settings, store, weeks=1, end=END)
    assert set(report.failures) == {"nyc_311"}
    assert "400" in report.failures["nyc_311"]
    assert set(report.metric_rows) == {"collisions.crashes", "collisions.injured"}
    metrics = {r[0] for r in store.execute("SELECT DISTINCT metric FROM metric_samples")}
    assert metrics == {"collisions.crashes", "collisions.injured"}  # no zeros for 311

    store2 = Store(":memory:")
    async with make_client(settings) as client:
        with respx.mock(assert_all_called=False) as mock:
            _router(mock, [], fail={"col"})
            report2 = await backfill(client, settings, store2, weeks=1, end=END)
    assert set(report2.failures) == {"collisions"}
    assert set(report2.metric_rows) == {"nyc311.requests"}
    store2.close()


async def test_category_failure_keeps_totals(settings: Settings, store: Store) -> None:
    """Synthetic: the category query returns a malformed (non-array) body."""
    async with make_client(settings) as client:
        with respx.mock(assert_all_called=False) as mock:
            calls: list[tuple[str, httpx.QueryParams, dict[str, str]]] = []
            _router(mock, calls)

            def handler(request: httpx.Request) -> httpx.Response:
                kind = _kind(request.url.params)
                if kind == "category":
                    return httpx.Response(200, json={"error": True})
                files = {
                    "newest": "nyc311_newest.json",
                    "daily": "nyc311_daily_borough.json",
                    "types": "nyc311_types_top20.json",
                }
                return httpx.Response(200, text=_fx(files[kind]))

            mock.get(URL_311).mock(side_effect=handler)
            report = await backfill(client, settings, store, weeks=1, end=END)
    assert set(report.failures) == {"nyc_311.borough_category"}
    assert report.metric_rows["nyc311.requests"] == 7 * 6  # city + 5 boroughs per day
    assert "collisions.crashes" in report.metric_rows


async def test_empty_borough_on_a_day_with_data_is_a_real_zero(
    settings: Settings, store: Store
) -> None:
    """Synthetic: one day, only two boroughs present in the aggregate."""
    daily: Any = [
        {"day": "2026-03-03T00:00:00.000", "borough": "BRONX", "n": "5"},
        {"day": "2026-03-03T00:00:00.000", "n": "2"},
    ]
    async with make_client(settings) as client:
        with respx.mock(assert_all_called=False) as mock:
            mock.get(URL_COL).mock(return_value=httpx.Response(500))
            mock.get(URL_311).mock(
                side_effect=lambda r: httpx.Response(
                    200,
                    json=[{"newest": "2026-03-10T05:00:00.000"}]
                    if _kind(r.url.params) == "newest"
                    else daily
                    if _kind(r.url.params) == "daily"
                    else [{"complaint_type": "X", "n": "1"}]
                    if _kind(r.url.params) == "types"
                    else [],
                )
            )
            settings2 = settings.model_copy(update={"http_retries": 0})
            report = await backfill(client, settings2, store, weeks=1, end=date(2026, 3, 4))
    assert "collisions" in report.failures
    city = store.execute(
        "SELECT value, n FROM metric_samples WHERE metric='nyc311.requests' AND scope_type='city'"
    )
    assert city == [(7.0, 7)]
    zeros = store.execute(
        "SELECT count(*) FROM metric_samples WHERE scope_type='borough' AND value=0 AND n=0"
    )
    assert zeros[0][0] == 4


async def test_app_token_and_paging_and_politeness(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bf, "MIN_INTERVAL", timedelta(seconds=1))
    tokened = settings.model_copy(update={"socrata_app_token": "tok123"})
    calls: list[tuple[str, httpx.QueryParams, dict[str, str]]] = []
    stamps: list[float] = []
    async with make_client(tokened) as client:
        with respx.mock(assert_all_called=False) as mock:
            _router(mock, calls)
            orig = mock.routes
            for route in orig:
                inner = route.side_effect

                def wrap(req: httpx.Request, inner: Any = inner) -> httpx.Response:
                    stamps.append(time.monotonic())
                    return inner(req)

                route.side_effect = wrap
            await backfill(client, tokened, store, weeks=1, end=END)
    assert all(h.get("x-app-token") == "tok123" for _, _, h in calls)
    paged = [p for _, p, _ in calls if _kind(p) != "newest"]
    assert paged
    assert all(p["$limit"] == "50000" for p in paged)
    gaps = [b - a for a, b in pairwise(stamps)]
    assert gaps and min(gaps) >= 0.95
    assert bf.PAGE_SIZE == 50_000


async def test_paging_continues_while_page_is_full(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Synthetic: PAGE_SIZE shrunk to 2 so the recorded 42-row 311 aggregate needs paging."""
    monkeypatch.setattr(bf, "PAGE_SIZE", 2)
    rows = json.loads(_fx("nyc311_daily_borough.json"))
    seen_offsets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.params
        kind = _kind(p)
        if kind == "newest":
            return httpx.Response(200, text=_fx("nyc311_newest.json"))
        if kind == "daily":
            off = int(p["$offset"])
            seen_offsets.append(p["$offset"])
            return httpx.Response(200, json=rows[off : off + 2])
        if kind == "types":
            return httpx.Response(200, json=[{"complaint_type": "A", "n": "1"}])
        return httpx.Response(200, json=[])

    async with make_client(settings) as client:
        with respx.mock(assert_all_called=False) as mock:
            mock.get(URL_311).mock(side_effect=handler)
            mock.get(URL_COL).mock(return_value=httpx.Response(503))
            s = settings.model_copy(update={"http_retries": 0})
            report = await backfill(client, s, store, weeks=1, end=END)
    assert seen_offsets == [str(i) for i in range(0, len(rows) + 1, 2)]
    expected = sum(int(r["n"]) for r in rows)
    got = store.execute(
        "SELECT sum(value) FROM metric_samples WHERE metric='nyc311.requests' AND scope_type='city'"
    )
    assert got[0][0] == expected
    assert "collisions" in report.failures
