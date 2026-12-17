"""Socrata backfill into metric_samples (lane collect-B). Frozen signatures."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import httpx

from nyc_live.config import Settings
from nyc_live.store import Store

BACKFILL_COLLECTOR = "nyc-collect/backfill"
DEFAULT_WEEKS = 10


@dataclass
class BackfillReport:
    metric_rows: dict[str, int] = field(default_factory=dict)  # metric -> rows written
    days: list[date] = field(default_factory=list)
    requests: int = 0
    failures: dict[str, str] = field(default_factory=dict)


async def backfill(
    client: httpx.AsyncClient,
    settings: Settings,
    store: Store,
    *,
    weeks: int = DEFAULT_WEEKS,
    end: date | None = None,
) -> BackfillReport:
    """Daily nyc311.requests (city, borough, borough_category top-N) and collisions.crashes /
    collisions.injured (city, borough) for complete days in [end - weeks, end)."""
    raise NotImplementedError
