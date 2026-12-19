"""Snapshot cache + feed registry: single-flight refresh, TTL, stale-with-error.

This is the layer that turns "adapter raised" into an honest Envelope. Policy:

* fresh   : snapshot younger than TTL. Served without touching upstream.
* stale   : TTL expired, refresh failed, an older snapshot exists. Served WITH
            the refresh error attached so consumers can show "last good: 12:04".
* error   : no snapshot ever succeeded (or max_stale exceeded). records == [].

Never returns fabricated or partially fabricated data.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import BaseModel

from nyc_live.contracts import (
    DEFAULT_TTL,
    Envelope,
    ErrorKind,
    FeedAdapter,
    FeedError,
    FeedHealth,
    FeedName,
    FeedStatus,
    FeedUnavailable,
    Snapshot,
    now_utc,
)
from nyc_live.store import Store

log = logging.getLogger(__name__)

DEFAULT_MAX_STALE = timedelta(minutes=30)
HEALTH_GRACE_MIN = timedelta(seconds=60)
HEALTH_GRACE_MAX = timedelta(minutes=5)


def health_grace(ttl: timedelta) -> timedelta:
    """How long past `stale_after` health may still call a snapshot fresh.

    One TTL, clamped to 60 s..5 min: room for a refresh cycle to land, never more.
    """
    return min(max(ttl, HEALTH_GRACE_MIN), HEALTH_GRACE_MAX)


HISTORY_LEN = 240
"""Refresh attempts kept in memory per feed: at a 30 s TTL about two hours, at 5 min 20 hours."""


@dataclass(frozen=True, slots=True)
class FetchAttempt:
    """One refresh attempt, kept in memory so a read-only process still has a history."""

    at: str  # ISO-8601 UTC
    ok: bool
    count: int | None
    latency_ms: float
    error_kind: str | None = None


class CachedFeed[RecordT: BaseModel]:
    def __init__(
        self,
        adapter: FeedAdapter[RecordT],
        *,
        store: Store | None = None,
        max_stale: timedelta = DEFAULT_MAX_STALE,
        disabled_without_key: bool = False,
    ) -> None:
        self.adapter = adapter
        self.disabled_without_key = disabled_without_key
        self.name: FeedName = adapter.name
        self.ttl: timedelta = adapter.ttl or DEFAULT_TTL[adapter.name]
        self.max_stale = max_stale
        self.store = store
        self._snapshot: Snapshot[RecordT] | None = None
        self._last_error: FeedError | None = None
        self._consecutive_failures = 0
        self._refresh_lock = asyncio.Lock()
        self._history: deque[FetchAttempt] = deque(maxlen=HISTORY_LEN)

    # -- reads -------------------------------------------------------------

    @property
    def snapshot(self) -> Snapshot[RecordT] | None:
        return self._snapshot

    def _is_fresh(self) -> bool:
        return self._snapshot is not None and now_utc() < self._snapshot.stale_after

    @property
    def disabled(self) -> bool:
        """Switched off until its key is set: left out of health, the ledger and warm-up.

        Only for feeds registered with `disabled_without_key` (511NY while NYSDOT issues
        the key). The adapter stays registered, so setting the key and restarting turns
        the feed back on with no code change; a direct request still gets an honest
        `not_configured` envelope and never touches the upstream.
        """
        return self.disabled_without_key and not self.adapter.is_configured()

    def is_due(self) -> bool:
        """True when a warm refresh should run: configured and no unexpired snapshot."""
        return self.adapter.is_configured() and not self._is_fresh()

    async def get(self, *, force: bool = False) -> Envelope[RecordT]:
        if not force and self._is_fresh():
            return self._envelope("fresh")
        async with self._refresh_lock:
            # another caller may have refreshed while we waited
            if not force and self._is_fresh():
                return self._envelope("fresh")
            await self._refresh()
        return self._envelope(self._status_after_refresh())

    async def _refresh(self) -> None:
        if not self.adapter.is_configured():
            err = FeedUnavailable(
                self.name, "feed not configured (missing key)", kind=ErrorKind.NOT_CONFIGURED
            ).to_model()
            self._last_error = err
            return
        started = time.perf_counter()
        try:
            snap = await self.adapter.fetch()
        except FeedUnavailable as exc:
            self._consecutive_failures += 1
            self._last_error = exc.to_model()
            log.warning("feed %s refresh failed: %s", self.name.value, exc)
            self._record(ok=False, started=started, error=self._last_error)
            return
        except Exception as exc:
            self._consecutive_failures += 1
            self._last_error = FeedUnavailable(
                self.name, f"{type(exc).__name__}: {exc}", kind=ErrorKind.INTERNAL
            ).to_model()
            log.exception("feed %s refresh crashed", self.name.value)
            self._record(ok=False, started=started, error=self._last_error)
            return
        self._snapshot = snap
        self._last_error = None
        self._consecutive_failures = 0
        self._record(ok=True, started=started, count=len(snap.records))

    def record_timeout(self, timeout_s: float) -> None:
        """A refresh was abandoned after `timeout_s`: say so in health and history.

        Without this a cancelled refresh left no trace and a feed that never finished in
        time read "never_fetched" forever (mta_subway_stops on prod, 2026-12-19).
        """
        self._consecutive_failures += 1
        self._last_error = FeedUnavailable(
            self.name,
            f"refresh did not finish within {timeout_s:.0f} s",
            kind=ErrorKind.UPSTREAM_TIMEOUT,
        ).to_model()
        self._record(ok=False, started=time.perf_counter() - timeout_s, error=self._last_error)

    def _status_after_refresh(self) -> FeedStatus:
        if self._last_error is None and self._snapshot is not None:
            return "fresh"
        if self._snapshot is not None and now_utc() - self._snapshot.fetched_at <= (
            self.ttl + self.max_stale
        ):
            return "stale"
        return "error"

    def _envelope(self, status: FeedStatus) -> Envelope[RecordT]:
        snap = self._snapshot if status != "error" else None
        return Envelope[RecordT](
            feed=self.name,
            status=status,
            fetched_at=snap.fetched_at if snap else None,
            stale_after=snap.stale_after if snap else None,
            records=list(snap.records) if snap else [],
            error=self._last_error if status != "fresh" else None,
            total_before_filter=len(snap.records) if snap else None,
            upstream_generated_at=snap.upstream_generated_at if snap else None,
        )

    def history(self) -> list[FetchAttempt]:
        """Refresh attempts since this process started, oldest first (at most HISTORY_LEN)."""
        return list(self._history)

    def health(self) -> FeedHealth:
        status: Any
        if self._snapshot is None and not self.adapter.is_configured():
            # Key-gated and keyless: say so up front, without waiting for a request to try.
            status = "error"
            if self._last_error is None:
                self._last_error = FeedUnavailable(
                    self.name, "feed not configured (missing key)", kind=ErrorKind.NOT_CONFIGURED
                ).to_model()
        elif self._snapshot is None and self._last_error is None:
            status = "never_fetched"
        elif self._snapshot is None:
            status = "error"
        elif now_utc() < self._snapshot.stale_after + health_grace(self.ttl):
            # Inside TTL plus grace. A failed refresh still downgrades it.
            status = "fresh" if self._last_error is None else self._status_after_refresh()
        elif self._last_error is not None:
            status = self._status_after_refresh()
        else:
            # Expired and nobody has refreshed it since: old data, not fresh data.
            status = "stale"
        return FeedHealth(
            feed=self.name,
            configured=self.adapter.is_configured(),
            status=status,
            ttl_s=self.ttl.total_seconds(),
            last_ok_at=self._snapshot.fetched_at if self._snapshot else None,
            last_error=self._last_error,
            consecutive_failures=self._consecutive_failures,
            record_count=len(self._snapshot.records) if self._snapshot else None,
        )

    def _record(
        self,
        *,
        ok: bool,
        started: float,
        count: int | None = None,
        error: FeedError | None = None,
    ) -> None:
        self._history.append(
            FetchAttempt(
                at=now_utc().isoformat(),
                ok=ok,
                count=count,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
                error_kind=error.kind.value if error is not None else None,
            )
        )
        if self.store is None:
            return
        try:
            self.store.record_feed_fetch(
                self.name,
                ok=ok,
                latency_ms=round((time.perf_counter() - started) * 1000, 1),
                record_count=count,
                error=error,
            )
        except Exception:
            log.exception("failed to record feed_fetches row for %s", self.name.value)


WARM_TIMEOUT_S = 180.0
"""Upper bound on one warm refresh. Generous on purpose: the static GTFS parse takes tens
of seconds on the prod e2-micro, and an abandoned attempt only wastes that work."""

WARM_CONCURRENCY = 4
"""Warm refreshes in flight at once: enough that one slow feed never blocks the rest,
few enough not to swamp a 1 vCPU / 1 GB box."""


async def warm_one(feed: CachedFeed[Any], *, timeout_s: float = WARM_TIMEOUT_S) -> None:
    """One bounded warm refresh. Never raises; a timeout is recorded on the feed."""
    if not feed.is_due():  # refreshed by a page request while this one waited its turn
        return
    try:
        await asyncio.wait_for(feed.get(), timeout=timeout_s)
    except TimeoutError:
        log.warning("feed %s refresh timed out after %.0f s", feed.name.value, timeout_s)
        feed.record_timeout(timeout_s)
    except Exception:
        log.exception("feed %s warm refresh crashed", feed.name.value)


class FeedRegistry:
    """All cached feeds in one place. Shared by nyc-mcp and nyc-dash."""

    def __init__(self, feeds: Iterable[CachedFeed[Any]] = ()) -> None:
        self._feeds: dict[FeedName, CachedFeed[Any]] = {}
        for f in feeds:
            self.add(f)

    def add(self, feed: CachedFeed[Any]) -> None:
        if feed.name in self._feeds:
            raise ValueError(f"duplicate feed registered: {feed.name.value}")
        self._feeds[feed.name] = feed

    def __getitem__(self, name: FeedName) -> CachedFeed[Any]:
        return self._feeds[name]

    def __contains__(self, name: object) -> bool:
        return name in self._feeds

    def names(self) -> list[FeedName]:
        return list(self._feeds)

    def enabled_names(self) -> list[FeedName]:
        """Registered feeds that are not disabled pending a key (what health and the ledger list)."""
        return [n for n, f in self._feeds.items() if not f.disabled]

    def health(self) -> list[FeedHealth]:
        return [f.health() for f in self._feeds.values() if not f.disabled]

    def feeds(self) -> list[CachedFeed[Any]]:
        return list(self._feeds.values())

    def due(self) -> list[CachedFeed[Any]]:
        """Configured feeds with no unexpired snapshot, shortest TTL first."""
        return sorted((f for f in self._feeds.values() if f.is_due()), key=lambda f: f.ttl)

    async def refresh_expired(
        self, *, timeout_s: float = WARM_TIMEOUT_S, max_concurrency: int = WARM_CONCURRENCY
    ) -> list[FeedName]:
        """Refresh every configured feed whose snapshot is missing or past its TTL.

        One-shot form (tests, scripts). A long-running process should use
        `nyc_dash.warmer.FeedWarmer`, which schedules each feed on its own so a slow one
        never delays the next round for the rest. One feed's failure or hang never
        blocks the rest; a timeout is recorded on the feed, not swallowed.
        """
        due = self.due()
        sem = asyncio.Semaphore(max(1, max_concurrency))

        async def one(f: CachedFeed[Any]) -> None:
            async with sem:
                await warm_one(f, timeout_s=timeout_s)

        await asyncio.gather(*(one(f) for f in due))
        return [f.name for f in due]

    async def refresh_all(self) -> dict[FeedName, Envelope[Any]]:
        results = await asyncio.gather(*(f.get(force=True) for f in self._feeds.values()))
        return dict(zip(self._feeds, results, strict=True))
