"""The dashboard's feed warmer refreshes expired feeds on its own."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta

import pytest

import nyc_dash.warmer as warmer_mod
import nyc_live.cache as cache_mod
from nyc_dash.warmer import FeedWarmer
from nyc_live.cache import CachedFeed, FeedRegistry
from nyc_live.contracts import Camera, FeedName, Snapshot, now_utc
from nyc_live.services import Services


async def test_cycle_refreshes_expired_feeds(services: Services) -> None:
    before = {h.feed: h.status for h in services.registry.health()}
    assert "never_fetched" in before.values()
    warmer = FeedWarmer(services, interval_s=30, startup_delay_s=0)
    started = await warmer.cycle()
    assert started
    after = {h.feed: h.status for h in services.registry.health()}
    configured = {h.feed for h in services.registry.health() if h.configured}
    assert all(after[f] != "never_fetched" for f in configured)
    assert warmer.cycles == 1


def test_env_switch_and_bad_values(monkeypatch: pytest.MonkeyPatch, services: Services) -> None:
    monkeypatch.setenv("NYC_DASH_WARM_INTERVAL_S", "0")
    assert not FeedWarmer(services).enabled
    monkeypatch.setenv("NYC_DASH_WARM_INTERVAL_S", "nope")
    assert FeedWarmer(services).interval_s == 5.0


# --- prod regression 2026-12-19: slow feeds blocked fast ones and never warmed -------------


class _Gate:
    """A feed adapter whose fetch blocks until released, like the static GTFS parse on prod."""

    def __init__(self, name: FeedName, ttl_s: float) -> None:
        self.name = name
        self.ttl = timedelta(seconds=ttl_s)
        self.calls = 0
        self.release = asyncio.Event()

    def is_configured(self) -> bool:
        return True

    async def fetch(self) -> Snapshot[Camera]:
        self.calls += 1
        await self.release.wait()
        now = cache_mod.now_utc()
        return Snapshot[Camera](
            feed=self.name,
            fetched_at=now,
            stale_after=now + self.ttl,
            source_url="https://example.invalid",
            records=[],
        )


def _services_with(services: Services, *adapters: _Gate) -> Services:
    return Services(
        settings=services.settings,
        client=services.client,
        registry=FeedRegistry(CachedFeed(a) for a in adapters),
        frames=services.frames,
    )


def _status(svc: Services) -> dict[FeedName, str]:
    return {h.feed: h.status for h in svc.registry.health()}


async def _until(pred: Callable[[], bool]) -> None:
    for _ in range(200):
        if pred():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never became true")


async def test_slow_feed_never_delays_short_ttl_feeds(
    services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [now_utc()]
    monkeypatch.setattr(cache_mod, "now_utc", lambda: clock[0])
    slow = _Gate(FeedName.MTA_SUBWAY_STOPS, 86400)  # never released during the test
    fast = _Gate(FeedName.MTA_SUBWAY, 30)
    fast.release.set()
    svc = _services_with(services, slow, fast)
    warmer = FeedWarmer(svc, interval_s=5, startup_delay_s=0, timeout_s=600)

    assert set(warmer.cycle_start()) == {FeedName.MTA_SUBWAY, FeedName.MTA_SUBWAY_STOPS}
    await _until(lambda: _status(svc)[FeedName.MTA_SUBWAY] == "fresh")
    assert warmer.in_flight() == [FeedName.MTA_SUBWAY_STOPS]

    # Past the 30 s TTL while the slow feed is still running: the fast one is refreshed
    # again on the next tick, and the slow one is NOT started a second time.
    clock[0] += timedelta(seconds=31)
    assert warmer.cycle_start() == [FeedName.MTA_SUBWAY]
    await _until(lambda: fast.calls == 2 and _status(svc)[FeedName.MTA_SUBWAY] == "fresh")
    assert slow.calls == 1

    slow.release.set()
    await warmer.wait_idle()
    assert _status(svc)[FeedName.MTA_SUBWAY_STOPS] == "fresh"
    await warmer.stop()


async def test_long_ttl_feeds_cannot_take_every_slot(services: Services) -> None:
    heavy = [
        _Gate(n, 86400)
        for n in (
            FeedName.MTA_SUBWAY_STOPS,
            FeedName.MTA_SUBWAY_SHAPES,
            FeedName.BOUNDARIES,
            FeedName.DOHMH_INSPECTIONS,
        )
    ]
    fast = _Gate(FeedName.LIRR, 30)
    fast.release.set()
    svc = _services_with(services, *heavy, fast)
    warmer = FeedWarmer(svc, interval_s=5, startup_delay_s=0, concurrency=2, timeout_s=600)
    warmer.cycle_start()
    await _until(lambda: _status(svc)[FeedName.LIRR] == "fresh")
    assert sum(g.calls for g in heavy) == 1  # long lane is concurrency // 2 = 1
    for g in heavy:
        g.release.set()
    await warmer.wait_idle()
    assert all(_status(svc)[g.name] == "fresh" for g in heavy)


async def test_timed_out_refresh_is_recorded_not_never_fetched(services: Services) -> None:
    stuck = _Gate(FeedName.MTA_ELEVATOR_OUTAGES, 300)
    svc = _services_with(services, stuck)
    warmer = FeedWarmer(svc, interval_s=5, startup_delay_s=0, timeout_s=0.05)
    await warmer.cycle()
    h = svc.registry.health()[0]
    assert h.status == "error"
    assert h.last_error is not None and h.last_error.kind.value == "upstream_timeout"
    assert svc.registry[FeedName.MTA_ELEVATOR_OUTAGES].history()[-1].ok is False


async def test_run_loop_warms_on_startup(services: Services) -> None:
    fast = _Gate(FeedName.CITIBIKE, 60)
    fast.release.set()
    svc = _services_with(services, fast)
    warmer = FeedWarmer(svc, interval_s=1, startup_delay_s=0)
    warmer.start()
    await _until(lambda: _status(svc)[FeedName.CITIBIKE] == "fresh")
    await warmer.stop()
    assert warmer.in_flight() == []


async def test_failing_feed_backs_off_instead_of_retrying_every_tick(
    services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    mono = [1000.0]
    monkeypatch.setattr(warmer_mod, "_monotonic", lambda: mono[0])
    stuck = _Gate(FeedName.METRO_NORTH, 30)
    svc = _services_with(services, stuck)
    warmer = FeedWarmer(svc, interval_s=5, startup_delay_s=0, timeout_s=0.05)
    await warmer.cycle()
    assert stuck.calls == 1
    mono[0] += 5
    assert await warmer.cycle() == []  # inside the 30 s backoff: upstream left alone
    mono[0] += 26
    stuck.release.set()
    assert await warmer.cycle() == [FeedName.METRO_NORTH]
    assert _status(svc)[FeedName.METRO_NORTH] == "fresh"
