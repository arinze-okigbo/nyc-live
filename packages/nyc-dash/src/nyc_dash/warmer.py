"""Keep feeds warm in a long-running dashboard so health tracks the upstream, not traffic.

The feed cache is on demand: a feed nobody asks for is never refetched. On prod that left
LIRR, Metro-North, commuter alerts, ferry, collisions and permitted events hours old while
health called them fresh (fixed in `nyc_live.cache`: now they read "stale"). This loop
refreshes every configured feed whose snapshot has expired, so they recover on their own.

Cadence is each feed's own TTL: `FeedRegistry.refresh_expired` skips anything unexpired,
so static GTFS (24 h) and boundaries are not refetched. Upstream rate limits still apply
inside each adapter. Env:

* `NYC_DASH_WARM_INTERVAL_S` (default 30, 0 = off): how often to look for expired feeds.
* `NYC_DASH_WARM_STARTUP_DELAY_S` (default 20): wait after start so first pages come first.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass, field

from nyc_live.services import Services

log = logging.getLogger(__name__)

DEFAULT_INTERVAL_S = 30.0
DEFAULT_STARTUP_DELAY_S = 20.0
MIN_INTERVAL_S = 10.0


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
    cycles: int = 0
    _task: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        return self.interval_s > 0

    async def cycle(self) -> None:
        refreshed = await self.services.registry.refresh_expired()
        self.cycles += 1
        if refreshed:
            log.debug("warmed %s", ", ".join(f.value for f in refreshed))

    async def _run(self) -> None:
        if self.startup_delay_s > 0:
            await asyncio.sleep(self.startup_delay_s)
        interval = max(self.interval_s, MIN_INTERVAL_S)
        while True:
            try:
                await self.cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("feed warmer cycle failed")
            await asyncio.sleep(interval)

    def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self._run(), name="nyc-dash-feed-warmer")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
