"""Regression: feeds that nobody refreshed must not report "fresh".

On prod (2026-12-18/19) LIRR, Metro-North, commuter alerts, ferry, collisions and permitted
events sat for hours past their TTL while `/api/health` said "fresh": the cache is on demand,
and `health()` called an expired snapshot with no recorded error fresh.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

import nyc_live.cache as cache_mod
from nyc_live.cache import CachedFeed, FeedRegistry, health_grace
from nyc_live.contracts import Camera, FeedName, FeedUnavailable, Snapshot, now_utc


class _Adapter:
    def __init__(self, name: FeedName, ttl_s: float, *, configured: bool = True) -> None:
        self.name = name
        self.ttl = timedelta(seconds=ttl_s)
        self.calls = 0
        self.fail = False
        self.configured = configured

    def is_configured(self) -> bool:
        return self.configured

    async def fetch(self) -> Snapshot[Camera]:
        self.calls += 1
        if self.fail:
            raise FeedUnavailable(self.name, "boom", upstream_status=503)
        now = cache_mod.now_utc()
        return Snapshot[Camera](
            feed=self.name,
            fetched_at=now,
            stale_after=now + self.ttl,
            source_url="https://example.invalid",
            records=[],
        )


class _Clock:
    def __init__(self) -> None:
        self.t: datetime = now_utc()

    def __call__(self) -> datetime:
        return self.t

    def advance(self, **kw: float) -> None:
        self.t += timedelta(**kw)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(cache_mod, "now_utc", c)
    return c


def test_grace_is_one_ttl_clamped() -> None:
    assert health_grace(timedelta(seconds=30)) == timedelta(seconds=60)
    assert health_grace(timedelta(seconds=120)) == timedelta(seconds=120)
    assert health_grace(timedelta(hours=1)) == timedelta(minutes=5)


async def test_unrefreshed_feed_goes_stale_past_ttl_plus_grace(clock: _Clock) -> None:
    feed: CachedFeed[Camera] = CachedFeed(_Adapter(FeedName.LIRR, 30))
    await feed.get()
    assert feed.health().status == "fresh"
    clock.advance(seconds=30 + 59)  # past TTL, inside the 60 s grace
    assert feed.health().status == "fresh"
    clock.advance(seconds=2)
    assert feed.health().status == "stale"
    clock.advance(hours=13)  # the prod case: hours later, still never refreshed
    h = feed.health()
    assert h.status == "stale" and h.last_error is None and h.last_ok_at is not None


async def test_failed_refresh_inside_grace_is_not_fresh(clock: _Clock) -> None:
    adapter = _Adapter(FeedName.NYC_FERRY, 30)
    feed: CachedFeed[Camera] = CachedFeed(adapter)
    await feed.get()
    clock.advance(seconds=31)
    adapter.fail = True
    await feed.get()
    assert feed.health().status == "stale" and feed.health().last_error is not None


async def test_refresh_expired_recovers_only_due_configured_feeds(clock: _Clock) -> None:
    lirr = _Adapter(FeedName.LIRR, 30)
    collisions = _Adapter(FeedName.COLLISIONS, 3600)
    keyless = _Adapter(FeedName.NY511_EVENTS, 120, configured=False)
    reg = FeedRegistry([CachedFeed(a) for a in (lirr, collisions, keyless)])

    first = await reg.refresh_expired()
    assert set(first) == {FeedName.LIRR, FeedName.COLLISIONS}
    assert keyless.calls == 0

    clock.advance(minutes=10)
    assert {h.feed: h.status for h in reg.health()}[FeedName.LIRR] == "stale"
    again = await reg.refresh_expired()
    assert again == [FeedName.LIRR] and lirr.calls == 2 and collisions.calls == 1
    assert {h.feed: h.status for h in reg.health()}[FeedName.LIRR] == "fresh"


async def test_refresh_expired_survives_a_failing_feed(clock: _Clock) -> None:
    bad = _Adapter(FeedName.METRO_NORTH, 30)
    bad.fail = True
    good = _Adapter(FeedName.LIRR, 30)
    reg = FeedRegistry([CachedFeed(bad), CachedFeed(good)])
    await reg.refresh_expired()
    status = {h.feed: h.status for h in reg.health()}
    assert status[FeedName.METRO_NORTH] == "error" and status[FeedName.LIRR] == "fresh"


def test_unconfigured_feed_reports_not_configured_without_a_request() -> None:
    feed: CachedFeed[Camera] = CachedFeed(_Adapter(FeedName.NY511_EVENTS, 120, configured=False))
    h = feed.health()
    assert h.status == "error" and not h.configured
    assert h.last_error is not None and h.last_error.kind.value == "not_configured"


class _Hang(_Adapter):
    async def fetch(self) -> Snapshot[Camera]:
        self.calls += 1
        await asyncio.sleep(30)
        raise AssertionError("unreachable")


async def test_refresh_expired_records_a_timeout_instead_of_never_fetched(clock: _Clock) -> None:
    # Prod 2026-12-19: a refresh cancelled at the timeout left no trace, so the feed read
    # "never_fetched" forever. It must surface as an upstream_timeout error.
    hang = _Hang(FeedName.MTA_SUBWAY_STOPS, 86400)
    good = _Adapter(FeedName.LIRR, 30)
    reg = FeedRegistry([CachedFeed(hang), CachedFeed(good)])
    await reg.refresh_expired(timeout_s=0.05)
    by_feed = {h.feed: h for h in reg.health()}
    stops = by_feed[FeedName.MTA_SUBWAY_STOPS]
    assert stops.status == "error" and stops.consecutive_failures == 1
    assert stops.last_error is not None and stops.last_error.kind.value == "upstream_timeout"
    assert by_feed[FeedName.LIRR].status == "fresh"


async def test_due_orders_shortest_ttl_first(clock: _Clock) -> None:
    reg = FeedRegistry(
        CachedFeed(_Adapter(n, ttl))
        for n, ttl in ((FeedName.BOUNDARIES, 604800), (FeedName.LIRR, 30), (FeedName.CITIBIKE, 60))
    )
    assert [f.name for f in reg.due()] == [FeedName.LIRR, FeedName.CITIBIKE, FeedName.BOUNDARIES]
