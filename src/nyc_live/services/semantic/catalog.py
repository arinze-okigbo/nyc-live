"""data_catalog / feed_health_report (lane D). Frozen signatures; bodies by the lane."""

from __future__ import annotations

from nyc_live.services.registry import Services
from nyc_live.services.semantic.types import SemanticAnswer


def data_catalog(services: Services) -> SemanticAnswer:
    """Every feed, metric and warehouse table nyc-live knows, with coverage and freshness."""
    raise NotImplementedError


async def feed_health_report(services: Services, *, refresh: bool = False) -> SemanticAnswer:
    """Per-feed status; `refresh=True` fetches every feed first (respecting TTLs)."""
    raise NotImplementedError
