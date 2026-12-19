"""In-process metric sampler: builds the baseline history "is this unusual?" needs.

`is_it_unusual` compares a metric now against the same hour-of-week (or day-of-week) over
the previous weeks, read from `metric_samples`. Production runs nyc-dash alone, holding
the DuckDB file read-only, with no nyc-collect process, so that table never gained a row
and every comparison answered `insufficient_history`. This sampler closes the gap:

* every ``NYC_DASH_METRIC_INTERVAL_S`` (default 600 s; 0 turns it off) it computes the
  catalog metrics with `semantic.compute.current_samples`, from the same cached feeds the
  dashboard already serves (the feed warmer keeps them fresh), so it adds no upstream
  traffic beyond what the cache's TTLs already allow;
* writes the rows whose (key, value) changed since its last write as one Parquet part in
  the lock-free metric spool (`nyc_live.metric_spool`), which the baseline, history and
  catalog readers union with `metric_samples`;
* compacts finished days and prunes past ``NYC_DASH_METRIC_RETENTION_DAYS`` (default 63:
  the 8-week baseline window plus a week).

Once per data directory it also seeds daily history: the collector's Socrata backfill
(`nyc_collect.backfill`, server-side SoQL day aggregates, never row dumps) writes
``NYC_DASH_METRIC_BACKFILL_WEEKS`` (default 0 = off; 10 seeds ten weeks) of complete days of 311 and
collision metrics into the spool, labelled ``nyc-collect/backfill``. Those daily metrics can
then be graded the day this ships instead of six weeks later. Success leaves a
``backfill.json`` marker in the spool; a failure is retried at most hourly and reported in
``/api/health``. If nyc-collect is not installed the status says so; nothing is invented.

A metric whose feed is down is reported `Missing` by `current_samples` and simply not
written: a gap in history, never a zero. Rows are labelled ``collector="nyc-dash/live"``
so they are distinguishable from a real collector's. A baseline needs
``MIN_BASELINE_SAMPLES`` same-slot samples, so hourly metrics start grading after six
weeks of uptime and daily ones after six weeks of days; until then the answer stays an
honest `insufficient_history` that now says how many samples exist.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from nyc_live import metric_spool
from nyc_live.services import Services
from nyc_live.services.semantic.compute import current_samples
from nyc_live.services.semantic.metrics import MetricSample

log = logging.getLogger(__name__)

COLLECTOR = "nyc-dash/live"
DEFAULT_INTERVAL_S = 600.0
"""The tick: on prod at 18:29 UTC 2026-12-19 a tick (674 rows, backfill skipped) ran with
responses of 0.5-0.9 s; the outages that day tracked image builds on the VM."""
DEFAULT_STARTUP_DELAY_S = 180.0
DEFAULT_RETENTION_DAYS = 63
DEFAULT_BACKFILL_WEEKS = 0
"""Off by default: the one-time backfill ran with the 17:58 stall on the 1 GB VM. Prod's
spool already holds it (its marker is written). Set NYC_DASH_METRIC_BACKFILL_WEEKS=10 to
seed a fresh data directory, ideally outside peak hours."""
BACKFILL_MARKER = "backfill.json"
BACKFILL_RETRY = timedelta(hours=1)
MIN_INTERVAL_S = 60.0


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:
        log.warning("%s=%r is not a number; using %s", name, raw, default)
        return default


def _env_int(name: str, default: int, lo: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return max(lo, int(raw)) if raw else default
    except ValueError:
        log.warning("%s=%r is not an integer; using %s", name, raw, default)
        return default


@dataclass
class MetricSamplerStatus:
    state: str = "starting"  # starting | running | off
    message: str = ""
    interval_s: float = 0.0
    ticks: int = 0
    last_tick_at: str | None = None
    last_rows_computed: int = 0
    last_rows_written: int = 0
    last_missing: list[str] = field(default_factory=list)
    spool_dir: str = ""
    backfill: str = "not attempted"

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "last_missing": list(self.last_missing)}


_ACTIVE: dict[int, MetricSampler] = {}
_NOT_STARTED = {"state": "off", "message": "not started in this process"}


def status_for(services: Services) -> dict[str, Any]:
    """The sampler status for these `Services`, or "not started" (tests, demo, other tools)."""
    sampler = _ACTIVE.get(id(services))
    return sampler.status.as_dict() if sampler is not None else dict(_NOT_STARTED)


Key = tuple[str, str, str, datetime]


@dataclass
class _SpoolWriter:
    """The one `Store` method the backfill calls, writing to the spool instead."""

    spool_dir: Path
    at: datetime

    def upsert_metric_samples(self, rows: Any) -> int:
        rows = list(rows)
        metric_spool.write_part(self.spool_dir, rows, at=self.at)
        return len(rows)


@dataclass
class MetricSampler:
    services: Services
    interval_s: float = field(
        default_factory=lambda: _env_float("NYC_DASH_METRIC_INTERVAL_S", DEFAULT_INTERVAL_S)
    )
    startup_delay_s: float = field(
        default_factory=lambda: _env_float(
            "NYC_DASH_METRIC_STARTUP_DELAY_S", DEFAULT_STARTUP_DELAY_S
        )
    )
    retention_days: int = field(
        default_factory=lambda: _env_int("NYC_DASH_METRIC_RETENTION_DAYS", DEFAULT_RETENTION_DAYS)
    )
    backfill_weeks: int = field(
        default_factory=lambda: _env_int(
            "NYC_DASH_METRIC_BACKFILL_WEEKS", DEFAULT_BACKFILL_WEEKS, lo=0
        )
    )
    status: MetricSamplerStatus = field(default_factory=MetricSamplerStatus)
    _next_backfill_at: datetime | None = None
    _written: dict[Key, float] = field(default_factory=dict)
    _task: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        return self.interval_s > 0

    @property
    def spool_dir(self) -> Path:
        return self.services.settings.metric_spool_dir

    def _changed(self, samples: list[MetricSample]) -> list[MetricSample]:
        """Rows whose key is new or whose value moved since this process last wrote it."""
        out: list[MetricSample] = []
        for s in samples:
            key = (s.metric, s.scope_type, s.scope_id, s.ts)
            if self._written.get(key) != s.value:
                out.append(s)
        return out

    async def seed_history(self, at: datetime) -> None:
        """One-time Socrata backfill of daily metrics into the spool (see module docstring)."""
        marker = self.spool_dir / BACKFILL_MARKER
        if self.backfill_weeks <= 0:
            self.status.backfill = "off (NYC_DASH_METRIC_BACKFILL_WEEKS=0)"
            return
        if marker.exists():
            self.status.backfill = f"done earlier: {marker.read_text(encoding='utf-8')[:300]}"
            return
        if self._next_backfill_at is not None and at < self._next_backfill_at:
            return
        try:
            from nyc_collect.backfill import backfill  # noqa: PLC0415  (optional package)
        except ImportError:
            self.status.backfill = "unavailable: nyc-collect is not installed here"
            self.backfill_weeks = 0
            return
        self._next_backfill_at = at + BACKFILL_RETRY
        self.status.backfill = "running"
        writer = _SpoolWriter(self.spool_dir, at)
        report = await backfill(
            self.services.client,
            self.services.settings,
            writer,  # pyright: ignore[reportArgumentType]  (duck-typed: one method used)
            weeks=self.backfill_weeks,
        )
        summary = {
            "at": at.isoformat(),
            "weeks": self.backfill_weeks,
            "rows": report.metric_rows,
            "days": len(report.days),
            "requests": report.requests,
            "failures": report.failures,
        }
        if report.failures:
            self.status.backfill = (
                f"incomplete, retrying after {self._next_backfill_at.isoformat()}: "
                f"{json.dumps(report.failures)[:300]}"
            )
            return
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
        self.status.backfill = (
            f"done: {sum(report.metric_rows.values())} rows over {len(report.days)} days"
        )
        log.info("metric sampler backfill: %s", summary)

    async def tick(self, now: datetime | None = None) -> int:
        """Compute once and spool what changed. Returns the number of rows written."""
        at = now or datetime.now(UTC)
        try:
            await self.seed_history(at)
        except Exception as exc:  # upstream down, timeout: a gap, retried later
            log.warning("metric sampler backfill failed: %s", exc)
            self.status.backfill = f"failed, retrying hourly: {type(exc).__name__}: {exc}"[:300]
        samples, _provs, missing = await current_samples(self.services, collector=COLLECTOR)
        fresh = self._changed(samples)
        if fresh:
            await asyncio.to_thread(metric_spool.write_part, self.spool_dir, fresh, at=at)
            for s in fresh:
                self._written[(s.metric, s.scope_type, s.scope_id, s.ts)] = s.value
        # Only the current buckets can still change; forget older keys so memory stays flat.
        live = {(s.metric, s.scope_type, s.scope_id, s.ts) for s in samples}
        self._written = {k: v for k, v in self._written.items() if k in live}
        today = at.date()
        await asyncio.to_thread(metric_spool.compact, self.spool_dir, today)
        await asyncio.to_thread(metric_spool.prune, self.spool_dir, today, self.retention_days)
        st = self.status
        st.ticks += 1
        st.last_tick_at = at.isoformat()
        st.last_rows_computed = len(samples)
        st.last_rows_written = len(fresh)
        st.last_missing = sorted({f"{m.feed or 'unknown'}: {m.reason}" for m in missing})
        st.message = (
            f"{len(samples)} metric samples computed, {len(fresh)} new or changed written "
            f"on the last tick"
        )
        return len(fresh)

    async def _run(self) -> None:
        if self.startup_delay_s > 0:
            self.status.message = (
                f"waiting {self.startup_delay_s:g} s after startup before the first tick"
            )
            await asyncio.sleep(self.startup_delay_s)
        self.status.state = "running"
        interval = max(self.interval_s, MIN_INTERVAL_S)
        while True:
            started = time.monotonic()
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("metric sampler tick failed")
                self.status.message = f"last tick failed: {type(exc).__name__}: {exc}"
            await asyncio.sleep(max(1.0, interval - (time.monotonic() - started)))

    def start(self) -> None:
        self.status.interval_s = self.interval_s
        self.status.spool_dir = str(self.spool_dir)
        _ACTIVE[id(self.services)] = self
        if not self.enabled:
            self.status.state = "off"
            self.status.message = "switched off (NYC_DASH_METRIC_INTERVAL_S=0)"
            return
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="nyc-dash-metric-sampler")

    async def stop(self) -> None:
        _ACTIVE.pop(id(self.services), None)
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
