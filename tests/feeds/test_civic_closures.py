"""StreetClosuresAdapter: fixture replay, offline behaviour, and one live test.

Replay uses the real, trimmed `closures_page.json` (tests/fixtures/civic/RECORD.md).
No row in i6b5-j7bu lacked geometry on the recording date, so the no-geometry and
out-of-NYC paths use inline rows; they exercise logic and are not upstream fixtures.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from nyc_live.config import Settings
from nyc_live.contracts import ErrorKind, FeedName, FeedUnavailable
from nyc_live.feeds.events import (
    DATASET_STREET_CLOSURES,
    StreetClosuresAdapter,
    representative_point,
)
from nyc_live.feeds.socrata import soda_resource_url
from nyc_live.http import make_client

FIXTURE = Path(__file__).parent.parent / "fixtures" / "civic" / "closures_page.json"
NOW = datetime(2026, 12, 17, 19, 23, tzinfo=UTC)  # 14:23 EST


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    monkeypatch.setattr("nyc_live.feeds.socrata.now_utc", lambda: NOW)
    return NOW


async def _replay(settings: Settings, body: list[dict[str, Any]]):
    client = make_client(settings)
    adapter = StreetClosuresAdapter(client=client, settings=settings)
    adapter.backoff_s = 0.0
    async with client, respx.mock(assert_all_called=True) as mock:
        route = mock.get(soda_resource_url(settings, DATASET_STREET_CLOSURES)).mock(
            return_value=httpx.Response(200, json=body)
        )
        snap = await adapter.fetch()
    return adapter, snap, route


async def test_replay_window_where(settings: Settings, clock: datetime) -> None:
    _, snap, route = await _replay(settings, json.loads(FIXTURE.read_text()))
    params = route.calls.last.request.url.params
    assert params["$where"] == (
        "work_end_date >= '2026-12-17T00:00:00' AND work_start_date <= '2026-12-24T00:00:00'"
    )
    assert params["$order"] == "work_start_date, :id"
    assert snap.feed is FeedName.STREET_CLOSURES
    assert snap.stale_after - snap.fetched_at == timedelta(hours=6)


async def test_where_uses_the_nyc_calendar_day(settings: Settings) -> None:
    """01:30 UTC on Dec 18 is still Dec 17 in New York."""
    adapter = StreetClosuresAdapter(client=make_client(settings), settings=settings)
    where = adapter.where(datetime(2026, 12, 18, 1, 30, tzinfo=UTC))
    assert where.startswith("work_end_date >= '2026-12-17T00:00:00'")


async def test_replay_mapping_boroughs_dedupe_and_time(settings: Settings, clock: datetime) -> None:
    adapter, snap, _ = await _replay(settings, json.loads(FIXTURE.read_text()))
    assert len(snap.records) == 7  # 8 rows, one byte-identical duplicate collapsed
    assert adapter.duplicate_count == 1
    assert adapter.no_geometry_count == 0
    assert {r.borough for r in snap.records} == {
        "Brooklyn",
        "Manhattan",
        "Queens",
        "Staten Island",
        "Bronx",
    }
    tompkins = next(r for r in snap.records if r.id.startswith("3707cf52ae"))
    assert tompkins.borough == "Staten Island"
    assert tompkins.on_street == "TOMPKINS CIRCLE"
    assert tompkins.segment_id == "16274"
    # floating midnight in EST -> 05:00 UTC
    assert tompkins.work_starts == datetime(2026, 9, 18, 4, 0, tzinfo=UTC)  # EDT in September
    assert tompkins.work_ends == datetime(2026, 12, 17, 5, 0, tzinfo=UTC)


async def test_replay_geometry_flip_and_point_on_line(settings: Settings, clock: datetime) -> None:
    raw = json.loads(FIXTURE.read_text())
    _, snap, _ = await _replay(settings, raw)
    five = next(r for r in raw if r["uniqueid"].startswith("f3fe72afa0"))
    rec = next(r for r in snap.records if r.id == five["uniqueid"])
    upstream = five["the_geom"]["coordinates"][0]
    assert rec.lines == [[(lat, lon) for lon, lat in upstream]]
    # middle vertex (index 2 of 5) of the only line, flipped to (lat, lon)
    assert (rec.lat, rec.lon) == (upstream[2][1], upstream[2][0])
    for r in snap.records:
        assert (r.lat, r.lon) in {pt for line in r.lines for pt in line}  # ON the geometry
        assert 40.4 < r.lat < 41.0 and -74.3 < r.lon < -73.6


def test_representative_point_prefers_longest_line() -> None:
    short = [(40.70, -74.00), (40.7001, -74.00)]
    long_ = [(40.71, -73.99), (40.72, -73.99), (40.73, -73.99)]
    assert representative_point([short, long_]) == (40.72, -73.99)


def _row(uid: str, geom: Any, code: str = "M") -> dict[str, Any]:
    row: dict[str, Any] = {
        "uniqueid": uid,
        "borough_code": code,
        "work_start_date": "2026-12-10T00:00:00.000",
        "work_end_date": "2026-12-20T00:00:00.000",
    }
    if geom is not None:
        row["the_geom"] = geom
    return row


LINE = {"type": "MultiLineString", "coordinates": [[[-73.99, 40.75], [-73.98, 40.76]]]}


async def test_no_geometry_dropped_and_counted(settings: Settings, clock: datetime) -> None:
    rows = [
        _row("ok", LINE),
        _row("absent", None),
        _row("empty", {"type": "MultiLineString", "coordinates": []}),
        _row("empty-line", {"type": "MultiLineString", "coordinates": [[]]}),
        _row("wrong-type", {"type": "Point", "coordinates": [-73.99, 40.75]}),
        _row("far", {"type": "MultiLineString", "coordinates": [[[-73.75, 42.65], [-73.7, 42.6]]]}),
        _row("odd-code", LINE, code="Z"),
    ]
    adapter, snap, _ = await _replay(settings, rows)
    assert sorted(r.id for r in snap.records) == ["odd-code", "ok"]
    assert adapter.no_geometry_count == 3
    stats = adapter.last_map_stats
    assert stats is not None
    assert stats.unparseable == 1  # malformed geometry is a parse failure, not "no geometry"
    assert stats.outside_bbox_dropped == 1
    assert next(r for r in snap.records if r.id == "odd-code").borough is None  # not guessed


async def test_all_rows_without_geometry_fails_loud(settings: Settings, clock: datetime) -> None:
    client = make_client(settings)
    adapter = StreetClosuresAdapter(client=client, settings=settings)
    async with client, respx.mock() as mock:
        mock.get(soda_resource_url(settings, DATASET_STREET_CLOSURES)).mock(
            return_value=httpx.Response(200, json=[_row("a", None), _row("b", None)])
        )
        with pytest.raises(FeedUnavailable) as exc:
            await adapter.fetch()
    assert exc.value.kind is ErrorKind.UPSTREAM_PARSE
    assert adapter.no_geometry_count == 2


@pytest.mark.live
async def test_live_street_closures(settings: Settings) -> None:
    async with make_client(settings) as client:
        adapter = StreetClosuresAdapter(client=client, settings=settings)
        snap = await adapter.fetch()
    assert snap.feed is FeedName.STREET_CLOSURES
    assert len(snap.records) > 100
    today_start = snap.fetched_at - timedelta(days=1, hours=1)
    for r in snap.records:
        assert r.lines and all(len(line) >= 1 for line in r.lines)
        assert (r.lat, r.lon) in {pt for line in r.lines for pt in line}
        assert r.work_ends is None or r.work_ends >= today_start
        assert r.work_starts is None or r.work_starts <= snap.fetched_at + timedelta(days=8)
    assert {r.borough for r in snap.records} <= {
        "Manhattan",
        "Brooklyn",
        "Bronx",
        "Queens",
        "Staten Island",
    }
    assert adapter.last_map_stats is not None and adapter.last_map_stats.unparseable == 0
