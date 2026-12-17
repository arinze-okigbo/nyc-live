"""Live metric computation (lane C). Shared by is_it_unusual (now) and Phase 4 collectors."""

from __future__ import annotations

from collections.abc import Iterable

from nyc_live.services.registry import Services
from nyc_live.services.semantic.metrics import MetricSample
from nyc_live.services.semantic.types import Missing, Provenance


async def current_samples(
    services: Services, metrics: Iterable[str] | None = None, *, collector: str = "semantic"
) -> tuple[list[MetricSample], list[Provenance], list[Missing]]:
    """Compute samples for `metrics` (default: all live-computable) from current feeds.

    Daily metrics derived from lagged feeds (311, collisions) are computed for the newest
    complete published day, never for a partial today. Metrics whose feed is down come
    back as `Missing`, never as zero.
    """
    raise NotImplementedError
