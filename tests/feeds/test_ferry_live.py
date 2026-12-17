"""Live test against the real NYC Ferry upstream. Skipped unless NYC_LIVE_TESTS=1."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta

import httpx
import pytest

from nyc_live.config import Settings
from nyc_live.contracts import FeedName, TransitAgency, now_utc
from nyc_live.feeds.ferry import SCHEDULE_SLACK, NycFerryAdapter, scheduled_in_progress
from nyc_live.feeds.rail import load_static, reset_static_cache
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


async def test_live_nyc_ferry(client: httpx.AsyncClient, settings: Settings) -> None:
    snap = await NycFerryAdapter(client=client, settings=settings).fetch()
    now = now_utc()
    assert snap.feed is FeedName.NYC_FERRY
    assert snap.upstream_generated_at is not None
    assert now - snap.upstream_generated_at < timedelta(minutes=5)
    static = await load_static(
        client,
        settings,
        settings.nyc_ferry_static_gtfs_url,
        feed=FeedName.NYC_FERRY,
        with_schedule=True,
    )
    scheduled = scheduled_in_progress(static, now, SCHEDULE_SLACK)
    if scheduled == 0:
        # overnight: the adapter may legitimately return nothing
        assert all(t.agency is TransitAgency.NYC_FERRY for t in snap.records)
        return
    assert len(snap.records) >= 1
    assert all(t.agency is TransitAgency.NYC_FERRY for t in snap.records)
    # route ids (e.g. ER, AS, SB, RWS on 2026-12-17) must resolve in the live static bundle
    assert all(t.route_id in static.routes and t.route_name for t in snap.records)
    assert all(
        s.delay_s is None or isinstance(s.delay_s, int) for t in snap.records for s in t.stop_times
    )
    positioned = [t for t in snap.records if t.lat is not None and t.lon is not None]
    assert positioned, "ferries are out per the schedule but none reported a position"
    assert all(in_nyc_bbox(t.lat or 0.0, t.lon or 0.0) for t in positioned)
