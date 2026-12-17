"""transit_status (lane D). Frozen signature; body by the lane."""

from __future__ import annotations

from typing import Literal

from nyc_live.services.registry import Services
from nyc_live.services.semantic.types import SemanticAnswer

TransitMode = Literal["all", "subway", "rail", "ferry", "bus"]


async def transit_status(
    services: Services, *, mode: TransitMode = "all", line: str | None = None
) -> SemanticAnswer:
    """Per-line / per-agency service status from live feeds."""
    raise NotImplementedError
