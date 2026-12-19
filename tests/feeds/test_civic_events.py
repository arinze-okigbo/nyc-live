"""PermittedEventsAdapter: fixture replay, offline behaviour, and one live test.

Replay uses the real, trimmed `events_page.json` (tests/fixtures/civic/RECORD.md).
Inline rows exercise parsing and paging logic only; they are not upstream fixtures.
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
from nyc_live.contracts import ErrorKind, FeedName, FeedUnavailable
from nyc_live.feeds.events import DATASET_PERMITTED_EVENTS, PermittedEventsAdapter
from nyc_live.feeds.socrata import soda_resource_url
from nyc_live.http import make_client

FIXTURE = Path(__file__).parent.parent / "fixtures" / "civic" / "events_page.json"
NOW = datetime(2026, 12, 17, 19, 0, tzinfo=UTC)  # 14:00 EST


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    monkeypatch.setattr("nyc_live.feeds.socrata.now_utc", lambda: NOW)
    return NOW


def _adapter(settings: Settings) -> tuple[PermittedEventsAdapter, httpx.AsyncClient]:
    client = make_client(settings)
    adapter = PermittedEventsAdapter(client=client, settings=settings)
    adapter.backoff_s = 0.0
    return adapter, client


async def _replay(settings: Settings, body: list[dict[str, Any]]):
    adapter, client = _adapter(settings)
    async with client, respx.mock(assert_all_called=True) as mock:
        route = mock.get(soda_resource_url(settings, DATASET_PERMITTED_EVENTS)).mock(
            return_value=httpx.Response(200, json=body)
        )
        snap = await adapter.fetch()
    return adapter, snap, route


async def test_replay_window_where_and_order(settings: Settings, clock: datetime) -> None:
    _, snap, route = await _replay(settings, json.loads(FIXTURE.read_text()))
    params = route.calls.last.request.url.params
    # now 14:00 EST: ended after 08:00 today, starting before 14:00 a week out (NYC local)
    assert params["$where"] == (
        "end_date_time >= '2026-12-17T08:00:00' AND start_date_time <= '2026-12-24T14:00:00'"
    )
    assert params["$order"] == "start_date_time, event_id, :id"
    assert params["$limit"] == "20000"
    assert snap.feed is FeedName.PERMITTED_EVENTS
    assert snap.upstream_generated_at is None  # SoDA publishes no as-of time for rows
    assert snap.stale_after - snap.fetched_at == timedelta(hours=1)


async def test_replay_mapping(settings: Settings, clock: datetime) -> None:
    _, snap, _ = await _replay(settings, json.loads(FIXTURE.read_text()))
    assert len(snap.records) == 8
    assert all(r.lat is None and r.lon is None for r in snap.records)  # no coords upstream
    by_key = {(r.event_id, r.starts_at): r for r in snap.records}
    assert len(by_key) == 8

    plaza = next(r for r in snap.records if r.event_id == "984738")
    assert plaza.street_closure_type == "Curb Lane Only"
    assert plaza.community_boards == ["2", "4"]
    assert plaza.police_precincts == ["10", "6"]
    assert plaza.borough == "Manhattan"
    assert plaza.agency == "Street Activity Permit Office"
    # 2026-11-12 06:00 EST -> 11:00 UTC; 2027-01-24 16:00 EST -> 21:00 UTC
    assert plaza.starts_at == datetime(2026, 11, 12, 11, 0, tzinfo=UTC)
    assert plaza.ends_at == datetime(2027, 1, 24, 21, 0, tzinfo=UTC)

    first = next(r for r in snap.records if r.event_id == "796129")
    assert first.street_closure_type is None  # 'N/A'
    assert first.community_boards == ["06"]  # upstream spelling kept, not re-padded
    # 2024-06-30 08:00 EDT (UTC-4) -> 12:00 UTC: DST handled
    assert first.starts_at == datetime(2024, 6, 30, 12, 0, tzinfo=UTC)

    na = next(r for r in snap.records if r.event_id == "993230")
    assert (na.community_boards, na.police_precincts, na.street_closure_type) == ([], [], None)


async def test_replay_recurring_permit_keeps_every_occurrence(
    settings: Settings, clock: datetime
) -> None:
    _, snap, _ = await _replay(settings, json.loads(FIXTURE.read_text()))
    market = sorted((r for r in snap.records if r.event_id == "887399"), key=lambda r: r.starts_at)
    assert [r.starts_at for r in market] == [
        datetime(2026, 12, 17, 5, 0, tzinfo=UTC),
        datetime(2026, 12, 22, 5, 0, tzinfo=UTC),
        datetime(2026, 12, 24, 5, 0, tzinfo=UTC),
    ]


async def test_absent_and_empty_fields(settings: Settings, clock: datetime) -> None:
    rows = [
        {"event_id": "1", "event_name": "Minimal", "start_date_time": "2026-12-18T10:00:00.000"},
        {
            "event_id": "2",
            "event_name": "Blanks",
            "start_date_time": "2026-12-18T10:00:00.000",
            "end_date_time": "",
            "event_location": "  ",
            "community_board": ",",
            "street_closure_type": "n/a",
        },
        {"event_id": "3", "start_date_time": "2026-12-18T10:00:00.000"},  # no name -> bad
        {"event_id": "4", "event_name": "Bad time", "start_date_time": "tomorrow"},  # bad
    ]
    adapter, snap, _ = await _replay(settings, rows)
    assert [r.event_id for r in snap.records] == ["1", "2"]
    for r in snap.records:
        assert r.ends_at is None and r.location is None and r.street_closure_type is None
        assert r.community_boards == [] and r.police_precincts == []
    assert adapter.last_map_stats is not None and adapter.last_map_stats.unparseable == 2


async def test_pages_until_short_page(settings: Settings, clock: datetime) -> None:
    adapter, client = _adapter(settings)
    adapter.page_size = 2
    row = {"event_id": "1", "event_name": "x", "start_date_time": "2026-12-18T10:00:00.000"}
    pages = [[row, {**row, "event_id": "2"}], [{**row, "event_id": "3"}]]
    async with client, respx.mock() as mock:
        route = mock.get(soda_resource_url(settings, DATASET_PERMITTED_EVENTS)).mock(
            side_effect=[httpx.Response(200, json=p) for p in pages]
        )
        snap = await adapter.fetch()
    assert [c.request.url.params["$offset"] for c in route.calls] == ["0", "2"]
    assert len(snap.records) == 3


async def test_paging_cap_is_reported_as_truncation(
    settings: Settings, clock: datetime, caplog: pytest.LogCaptureFixture
) -> None:
    assert PermittedEventsAdapter.paging_cap_is_truncation is True
    adapter, client = _adapter(settings)
    adapter.page_size = 1
    adapter.max_pages = 2
    row = {"event_id": "1", "event_name": "x", "start_date_time": "2026-12-18T10:00:00.000"}
    with caplog.at_level(logging.WARNING):
        async with client, respx.mock() as mock:
            mock.get(soda_resource_url(settings, DATASET_PERMITTED_EVENTS)).mock(
                return_value=httpx.Response(200, json=[row])
            )
            await adapter.fetch()
    assert "stopped paging tvpp-9vvx after 2 pages" in caplog.text


async def test_empty_window_fails_loud(settings: Settings, clock: datetime) -> None:
    adapter, client = _adapter(settings)
    async with client, respx.mock() as mock:
        mock.get(soda_resource_url(settings, DATASET_PERMITTED_EVENTS)).mock(
            return_value=httpx.Response(200, json=[])
        )
        with pytest.raises(FeedUnavailable) as exc:
            await adapter.fetch()
    assert exc.value.kind is ErrorKind.UPSTREAM_PARSE


@pytest.mark.live
async def test_live_permitted_events(settings: Settings) -> None:
    async with make_client(settings) as client:
        adapter = PermittedEventsAdapter(client=client, settings=settings)
        snap = await adapter.fetch()
    assert snap.feed is FeedName.PERMITTED_EVENTS
    assert len(snap.records) > 100
    now = snap.fetched_at
    for r in snap.records:
        assert r.starts_at <= now + timedelta(days=7, minutes=1)
        assert r.ends_at is None or r.ends_at >= now - timedelta(hours=6, minutes=1)
        assert r.lat is None and r.lon is None
        assert r.street_closure_type is None or r.street_closure_type.casefold() != "n/a"
    assert len({(r.event_id, r.starts_at) for r in snap.records}) == len(snap.records)
    assert adapter.last_map_stats is not None and adapter.last_map_stats.unparseable == 0
