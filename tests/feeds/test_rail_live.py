"""Live tests against the real LIRR / Metro-North upstreams. Skipped unless NYC_LIVE_TESTS=1."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest

from nyc_live.config import Settings
from nyc_live.contracts import FeedName, TransitAgency, now_utc
from nyc_live.feeds.rail import (
    CommuterRailAlertsAdapter,
    LirrAdapter,
    MetroNorthAdapter,
    in_metro_sanity_box,
    reset_static_cache,
)
from nyc_live.feeds.transit import reset_raw_cache
from nyc_live.geo import in_nyc_bbox
from nyc_live.http import make_client

pytestmark = pytest.mark.live


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    reset_raw_cache()
    reset_static_cache()
    async with make_client(settings) as c:
        yield c


async def test_live_lirr(client: httpx.AsyncClient, settings: Settings) -> None:
    snap = await LirrAdapter(client=client, settings=settings).fetch()
    now = now_utc()
    assert snap.feed is FeedName.LIRR
    # static GTFS schedules >= 6 LIRR trips under way at every minute of the day
    assert len(snap.records) >= 5
    assert all(t.agency is TransitAgency.LIRR for t in snap.records)
    # LIRR/MNR route ids are small integers (LIRR branches 1-13, MNR lines 1-6 on 2026-12-17)
    assert all(t.route_id and t.route_id.isdigit() for t in snap.records)
    assert snap.upstream_generated_at is not None
    assert now - snap.upstream_generated_at < timedelta(minutes=5)
    assert all(t.route_name for t in snap.records)
    stops = [s for t in snap.records for s in t.stop_times]
    assert sum(s.stop_name is not None for s in stops) / len(stops) > 0.95
    # LIRR publishes per-stop delay on most stops
    assert sum(s.delay_s is not None for s in stops) / len(stops) > 0.5
    for t in snap.records:
        assert any(s.lat is not None and in_nyc_bbox(s.lat, s.lon or 0.0) for s in t.stop_times)
        if t.lat is not None and t.lon is not None:
            assert in_nyc_bbox(t.lat, t.lon) or in_metro_sanity_box(t.lat, t.lon)
            assert (t.lat, t.lon) != (0.0, 0.0)


async def test_live_metro_north(client: httpx.AsyncClient, settings: Settings) -> None:
    snap = await MetroNorthAdapter(client=client, settings=settings).fetch()
    now = now_utc()
    assert snap.feed is FeedName.METRO_NORTH
    assert len(snap.records) >= 3
    assert all(t.agency is TransitAgency.METRO_NORTH for t in snap.records)
    assert all(t.route_id and t.route_id.isdigit() for t in snap.records)
    assert snap.upstream_generated_at is not None
    assert now - snap.upstream_generated_at < timedelta(minutes=5)
    # headsigns come from the train-number join; it matched 302/304 when built
    assert sum(t.headsign is not None for t in snap.records) / len(snap.records) > 0.9
    for t in snap.records:
        if t.lat is not None and t.lon is not None:
            assert (t.lat, t.lon) != (0.0, 0.0)
            assert in_nyc_bbox(t.lat, t.lon) or in_metro_sanity_box(t.lat, t.lon)
        else:
            assert t.lon is None


async def test_live_commuter_rail_alerts(client: httpx.AsyncClient, settings: Settings) -> None:
    snap = await CommuterRailAlertsAdapter(client=client, settings=settings).fetch()
    now = now_utc()
    assert snap.feed is FeedName.COMMUTER_RAIL_ALERTS
    # a full merge names both feeds; a partial one names only the agency it served
    agencies = {a.agency for a in snap.records}
    assert agencies <= {TransitAgency.LIRR, TransitAgency.METRO_NORTH}
    assert all(a.id and a.header for a in snap.records)
    assert snap.upstream_generated_at is not None
    # alert headers were 2-5 h old when this was written; a day means the feed is frozen
    assert now - snap.upstream_generated_at < timedelta(hours=24)
    assert now - snap.fetched_at < timedelta(minutes=2)
