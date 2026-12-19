"""Semantic (agent question) layer. Shapes in `types`, metric names in `metrics`.

Tool functions are exported lazily (PEP 562) so that modules the tools depend on, such as
`nyc_live.services.places`, can import `semantic.types` without a circular import.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from nyc_live.services.semantic.types import (
    SEMANTIC_VERSION,
    Missing,
    Provenance,
    Section,
    SemanticAnswer,
    build_answer,
)

if TYPE_CHECKING:
    from nyc_live.services.semantic.catalog import data_catalog, feed_health_report
    from nyc_live.services.semantic.history import history_query
    from nyc_live.services.semantic.now import city_now, near_me, what_changed
    from nyc_live.services.semantic.transit import transit_status
    from nyc_live.services.semantic.unusual import baseline, crowd_level, is_it_unusual

_LAZY: dict[str, str] = {
    "data_catalog": "catalog",
    "feed_health_report": "catalog",
    "history_query": "history",
    "city_now": "now",
    "near_me": "now",
    "what_changed": "now",
    "transit_status": "transit",
    "baseline": "unusual",
    "crowd_level": "unusual",
    "is_it_unusual": "unusual",
}


def __getattr__(name: str) -> Any:
    mod = _LAZY.get(name)
    if mod is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{mod}"), name)
    globals()[name] = value
    return value


__all__ = [
    "SEMANTIC_VERSION",
    "Missing",
    "Provenance",
    "Section",
    "SemanticAnswer",
    "baseline",
    "build_answer",
    "city_now",
    "crowd_level",
    "data_catalog",
    "feed_health_report",
    "history_query",
    "is_it_unusual",
    "near_me",
    "transit_status",
    "what_changed",
]
