"""CollisionsAdapter: fixture replay, offline behaviour, and one live test.

Replay tests load real, trimmed responses recorded 2026-12-17 (see
tests/fixtures/civic/RECORD.md). Behaviour tests that need a shape the live
dataset did not contain (garbage counts, a missing crash_time, an out-of-NYC
coordinate) build small inline rows; those are inputs to parsing logic, not
fixtures of upstream data.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from nyc_live.config import Settings
from nyc_live.contracts import Collision, ErrorKind, FeedName, FeedUnavailable
from nyc_live.feeds.collisions import (
    COLLISIONS_STALENESS_CEILING,
    DATASET_COLLISIONS,
    CollisionsAdapter,
    parse_crash_time,
)
from nyc_live.feeds.socrata import soda_resource_url
from nyc_live.http import make_client

FIXTURES = Path(__file__).parent.parent / "fixtures" / "civic"
RECORDED_AT = datetime(2026, 12, 17, 19, 23, tzinfo=UTC)  # 14:23 EST


def _load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    monkeypatch.setattr("nyc_live.feeds.socrata.now_utc", lambda: RECORDED_AT)
    return RECORDED_AT


def _responder(page: list[dict[str, Any]], newest: Any = None) -> tuple[list[httpx.Request], Any]:
    seen: list[httpx.Request] = []
    max_body = newest if newest is not None else _load("collisions_max.json")

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "max(crash_date)" in request.url.params.get("$select", ""):
            return httpx.Response(200, json=max_body)
        return httpx.Response(200, json=page)

    return seen, respond


async def _fetch(settings: Settings, page: list[dict[str, Any]], newest: Any = None):
    client = make_client(settings)
    adapter = CollisionsAdapter(client=client, settings=settings)
    adapter.backoff_s = 0.0
    seen, respond = _responder(page, newest)
    async with client, respx.mock(assert_all_called=True) as mock:
        mock.get(soda_resource_url(settings, DATASET_COLLISIONS)).mock(side_effect=respond)
        snap = await adapter.fetch()
    return adapter, snap, seen


def _by_id(records: list[Collision]) -> dict[str, Collision]:
    return {r.collision_id: r for r in records}


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------


async def test_replay_window_is_anchored_on_newest_published_date(
    settings: Settings, clock: datetime
) -> None:
    _, snap, seen = await _fetch(settings, _load("collisions_page.json"))
    assert len(seen) == 2
    assert seen[0].url.params["$select"] == "max(crash_date) AS newest_crash_date"
    page_params = seen[1].url.params
    # newest crash_date 2026-12-14 -> 7 calendar days inclusive -> from 2026-12-08,
    # NOT 2026-12-10 (7 days before the 2026-12-17 wall clock).
    assert page_params["$where"] == "crash_date >= '2026-12-08T00:00:00'"
    assert page_params["$order"] == "crash_date DESC, collision_id"
    assert "vehicle_type_code_3" in page_params["$select"]
    assert snap.feed is FeedName.COLLISIONS
    assert snap.stale_after - snap.fetched_at == timedelta(hours=1)


async def test_replay_timezone_and_upstream_generated_at(
    settings: Settings, clock: datetime
) -> None:
    _, snap, _ = await _fetch(settings, _load("collisions_page.json"))
    recs = _by_id(snap.records)
    # 2026-12-14 20:47 EST (UTC-5) -> 2026-12-15 01:47 UTC
    assert recs["0411c5a016794cd268182265e4d2cc79"].crashed_at == datetime(
        2026, 12, 15, 1, 47, tzinfo=UTC
    )
    assert snap.upstream_generated_at == datetime(2026, 12, 15, 1, 47, tzinfo=UTC)
    assert snap.records[0].collision_id == "0411c5a016794cd268182265e4d2cc79"  # newest first
    assert [r.crashed_at for r in snap.records] == sorted(
        (r.crashed_at for r in snap.records), reverse=True
    )


async def test_replay_coordinates_null_and_zero_placeholder_kept_unlocated(
    settings: Settings, clock: datetime
) -> None:
    adapter, snap, _ = await _fetch(settings, _load("collisions_page.json"))
    recs = _by_id(snap.records)
    assert len(snap.records) == 12  # nothing dropped: unlocated crashes are still crashes
    for cid in ("8d95a9b5f5c3f7707d369b23857ac7d2", "b29790357fc75be1188038031154b527"):  # 0,0
        assert (recs[cid].lat, recs[cid].lon) == (None, None)
    for cid in ("76fed54329ea2e1ad4427ce30c9181d8", "666b63cb27af2a4220c08219f9e08286"):  # absent
        assert (recs[cid].lat, recs[cid].lon) == (None, None)
    assert adapter.zero_placeholder_count == 2
    stats = adapter.last_map_stats
    assert stats is not None
    assert (stats.rows, stats.kept, stats.unparseable, stats.outside_bbox_dropped) == (
        12,
        12,
        0,
        0,
    )
    located = recs["0411c5a016794cd268182265e4d2cc79"]
    assert (located.lat, located.lon) == (40.629868, -73.94454)


async def test_replay_factors_and_vehicle_types(settings: Settings, clock: datetime) -> None:
    _, snap, _ = await _fetch(settings, _load("collisions_page.json"))
    recs = _by_id(snap.records)
    # "Does Not Apply" x2 -> nothing left
    assert recs["035e2bed7ea89e58691ef73c4310928b"].contributing_factors == []
    # "Does Not Apply" + real factor -> only the real one
    assert recs["00549bc7677b2a1a23e32bebf1ba067f"].contributing_factors == ["Passing Too Closely"]
    sedan3 = recs["3f7f96e7f046b3aa8afd6998b138e89e"]
    assert "4 dr sedan" in sedan3.vehicle_types  # from vehicle_type_code_3 (underscore)
    assert all(v.strip() for r in snap.records for v in r.vehicle_types)


async def test_replay_counts(settings: Settings, clock: datetime) -> None:
    _, snap, _ = await _fetch(settings, _load("collisions_page.json"))
    fatal = _by_id(snap.records)["868212af0434a739547e04923ebffc15"]
    assert fatal.persons_killed == 1


async def test_replay_unspecified_placeholder_dropped(settings: Settings, clock: datetime) -> None:
    """Real 2025 rows: 'Unspecified' was the placeholder before 'Does Not Apply'."""
    adapter = CollisionsAdapter(client=make_client(settings), settings=settings)
    recs = [adapter.parse_row(r) for r in _load("collisions_unspecified_2025.json")]
    assert recs[0].contributing_factors == ["Traffic Control Disregarded"]
    assert recs[1].contributing_factors == []
    assert recs[1].vehicle_types == ["Station Wagon/Sport Utility Vehicle", "Concrete Mixer"]


# ---------------------------------------------------------------------------
# behaviour (inline rows)
# ---------------------------------------------------------------------------


def _row(cid: str, **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "collision_id": cid,
        "crash_date": "2026-12-14T00:00:00.000",
        "crash_time": "9:05",
        "latitude": "40.7",
        "longitude": "-73.9",
        "number_of_persons_injured": "2",
    }
    base.update(over)
    return {k: v for k, v in base.items() if v is not None}


async def test_absent_counts_default_to_zero_garbage_counts_fail_the_row(
    settings: Settings, clock: datetime, caplog: pytest.LogCaptureFixture
) -> None:
    page = [
        _row("a"),
        _row("b", number_of_persons_killed="n/a"),
        _row("c", number_of_pedestrians_injured="-1"),
        _row("d", number_of_cyclist_injured=""),
    ]
    with caplog.at_level(logging.WARNING):
        adapter, snap, _ = await _fetch(settings, page)
    assert [r.collision_id for r in snap.records] == ["a"]
    a = snap.records[0]
    assert (a.persons_injured, a.persons_killed, a.motorists_killed) == (2, 0, 0)
    assert adapter.last_map_stats is not None
    assert adapter.last_map_stats.unparseable == 3
    assert "skipped 3 unparseable rows of 4" in caplog.text


async def test_missing_crash_time_is_not_invented(settings: Settings, clock: datetime) -> None:
    adapter, snap, _ = await _fetch(settings, [_row("ok"), _row("no-time", crash_time=None)])
    assert [r.collision_id for r in snap.records] == ["ok"]
    assert snap.records[0].crashed_at == datetime(2026, 12, 14, 14, 5, tzinfo=UTC)  # 9:05 EST
    assert adapter.last_map_stats is not None and adapter.last_map_stats.unparseable == 1


async def test_out_of_nyc_coordinate_drops_row_and_counts(
    settings: Settings, clock: datetime
) -> None:
    page = [_row("in"), _row("albany", latitude="42.65", longitude="-73.75")]
    adapter, snap, _ = await _fetch(settings, page)
    assert [r.collision_id for r in snap.records] == ["in"]
    assert adapter.last_map_stats is not None
    assert adapter.last_map_stats.outside_bbox_dropped == 1


async def test_stalled_upstream_fails_loud(settings: Settings, clock: datetime) -> None:
    stale_day = (RECORDED_AT - COLLISIONS_STALENESS_CEILING - timedelta(days=1)).date()
    newest = [{"newest_crash_date": f"{stale_day.isoformat()}T00:00:00.000"}]
    client = make_client(settings)
    adapter = CollisionsAdapter(client=client, settings=settings)
    async with client, respx.mock() as mock:
        route = mock.get(soda_resource_url(settings, DATASET_COLLISIONS)).mock(
            return_value=httpx.Response(200, json=newest)
        )
        with pytest.raises(FeedUnavailable) as exc:
            await adapter.fetch()
    assert exc.value.kind is ErrorKind.UPSTREAM_PARSE
    assert "stalled" in exc.value.message
    assert route.call_count == 1  # never fetched the stale window


@pytest.mark.parametrize("body", [[], [{}], [{"newest_crash_date": "garbage"}]])
async def test_bad_max_query_fails_loud(
    settings: Settings, clock: datetime, body: list[dict[str, Any]]
) -> None:
    client = make_client(settings)
    adapter = CollisionsAdapter(client=client, settings=settings)
    async with client, respx.mock() as mock:
        mock.get(soda_resource_url(settings, DATASET_COLLISIONS)).mock(
            return_value=httpx.Response(200, json=body)
        )
        with pytest.raises(FeedUnavailable) as exc:
            await adapter.fetch()
    assert exc.value.kind is ErrorKind.UPSTREAM_PARSE


def test_parse_crash_time() -> None:
    assert parse_crash_time("18:26").hour == 18
    assert parse_crash_time("0:05").minute == 5
    for bad in ("", "1826", "25:00", "12:5", None, 1826):
        with pytest.raises(ValueError):
            parse_crash_time(bad)


# ---------------------------------------------------------------------------
# live
# ---------------------------------------------------------------------------


@pytest.mark.live
async def test_live_collisions(settings: Settings) -> None:
    async with make_client(settings) as client:
        adapter = CollisionsAdapter(client=client, settings=settings)
        snap = await adapter.fetch()
    assert snap.feed is FeedName.COLLISIONS
    assert len(snap.records) > 500  # ~200 crashes/day over 7 days
    assert snap.upstream_generated_at is not None
    lag = snap.fetched_at - snap.upstream_generated_at
    assert timedelta(0) <= lag < COLLISIONS_STALENESS_CEILING + timedelta(days=1)
    oldest = min(r.crashed_at for r in snap.records)
    assert snap.upstream_generated_at - oldest < timedelta(days=8)
    assert sum(r.lat is not None for r in snap.records) > 0.9 * len(snap.records)
    assert len({r.collision_id for r in snap.records}) == len(snap.records)
    assert adapter.last_map_stats is not None
    assert adapter.last_map_stats.unparseable == 0
