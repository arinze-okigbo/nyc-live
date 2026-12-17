"""Server-side trip refresh: a trip the realtime feed introduces is resolvable after one TTL.

Ledger bug "subway trip cache never refreshes" lives in the dashboard's client-side
trip map (``static/js/detail-panel.js::loadSubwayTrips``, built once per page load).
These tests pin the half of the contract that client fix relies on: the server's
``CachedFeed(SubwayTripsAdapter)`` serves one snapshot for exactly ``DEFAULT_TTL``
(30 s), then rebuilds it wholesale from upstream, single-flight, so a trip_id missing
at t0 is present after the refresh and trips that finished are gone (no growth).

Fixtures ``trip-refresh-gtfs-g-t0.pb`` / ``-t1.pb`` are two real ``nyct/gtfs-g``
responses recorded 223 s apart on 2026-12-17, trimmed to the same three trips plus the
trips that left (t0) or joined (t1) between them; see RECORD.md. Time is faked:
``now_utc`` in the cache and raw-bytes layers, and the rate limiter's monotonic clock.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

import nyc_live.cache as cache_mod
import nyc_live.feeds.transit as transit_mod
import nyc_live.http as http_mod
from nyc_live.cache import CachedFeed
from nyc_live.config import Settings
from nyc_live.contracts import DEFAULT_TTL, FeedName, SubwayTrip
from nyc_live.feeds.transit import SubwayTripsAdapter, reset_raw_cache, subway_feed_url
from nyc_live.http import make_client

FIXTURES = Path(__file__).parent.parent / "fixtures" / "transit"
SLUG = "gtfs-g"
COMMON = {"078150_G..S", "078550_G..S14R", "079250_G..S14R"}
JOINED = "087750_G..S14R"  # first seen in the t1 recording
LEFT = {"077750_G..S14R", "078400_G..N14R"}  # in t0, finished by t1
TTL = DEFAULT_TTL[FeedName.MTA_SUBWAY]


class FakeClock:
    def __init__(self) -> None:
        self.wall = datetime(2026, 12, 17, 18, 35, 21, tzinfo=UTC)
        self.mono = 1_000.0

    def now_utc(self) -> datetime:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def advance(self, delta: timedelta) -> None:
        self.wall += delta
        self.mono += delta.total_seconds()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    c = FakeClock()
    monkeypatch.setattr(cache_mod, "now_utc", c.now_utc)
    monkeypatch.setattr(transit_mod, "now_utc", c.now_utc)
    monkeypatch.setattr(http_mod, "time", SimpleNamespace(monotonic=c.monotonic))
    return c


@pytest.fixture(autouse=True)
def _fresh_raw_cache() -> Iterator[None]:
    reset_raw_cache()
    yield
    reset_raw_cache()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        NYC_LIVE_DATA_DIR=tmp_path / "data",
        NYC_LIVE_HTTP_RETRIES=0,
        NYC_LIVE_USER_AGENT="nyc-live-tests/0.1 (https://github.com/arinze-okigbo/nyc-live)",
    )


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(settings) as c:
        yield c


def _response(name: str) -> httpx.Response:
    path = FIXTURES / name
    if not path.exists():
        pytest.skip(f"fixture not recorded: {path} (see {FIXTURES / 'RECORD.md'})")
    return httpx.Response(
        200, content=path.read_bytes(), headers={"content-type": "application/x-protobuf"}
    )


def _feed(client: httpx.AsyncClient, settings: Settings) -> CachedFeed[SubwayTrip]:
    adapter = SubwayTripsAdapter(client, settings)
    adapter.slugs = (SLUG,)
    return CachedFeed(adapter)


async def _trip_ids(feed: CachedFeed[SubwayTrip]) -> set[str]:
    env = await feed.get()
    assert env.status == "fresh"
    return {t.trip_id for t in env.records}


async def test_trip_missing_at_t0_resolves_after_one_ttl(
    clock: FakeClock, client: httpx.AsyncClient, settings: Settings
) -> None:
    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(subway_feed_url(settings.mta_gtfs_base, SLUG)).mock(
            side_effect=[
                _response("trip-refresh-gtfs-g-t0.pb"),
                _response("trip-refresh-gtfs-g-t1.pb"),
            ]
        )
        feed = _feed(client, settings)

        first = await _trip_ids(feed)
        assert first == COMMON | LEFT
        assert JOINED not in first  # the miss

        # inside the TTL: served from the snapshot, upstream untouched, still a miss
        clock.advance(TTL - timedelta(seconds=1))
        assert JOINED not in await _trip_ids(feed)
        assert route.call_count == 1

        # past the TTL: rebuilt from upstream, the miss resolves
        clock.advance(timedelta(seconds=2))
        second = await _trip_ids(feed)
        assert route.call_count == 2
        assert JOINED in second
        # replaced wholesale, not merged: finished trips drop out, so it cannot grow
        assert second == COMMON | {JOINED}
        assert not (second & LEFT)


async def test_expired_snapshot_refresh_is_single_flight(
    clock: FakeClock, client: httpx.AsyncClient, settings: Settings
) -> None:
    with respx.mock(assert_all_mocked=True) as mock:
        route = mock.get(subway_feed_url(settings.mta_gtfs_base, SLUG)).mock(
            side_effect=[
                _response("trip-refresh-gtfs-g-t0.pb"),
                _response("trip-refresh-gtfs-g-t1.pb"),
            ]
        )
        feed = _feed(client, settings)
        await feed.get()
        clock.advance(TTL + timedelta(seconds=1))

        results = await asyncio.gather(*(_trip_ids(feed) for _ in range(20)))

        assert route.call_count == 2  # one initial fill + ONE refresh for 20 callers
        assert all(r == COMMON | {JOINED} for r in results)
