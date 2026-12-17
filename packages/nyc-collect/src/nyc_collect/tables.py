"""Rows for the four raw history tables (lane collect-A). Frozen signature."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from nyc_live.services.registry import Services

TableRows = dict[str, tuple[tuple[str, ...], list[Sequence[Any]]]]
"""table -> (columns, rows) ready for Store.insert_rows."""


async def snapshot_tables(services: Services) -> tuple[TableRows, dict[str, str]]:
    """bike_station_status, weather_observations, service_requests_311, subway_positions."""
    raise NotImplementedError
