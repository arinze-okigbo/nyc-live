"""`/api/nyc_311/grid`: the full 311 snapshot binned into the frontend's cluster grid.

The binning is a line-for-line port of `gridClusters()` in `static/js/map-layers.js`
("City-tier aggregation"): a fixed screen-space grid of `CLUSTER_CELL_PX` pixels in
deck.gl's 512px-tile Web Mercator space at an integer zoom, one cell per
`floor(x/cell):floor(y/cell)`, the cluster at the members' centroid. Keeping the two
identical means a server cell and a client cluster at the same zoom are the same set of
records, so the page can swap one for the other without the numbers jumping.
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any

from nyc_live.contracts import Envelope

CLUSTER_CELL_PX = 80
"""Same constant as `CLUSTER_CELL_PX` in map-layers.js."""
MIN_ZOOM = 8
MAX_ZOOM = 16


def mercator_px(lon: float, lat: float, scale: float) -> tuple[float, float]:
    sin = math.sin(math.radians(lat))
    return (
        (lon + 180) / 360 * scale,
        (0.5 - math.log((1 + sin) / (1 - sin)) / (4 * math.pi)) * scale,
    )


Row = tuple[float | None, float | None, str, str | None]
"""(lon, lat, complaint_type, borough) of one 311 record."""


def rows_from_envelope(env: Envelope[Any]) -> list[Row]:
    if env.status == "error":
        return []
    return [(r.lon, r.lat, r.complaint_type, r.borough) for r in env.records]


def rows_from_json(data: dict[str, Any]) -> list[Row]:
    """The same rows from a recorded envelope's JSON (demo mode)."""
    if data.get("status") == "error":
        return []
    return [
        (r.get("lon"), r.get("lat"), r.get("complaint_type") or "", r.get("borough"))
        for r in data.get("records") or []
    ]


def grid_payload(
    meta: dict[str, Any], rows: list[Row], *, zoom: int, borough: str | None = None
) -> dict[str, Any]:
    """The grid answer. `meta` carries the envelope's feed/status/times/error verbatim.

    An error envelope has no rows, so `cells` is `[]`. `total_records` is the snapshot
    size after the borough filter (all of it, never a page); `located_records` is how
    many of those carry coordinates, and the cell counts sum to exactly that.
    """
    if borough is not None:
        rows = [r for r in rows if (r[3] or "").strip().upper() == borough]
    located = [r for r in rows if r[0] is not None and r[1] is not None]

    scale = 512 * 2**zoom
    cells: dict[tuple[int, int], dict[str, Any]] = {}
    for lon, lat, ctype, _ in located:
        assert lon is not None and lat is not None
        x, y = mercator_px(lon, lat, scale)
        key = (math.floor(x / CLUSTER_CELL_PX), math.floor(y / CLUSTER_CELL_PX))
        cell = cells.get(key)
        if cell is None:
            cell = {"lon": 0.0, "lat": 0.0, "count": 0, "types": Counter()}
            cells[key] = cell
        cell["lon"] += lon
        cell["lat"] += lat
        cell["count"] += 1
        cell["types"][ctype] += 1

    out = [
        {
            "lon": c["lon"] / c["count"],
            "lat": c["lat"] / c["count"],
            "count": c["count"],
            # most_common keeps first-seen order on ties, so the answer is deterministic
            "top_type": c["types"].most_common(1)[0][0],
        }
        for c in cells.values()
    ]
    return {
        **meta,
        "zoom": zoom,
        "total_records": len(rows),
        "located_records": len(located),
        "cells": out,
    }


def meta_from_envelope(env: Envelope[Any]) -> dict[str, Any]:
    def iso(t: Any) -> str | None:
        return t.isoformat() if t is not None else None

    return {
        "feed": env.feed.value,
        "status": env.status,
        "fetched_at": iso(env.fetched_at),
        "stale_after": iso(env.stale_after),
        "upstream_generated_at": iso(env.upstream_generated_at),
        "error": env.error.model_dump(mode="json") if env.error else None,
    }


def meta_from_json(data: dict[str, Any]) -> dict[str, Any]:
    return {
        k: data.get(k)
        for k in ("feed", "status", "fetched_at", "stale_after", "upstream_generated_at", "error")
    }
