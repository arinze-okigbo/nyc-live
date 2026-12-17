"""Retention and Parquet archival (lane collect-A). Frozen signature."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from nyc_live.store import Store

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
    raise NotImplementedError
