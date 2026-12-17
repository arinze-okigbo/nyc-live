"""Semantic (agent question) layer. Shapes in `types`, metric names in `metrics`."""

from nyc_live.services.semantic.catalog import data_catalog, feed_health_report
from nyc_live.services.semantic.history import history_query
from nyc_live.services.semantic.now import city_now, near_me, what_changed
from nyc_live.services.semantic.transit import transit_status
from nyc_live.services.semantic.types import (
    SEMANTIC_VERSION,
    Missing,
    Provenance,
    Section,
    SemanticAnswer,
    build_answer,
)
from nyc_live.services.semantic.unusual import baseline, crowd_level, is_it_unusual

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
