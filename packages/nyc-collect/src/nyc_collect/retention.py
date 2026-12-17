"""Retention and Parquet archival (lane collect-A). Frozen signature."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from nyc_live.contracts import PARQUET_ARCHIVE_TABLES
from nyc_live.store import HISTORY_TIME_COLUMN, Store

log = logging.getLogger(__name__)

RETENTION_DAYS: dict[str, int] = {
    "subway_positions": 7,  # raw, ~2M rows/day; archived daily to Parquet first
    "bike_station_status": 30,
    "weather_observations": 400,
    "service_requests_311": 400,
    "metric_samples": 800,  # baselines need >= 8 weeks; keep two years
    "city_events_log": 400,
}


@dataclass
class RetentionReport:
    archived: dict[str, list[Path]] = field(default_factory=dict)
    deleted: dict[str, int] = field(default_factory=dict)


def apply_retention(store: Store, archive_dir: Path, *, now: datetime) -> RetentionReport:
    """Archive each complete UTC day past retention (archivable tables), then delete it."""
    report = RetentionReport()
    now_u = now.astimezone(UTC)
    for table, days in RETENTION_DAYS.items():
        cutoff = (now_u - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
        if table in PARQUET_ARCHIVE_TABLES:
            col = HISTORY_TIME_COLUMN[table]
            rows = store.execute(
                f"SELECT DISTINCT CAST({col} AT TIME ZONE 'UTC' AS DATE) AS d "
                f"FROM {table} WHERE {col} < ? ORDER BY d",
                [cutoff],
            )
            paths: list[Path] = []
            for (d,) in rows:
                day: date = d
                paths.append(_archive_without_clobber(store, table, day, archive_dir))
            if paths:
                report.archived[table] = paths
        report.deleted[table] = store.delete_older_than(table, cutoff)
        log.info(
            "retention %s: cutoff=%s deleted=%d", table, cutoff.isoformat(), report.deleted[table]
        )
    return report


def _archive_without_clobber(store: Store, table: str, day: date, archive_dir: Path) -> Path:
    """Archive a day; if that day already has a file, write the late rows as a numbered part.

    Rows can arrive for a day after it was archived (a backfill, a late poll). They are
    archived as ``<day>.<n>.parquet`` before the delete, so nothing is dropped unarchived.
    """
    final = archive_dir / table / f"{day.isoformat()}.parquet"
    if not final.exists():
        return store.archive_day(table, day, archive_dir)
    staging = archive_dir / ".staging"
    written = store.archive_day(table, day, staging)
    n = 1
    while (part := archive_dir / table / f"{day.isoformat()}.{n}.parquet").exists():
        n += 1
    return written.replace(part)
