"""is_it_unusual / crowd_level / baselines (lane C). Frozen signatures."""

from __future__ import annotations

from datetime import datetime

from nyc_live.services.registry import Services
from nyc_live.services.semantic.metrics import Baseline, ScopeType
from nyc_live.services.semantic.types import SemanticAnswer
from nyc_live.store import Store


def baseline(
    store: Store,
    metric: str,
    scope_type: ScopeType,
    scope_id: str,
    at: datetime,
    *,
    weeks: int = 8,
) -> Baseline | None:
    """Same-slot baseline from metric_samples; None when no rows at all."""
    raise NotImplementedError


async def is_it_unusual(
    services: Services,
    *,
    metric: str | None = None,
    borough: str | None = None,
    at: datetime | None = None,
) -> SemanticAnswer:
    """Compare current values to same-slot baselines; default checks every metric."""
    raise NotImplementedError


async def crowd_level(
    services: Services,
    *,
    place: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    radius_m: float = 400.0,
) -> SemanticAnswer:
    """Camera-detection density near a place vs its usual level for this hour of week."""
    raise NotImplementedError
