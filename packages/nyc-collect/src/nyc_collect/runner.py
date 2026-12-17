"""The collection loop (lane collect-A). Frozen signatures."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from nyc_live.services.registry import Services
from nyc_live.store import Store


@dataclass
class TickReport:
    started_at: datetime
    metric_rows: int = 0
    events_appeared: int = 0
    events_cleared: int = 0
    table_rows: dict[str, int] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)  # source -> reason
    elapsed_s: float = 0.0


async def collect_once(services: Services, store: Store) -> TickReport:
    """One tick: metric samples, event appear/clear, raw history rows. Never raises on a
    single feed failure; failures are reported in the TickReport."""
    raise NotImplementedError


async def run(
    services: Services, store: Store, *, duration_s: float, interval_s: float = 300.0
) -> list[TickReport]:
    """Tick every `interval_s` (>= 60) until `duration_s` elapses; returns all reports."""
    raise NotImplementedError
