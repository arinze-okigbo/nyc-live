"""The collection loop (lane collect-A). Frozen signatures."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime

from nyc_collect.events import snapshot_items
from nyc_collect.tables import snapshot_tables
from nyc_live.contracts import now_utc
from nyc_live.services.registry import Services
from nyc_live.services.semantic.compute import current_samples
from nyc_live.store import Store

log = logging.getLogger(__name__)

MIN_INTERVAL_S = 60.0
LIVE_COLLECTOR = "nyc-collect/live"
REPLACE_TABLES = frozenset({"service_requests_311"})


@dataclass
class TickReport:
    started_at: datetime
    metric_rows: int = 0
    events_appeared: int = 0
    events_cleared: int = 0
    table_rows: dict[str, int] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)  # source -> reason
    elapsed_s: float = 0.0


def all_failed(report: TickReport) -> bool:
    """True when a tick recorded failures and wrote nothing at all."""
    wrote = (
        report.metric_rows
        or report.events_appeared
        or report.events_cleared
        or any(report.table_rows.values())
    )
    return bool(report.failures) and not wrote


async def collect_once(services: Services, store: Store) -> TickReport:
    """One tick: metric samples, event appear/clear, raw history rows. Never raises on a
    single feed failure; failures are reported in the TickReport."""
    t0 = time.monotonic()
    now = now_utc()
    report = TickReport(started_at=now)

    try:
        samples, _prov, missing = await current_samples(services, collector=LIVE_COLLECTOR)
        report.metric_rows = store.upsert_metric_samples(samples)
        for m in missing:
            report.failures[f"metrics:{m.feed or 'unknown'}"] = f"{m.reason}: {m.message}"
    except Exception as exc:
        log.exception("metric samples failed")
        report.failures["metrics"] = f"{type(exc).__name__}: {exc}"

    try:
        items, item_failures = await snapshot_items(services)
        for feed, reason in item_failures.items():
            report.failures[f"events:{feed.value}"] = reason
        for feed, feed_items in items.items():
            try:
                appeared, cleared = store.observe_city_events(feed.value, feed_items, now)
            except Exception as exc:
                log.exception("observe_city_events failed for %s", feed.value)
                report.failures[f"events:{feed.value}"] = f"{type(exc).__name__}: {exc}"
                continue
            report.events_appeared += appeared
            report.events_cleared += cleared
    except Exception as exc:
        log.exception("event snapshot failed")
        report.failures["events"] = f"{type(exc).__name__}: {exc}"

    try:
        tables, table_failures = await snapshot_tables(services)
        for table, reason in table_failures.items():
            report.failures[f"table:{table}"] = reason
        for table, (columns, rows) in tables.items():
            try:
                report.table_rows[table] = store.insert_rows(
                    table, columns, rows, replace=table in REPLACE_TABLES
                )
            except Exception as exc:
                log.exception("insert_rows failed for %s", table)
                report.failures[f"table:{table}"] = f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        log.exception("table snapshot failed")
        report.failures["tables"] = f"{type(exc).__name__}: {exc}"

    report.elapsed_s = time.monotonic() - t0
    log.info(
        "tick %s metrics=%d events=+%d/-%d tables=%s failures=%d elapsed=%.2fs",
        report.started_at.isoformat(),
        report.metric_rows,
        report.events_appeared,
        report.events_cleared,
        report.table_rows,
        len(report.failures),
        report.elapsed_s,
    )
    return report


async def run(
    services: Services, store: Store, *, duration_s: float, interval_s: float = 300.0
) -> list[TickReport]:
    """Tick every `interval_s` (>= 60) until `duration_s` elapses; returns all reports.

    Ticks are scheduled at t = 0, interval, 2*interval, ... <= duration_s, measured from
    the start of the run (so a slow tick does not push later ones back).
    """
    if interval_s < MIN_INTERVAL_S:
        raise ValueError(f"interval_s must be >= {MIN_INTERVAL_S:g}, got {interval_s:g}")
    start = time.monotonic()
    reports = [await collect_once(services, store)]
    k = 1
    while k * interval_s <= duration_s:
        await asyncio.sleep(max(0.0, start + k * interval_s - time.monotonic()))
        reports.append(await collect_once(services, store))
        k += 1
    return reports
