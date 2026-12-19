"""Keep feeds warm in a long-running dashboard so health tracks the upstream, not traffic.

The feed cache is on demand: a feed nobody asks for is never refetched. This loop refreshes
every configured feed whose snapshot is missing or expired, so they recover on their own.

Scheduling is per feed. Every `interval_s` the loop starts a refresh task for each due feed
that has none in flight, shortest TTL first, at most `concurrency` running at once. It never
waits for a round to finish: the first version gathered every due feed, waited for the
slowest (up to a 60 s timeout) and then slept 30 s, so on prod (2026-12-19) a 30 s TTL feed
was refreshed every 90 s or so and read stale, while the static GTFS parse that never
finished in 60 s was cancelled, restarted every round and starved the box.

Cadence is still each feed's own TTL (unexpired feeds are skipped, so static GTFS and
boundaries are fetched once a day / week). Upstream rate limits still apply inside each
adapter. A refresh that outlives `timeout_s` is abandoned and recorded on the feed as an
`upstream_timeout` error, never swallowed. After a failure the feed waits one TTL
(clamped to 30 s..5 min) before the next warm attempt. Env:

* `NYC_DASH_WARM_INTERVAL_S` (default 5, 0 = off): how often to look for due feeds.
* `NYC_DASH_WARM_STARTUP_DELAY_S` (default 5): wait after start so first pages come first.
* `NYC_DASH_WARM_CONCURRENCY` (default 4): short-TTL (<= 2 min) refreshes in flight at
  once; long-TTL feeds get their own lane of half that (at least 1).
* `NYC_DASH_WARM_TIMEOUT_S` (default 180): upper bound on one refresh.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from nyc_live.cache import WARM_CONCURRENCY, WARM_TIMEOUT_S, CachedFeed, warm_one
from nyc_live.contracts import FeedName
from nyc_live.services import Services

log = logging.getLogger(__name__)

DEFAULT_INTERVAL_S = 5.0
DEFAULT_STARTUP_DELAY_S = 5.0
MIN_INTERVAL_S = 1.0
SHORT_TTL = timedelta(minutes=2)
_monotonic = time.monotonic  # module hook so tests can fake it without freezing asyncio
FAILURE_BACKOFF_MIN_S = 30.0
FAILURE_BACKOFF_MAX_S = 300.0


def failure_backoff_s(ttl: timedelta) -> float:
    """Wait after a failed warm refresh before trying that feed again: one TTL, clamped to
    30 s..5 min. Adapters release their cadence floor on failure, so without this a down
    upstream would be retried on every tick."""
    return min(max(ttl.total_seconds(), FAILURE_BACKOFF_MIN_S), FAILURE_BACKOFF_MAX_S)


def _env_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:
        log.warning("%s=%r is not a number; using %s", name, raw, default)
        return default


@dataclass
class FeedWarmer:
    services: Services
    interval_s: float = field(
        default_factory=lambda: _env_seconds("NYC_DASH_WARM_INTERVAL_S", DEFAULT_INTERVAL_S)
    )
    startup_delay_s: float = field(
        default_factory=lambda: _env_seconds(
            "NYC_DASH_WARM_STARTUP_DELAY_S", DEFAULT_STARTUP_DELAY_S
        )
    )
    concurrency: int = field(
        default_factory=lambda: max(
            1, int(_env_seconds("NYC_DASH_WARM_CONCURRENCY", WARM_CONCURRENCY))
        )
    )
    timeout_s: float = field(
        default_factory=lambda: (
            _env_seconds("NYC_DASH_WARM_TIMEOUT_S", WARM_TIMEOUT_S) or WARM_TIMEOUT_S
        )
    )
    cycles: int = 0
    _task: asyncio.Task[None] | None = None
    _inflight: dict[FeedName, asyncio.Task[None]] = field(default_factory=dict)
    _lanes: dict[bool, asyncio.Semaphore] = field(default_factory=dict)
    _retry_at: dict[FeedName, float] = field(default_factory=dict)

    @property
    def enabled(self) -> bool:
        return self.interval_s > 0

    def in_flight(self) -> list[FeedName]:
        return [name for name, t in self._inflight.items() if not t.done()]

    def _lane(self, feed: CachedFeed[Any]) -> asyncio.Semaphore:
        """Short-TTL feeds and long-TTL (often heavy: static GTFS, boundaries) feeds queue
        separately, so a slow daily parse can never hold every slot a 30 s feed needs."""
        short = feed.ttl <= SHORT_TTL
        lane = self._lanes.get(short)
        if lane is None:
            limit = self.concurrency if short else max(1, self.concurrency // 2)
            lane = self._lanes[short] = asyncio.Semaphore(limit)
        return lane

    async def _refresh(self, feed: CachedFeed[Any]) -> None:
        async with self._lane(feed):
            await warm_one(feed, timeout_s=self.timeout_s)
        if feed.health().consecutive_failures:
            self._retry_at[feed.name] = _monotonic() + failure_backoff_s(feed.ttl)
        else:
            self._retry_at.pop(feed.name, None)

    def _forget(self, name: FeedName, task: asyncio.Task[None]) -> None:
        if self._inflight.get(name) is task:
            del self._inflight[name]

    def cycle_start(self) -> list[FeedName]:
        """Start a refresh for each due feed with none in flight; returns the started names."""
        started: list[FeedName] = []
        now = _monotonic()
        for feed in self.services.registry.due():
            running = self._inflight.get(feed.name)
            if running is not None and not running.done():
                continue
            if self._retry_at.get(feed.name, 0.0) > now:
                continue  # failed recently; backing off
            task = asyncio.create_task(self._refresh(feed), name=f"warm-{feed.name.value}")
            self._inflight[feed.name] = task
            task.add_done_callback(lambda t, n=feed.name: self._forget(n, t))
            started.append(feed.name)
        self.cycles += 1
        if started:
            log.debug("warming %s", ", ".join(f.value for f in started))
        return started

    async def wait_idle(self) -> None:
        """Wait for every refresh in flight (tests and shutdown)."""
        while pending := [t for t in self._inflight.values() if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    async def cycle(self) -> list[FeedName]:
        """One full round: start everything due and wait for it. Tests use this."""
        started = self.cycle_start()
        await self.wait_idle()
        return started

    async def _run(self) -> None:
        if self.startup_delay_s > 0:
            await asyncio.sleep(self.startup_delay_s)
        interval = max(self.interval_s, MIN_INTERVAL_S)
        while True:
            try:
                self.cycle_start()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("feed warmer cycle failed")
            await asyncio.sleep(interval)

    def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self._run(), name="nyc-dash-feed-warmer")

    async def stop(self) -> None:
        tasks = [t for t in (self._task, *self._inflight.values()) if t is not None]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self._task = None
        self._inflight.clear()
