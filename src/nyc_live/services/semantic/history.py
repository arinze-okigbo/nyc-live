"""Typed history_query (lane C). Replaces raw-SQL query_warehouse; takes no SQL."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from nyc_live.services.registry import Services
from nyc_live.services.semantic.metrics import ScopeType
from nyc_live.services.semantic.types import SemanticAnswer

Bucket = Literal["hour", "day", "week"]
Agg = Literal["avg", "sum", "min", "max", "count", "median"]

MAX_ROWS = 2000
MAX_SPAN_DAYS = 400


def history_query(
    services: Services,
    *,
    metric: str,
    scope_type: ScopeType = "city",
    scope_id: str = "nyc",
    start: datetime | None = None,
    end: datetime | None = None,
    bucket: Bucket = "hour",
    agg: Agg = "avg",
    limit: int = 500,
) -> SemanticAnswer:
    """Bucketed series from metric_samples. Identifiers enumerated, values bound."""
    raise NotImplementedError
