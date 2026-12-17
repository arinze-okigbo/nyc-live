"""city_now / near_me / what_changed (lane B). Frozen signatures; bodies by the lane."""

from __future__ import annotations

from datetime import datetime

from nyc_live.services.registry import Services
from nyc_live.services.semantic.types import SemanticAnswer


async def city_now(services: Services, *, borough: str | None = None) -> SemanticAnswer:
    """What is happening in NYC (or one borough) right now, one section per domain."""
    raise NotImplementedError


async def near_me(
    services: Services, *, lat: float, lon: float, radius_m: float = 800.0
) -> SemanticAnswer:
    """Everything live within radius of a point, nearest first per section."""
    raise NotImplementedError


async def what_changed(
    services: Services,
    *,
    since: datetime | None = None,
    minutes: int = 60,
    borough: str | None = None,
) -> SemanticAnswer:
    """What appeared, started or cleared since `since` (default now - minutes)."""
    raise NotImplementedError
