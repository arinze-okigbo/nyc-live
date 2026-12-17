"""Borough and NTA 2020 boundary polygons (contracts 0.2.0 ``FeedName.BOUNDARIES``).

Two Socrata datasets on ``settings.socrata_base``, fetched concurrently:

* ``gthc-hcne`` Borough Boundaries: ``borocode``, ``boroname``, ``the_geom``.
* ``9nt8-h7nd`` 2020 Neighborhood Tabulation Areas: ``nta2020``, ``ntaname``,
  ``boroname``, ``the_geom``.

(Column names verified live 2026-12-17 from ``X-SODA2-Fields``; ``the_geom`` is
``multipolygon`` in ``X-SODA2-Types``.) ``X-App-Token`` is sent only when
``SOCRATA_APP_TOKEN`` is set, via ``socrata.soda_headers``.

Geometry is GeoJSON (lon, lat); the contract wants (lat, lon). Every polygon and
every ring is kept, coordinates are not simplified or rounded, and the first ring
of each polygon stays the exterior.

``Boundary.lat``/``lon`` must be INSIDE the shape, so it is computed here without
shapely (not a dependency): the area-weighted centroid of the largest polygon
(holes subtracted); if that falls outside (a concave or holed shape), the midpoint
of the widest horizontal chord through that polygon's mid-latitude. Both are
deterministic, and the result is verified with an even-odd ray-casting
point-in-polygon that honours holes. Coordinates are treated as planar degrees,
which is fine for inside/outside tests at city scale.

Validation is all-or-nothing: the five borough codes exactly, between
``MIN_NTAS`` and ``MAX_NTAS`` NTAs (262 live), and every vertex inside the padded
NYC bbox. Anything else is an upstream fault and raises ``FeedUnavailable``; a
partial boundary set is never returned.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from pydantic import ValidationError

from nyc_live.config import Settings
from nyc_live.contracts import (
    DEFAULT_TTL,
    Boundary,
    BoundaryKind,
    ErrorKind,
    FeedName,
    FeedUnavailable,
    Snapshot,
    now_utc,
)
from nyc_live.feeds.socrata import soda_headers, soda_resource_url
from nyc_live.geo import in_nyc_bbox
from nyc_live.http import RateLimiter, get_with_retry

log = logging.getLogger(__name__)

FEED = FeedName.BOUNDARIES

DATASET_BOROUGHS = "gthc-hcne"
DATASET_NTAS = "9nt8-h7nd"

SODA_LIMIT = 5000
"""``$limit`` for both datasets (5 and 262 rows live). A full page means the dataset
grew past anything sane for reference geometry and is treated as a fault."""

EXPECTED_BOROUGH_CODES: frozenset[str] = frozenset({"1", "2", "3", "4", "5"})
MIN_NTAS = 150
MAX_NTAS = 400
"""262 NTAs live on 2026-12-17. Outside this range the upstream is broken, not redrawn."""

LatLon = tuple[float, float]
Ring = list[LatLon]
Polygon = list[Ring]


# ---------------------------------------------------------------------------
# Geometry (pure; planar in degrees, (lat, lon) order throughout)
# ---------------------------------------------------------------------------


def geojson_multipolygon_to_latlon(geom: object) -> list[Polygon]:
    """GeoJSON ``MultiPolygon``/``Polygon`` (lon, lat) -> contract polygons of (lat, lon) rings.

    Keeps every polygon and every ring in upstream order; values are not rounded.
    Raises ValueError on any shape problem.
    """
    if not isinstance(geom, Mapping):
        raise ValueError("geometry is not an object")
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if gtype == "Polygon":
        coords = [coords]
    elif gtype != "MultiPolygon":
        raise ValueError(f"expected MultiPolygon geometry, got {gtype!r}")
    if not isinstance(coords, list) or not coords:
        raise ValueError("geometry has no polygons")
    polygons: list[Polygon] = []
    for poly in coords:
        if not isinstance(poly, list) or not poly:
            raise ValueError("polygon has no rings")
        rings: Polygon = []
        for ring in poly:
            if not isinstance(ring, list) or len(ring) < 4:
                raise ValueError("ring has fewer than 4 positions")
            out: Ring = []
            for pos in ring:
                if not isinstance(pos, list) or len(pos) < 2:
                    raise ValueError("position is not [lon, lat]")
                lon, lat = pos[0], pos[1]
                if not all(
                    isinstance(v, int | float) and not isinstance(v, bool) for v in (lon, lat)
                ):
                    raise ValueError(f"non-numeric position {pos!r}")
                out.append((float(lat), float(lon)))
            rings.append(out)
        polygons.append(rings)
    return polygons


def _ring_contains(ring: Sequence[LatLon], lat: float, lon: float) -> bool:
    """Even-odd ray cast (ray towards +lon). Half-open edge rule, so vertices count once."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        lat_i, lon_i = ring[i]
        lat_j, lon_j = ring[j]
        if (lat_i > lat) != (lat_j > lat):
            cross_lon = lon_i + (lat - lat_i) * (lon_j - lon_i) / (lat_j - lat_i)
            if lon < cross_lon:
                inside = not inside
        j = i
    return inside


def polygon_contains(polygon: Sequence[Sequence[LatLon]], lat: float, lon: float) -> bool:
    """True if (lat, lon) is inside the exterior ring and outside every hole."""
    if not polygon or not _ring_contains(polygon[0], lat, lon):
        return False
    return not any(_ring_contains(hole, lat, lon) for hole in polygon[1:])


def multipolygon_contains(
    polygons: Sequence[Sequence[Sequence[LatLon]]], lat: float, lon: float
) -> bool:
    return any(polygon_contains(poly, lat, lon) for poly in polygons)


def _ring_area_moments(ring: Sequence[LatLon]) -> tuple[float, float, float]:
    """Shoelace in (x=lon, y=lat): (signed area, sum for cx, sum for cy)."""
    a = cx = cy = 0.0
    n = len(ring)
    for i in range(n):
        y0, x0 = ring[i]
        y1, x1 = ring[(i + 1) % n]
        cross = x0 * y1 - x1 * y0
        a += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    return a / 2.0, cx, cy


def polygon_area(polygon: Sequence[Sequence[LatLon]]) -> float:
    """Exterior area minus hole areas, in square degrees (winding-independent)."""
    ext = abs(_ring_area_moments(polygon[0])[0])
    return ext - sum(abs(_ring_area_moments(h)[0]) for h in polygon[1:])


def polygon_centroid(polygon: Sequence[Sequence[LatLon]]) -> LatLon | None:
    """Area-weighted centroid with holes subtracted; None for a degenerate polygon."""
    total_a = total_cx = total_cy = 0.0
    for idx, ring in enumerate(polygon):
        a, cx, cy = _ring_area_moments(ring)
        # Normalise orientation: exterior counts positive, holes negative.
        sign = 1.0 if (a >= 0) == (idx == 0) else -1.0
        total_a += sign * a
        total_cx += sign * cx
        total_cy += sign * cy
    if abs(total_a) < 1e-15:
        return None
    return (total_cy / (6.0 * total_a), total_cx / (6.0 * total_a))


def _widest_chord_midpoint(polygon: Sequence[Sequence[LatLon]], lat: float) -> LatLon | None:
    """Midpoint of the widest interior span of the horizontal line at ``lat``."""
    crossings: list[float] = []
    for ring in polygon:
        n = len(ring)
        for i in range(n):
            lat_i, lon_i = ring[i]
            lat_j, lon_j = ring[i - 1]
            if (lat_i > lat) != (lat_j > lat):
                crossings.append(lon_i + (lat - lat_i) * (lon_j - lon_i) / (lat_j - lat_i))
    if len(crossings) < 2 or len(crossings) % 2:
        return None
    crossings.sort()
    best: tuple[float, float] | None = None
    for k in range(0, len(crossings), 2):
        lo, hi = crossings[k], crossings[k + 1]
        if hi > lo and (best is None or hi - lo > best[1] - best[0]):
            best = (lo, hi)
    if best is None:
        return None
    return (lat, (best[0] + best[1]) / 2.0)


def representative_point(polygons: Sequence[Sequence[Sequence[LatLon]]]) -> LatLon:
    """A deterministic point guaranteed inside the largest polygon (holes honoured).

    1. Area-weighted centroid of the largest polygon, if it is inside.
    2. Otherwise the midpoint of the widest horizontal chord at the polygon's
       mid-latitude; if that line is degenerate (passes exactly through a vertex
       in a way that yields no span), latitudes at 1/4, 3/4, 1/8, ... of the
       exterior's extent are tried in a fixed order.
    Raises ValueError if no interior point is found (never returns an outside point).
    """
    if not polygons:
        raise ValueError("no polygons")
    largest = max(polygons, key=polygon_area)
    centroid = polygon_centroid(largest)
    if centroid is not None and polygon_contains(largest, *centroid):
        return centroid
    lats = [p[0] for p in largest[0]]
    lo, hi = min(lats), max(lats)
    for frac in (0.5, 0.25, 0.75, 0.375, 0.625, 0.125, 0.875):
        point = _widest_chord_midpoint(largest, lo + (hi - lo) * frac)
        if point is not None and polygon_contains(largest, *point):
            return point
    raise ValueError("could not find an interior point for the polygon")


def _bbox(polygons: Iterable[Sequence[Sequence[LatLon]]]) -> tuple[float, float, float, float]:
    lats: list[float] = []
    lons: list[float] = []
    for poly in polygons:
        for lat, lon in poly[0]:
            lats.append(lat)
            lons.append(lon)
    return min(lats), min(lons), max(lats), max(lons)


def locate(
    lat: float, lon: float, boundaries: Iterable[Boundary]
) -> tuple[Boundary | None, Boundary | None] | None:
    """Which borough and NTA contain (lat, lon)? Pure, no I/O.

    Returns ``(borough, nta)`` -- each the containing ``Boundary`` or None when no
    boundary of that kind contains the point (e.g. only NTAs were passed in, or the
    point falls in a sliver the two datasets draw differently) -- or None when
    nothing contains it at all (water, outside the city). The first containing
    boundary of each kind wins; the city's datasets do not overlap within a kind.
    Linear scan with a bbox prefilter: fine for 267 boundaries per call; index it
    if a caller locates in bulk.
    """
    borough: Boundary | None = None
    nta: Boundary | None = None
    for b in boundaries:
        if (b.kind is BoundaryKind.BOROUGH and borough is not None) or (
            b.kind is BoundaryKind.NTA and nta is not None
        ):
            continue
        min_lat, min_lon, max_lat, max_lon = _bbox(b.polygons)
        if not (min_lat <= lat <= max_lat and min_lon <= lon <= max_lon):
            continue
        if multipolygon_contains(b.polygons, lat, lon):
            if b.kind is BoundaryKind.BOROUGH:
                borough = b
            else:
                nta = b
        if borough is not None and nta is not None:
            break
    if borough is None and nta is None:
        return None
    return borough, nta


# ---------------------------------------------------------------------------
# Row mapping and validation
# ---------------------------------------------------------------------------


def _required_str(row: Mapping[str, Any], key: str) -> str:
    raw = row.get(key)
    text = str(raw).strip() if raw is not None else ""
    if not text:
        raise ValueError(f"row has no `{key}`")
    return text


def _check_in_bbox(polygons: list[Polygon], label: str) -> None:
    for poly in polygons:
        for ring in poly:
            for lat, lon in ring:
                if not in_nyc_bbox(lat, lon):
                    raise ValueError(f"{label}: vertex ({lat}, {lon}) is outside the NYC bbox")


def _build(
    kind: BoundaryKind, boundary_id: str, name: str, borough: str | None, geom: object
) -> Boundary:
    label = f"{kind.value} {boundary_id}"
    polygons = geojson_multipolygon_to_latlon(geom)
    _check_in_bbox(polygons, label)
    lat, lon = representative_point(polygons)
    return Boundary(
        lat=lat, lon=lon, kind=kind, id=boundary_id, name=name, borough=borough, polygons=polygons
    )


def parse_borough_row(row: Mapping[str, Any]) -> Boundary:
    name = _required_str(row, "boroname")
    return _build(
        BoundaryKind.BOROUGH, _required_str(row, "borocode"), name, name, row.get("the_geom")
    )


def parse_nta_row(row: Mapping[str, Any]) -> Boundary:
    return _build(
        BoundaryKind.NTA,
        _required_str(row, "nta2020"),
        _required_str(row, "ntaname"),
        _required_str(row, "boroname"),
        row.get("the_geom"),
    )


def validate_counts(
    boroughs: Sequence[Boundary],
    ntas: Sequence[Boundary],
    *,
    borough_codes: frozenset[str] = EXPECTED_BOROUGH_CODES,
    min_ntas: int = MIN_NTAS,
    max_ntas: int = MAX_NTAS,
) -> None:
    """Raise ValueError unless the boundary set is whole: every borough once, a sane NTA count."""
    codes = [b.id for b in boroughs]
    if sorted(codes) != sorted(borough_codes):
        raise ValueError(
            f"expected borough codes {sorted(borough_codes)}, got {sorted(codes)} "
            f"({len(codes)} rows)"
        )
    if not (min_ntas <= len(ntas) <= max_ntas):
        raise ValueError(f"expected {min_ntas}-{max_ntas} NTAs, got {len(ntas)}")
    nta_ids = [b.id for b in ntas]
    if len(set(nta_ids)) != len(nta_ids):
        raise ValueError("duplicate NTA codes")


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class BoundariesAdapter:
    name: FeedName = FEED
    backoff_s: float = 0.5

    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings
        self.ttl: timedelta = DEFAULT_TTL[self.name]
        self._limiter = RateLimiter(self.ttl)
        # Overridable only so offline tests can replay a trimmed fixture.
        self.borough_codes: frozenset[str] = EXPECTED_BOROUGH_CODES
        self.min_ntas: int = MIN_NTAS
        self.max_ntas: int = MAX_NTAS

    def is_configured(self) -> bool:
        return True

    @property
    def boroughs_url(self) -> str:
        return soda_resource_url(self._settings, DATASET_BOROUGHS)

    @property
    def ntas_url(self) -> str:
        return soda_resource_url(self._settings, DATASET_NTAS)

    @property
    def source_url(self) -> str:
        return self.ntas_url

    async def fetch(self) -> Snapshot[Boundary]:
        await self._limiter.wait(self.name.value)
        try:
            return await self._fetch_once()
        except BaseException:
            self._limiter.forget(self.name.value)
            raise

    async def _get_rows(
        self, url: str, select: str, order: str
    ) -> tuple[list[dict[str, Any]], datetime | None]:
        resp = await get_with_retry(
            self._client,
            url,
            feed=self.name,
            retries=self._settings.http_retries,
            params={"$select": select, "$order": order, "$limit": SODA_LIMIT},
            headers=soda_headers(self._settings),
            backoff_s=self.backoff_s,
        )
        try:
            body = resp.json()
        except ValueError as exc:
            raise FeedUnavailable(
                self.name,
                f"non-JSON body from {url}: {exc}",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=url,
                upstream_status=resp.status_code,
            ) from exc
        if not isinstance(body, list) or not all(isinstance(r, dict) for r in body):
            raise FeedUnavailable(
                self.name,
                f"expected a JSON array of objects from {url}",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=url,
                upstream_status=resp.status_code,
            )
        if len(body) >= SODA_LIMIT:
            raise FeedUnavailable(
                self.name,
                f"{url} returned a full page of {len(body)} rows; refusing a possibly partial set",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=url,
            )
        return body, _last_modified(resp)

    async def _fetch_once(self) -> Snapshot[Boundary]:
        started = time.perf_counter()
        fetched_at = now_utc()
        (boro_rows, boro_lm), (nta_rows, nta_lm) = await asyncio.gather(
            self._get_rows(self.boroughs_url, "borocode,boroname,the_geom", "borocode"),
            self._get_rows(self.ntas_url, "nta2020,ntaname,boroname,the_geom", "nta2020"),
        )
        current_url = self.boroughs_url
        try:
            boroughs = [parse_borough_row(r) for r in boro_rows]
            current_url = self.ntas_url
            ntas = [parse_nta_row(r) for r in nta_rows]
            validate_counts(
                boroughs,
                ntas,
                borough_codes=self.borough_codes,
                min_ntas=self.min_ntas,
                max_ntas=self.max_ntas,
            )
        except (ValidationError, ValueError, TypeError) as exc:
            raise FeedUnavailable(
                self.name,
                f"boundaries rejected: {exc}",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=current_url,
            ) from exc
        modified = [d for d in (boro_lm, nta_lm) if d is not None]
        return Snapshot[Boundary](
            feed=self.name,
            fetched_at=fetched_at,
            stale_after=fetched_at + self.ttl,
            source_url=self.source_url,
            records=[*boroughs, *ntas],
            # The older of the two datasets' Last-Modified: the set is as current as its
            # stalest half.
            upstream_generated_at=min(modified) if modified else None,
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
        )


def _last_modified(resp: httpx.Response) -> datetime | None:
    raw = resp.headers.get("X-SODA2-Truth-Last-Modified") or resp.headers.get("Last-Modified")
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        log.warning("boundaries: unparseable Last-Modified %r", raw)
        return None
    return parsed if parsed.tzinfo is not None else None


__all__ = [
    "DATASET_BOROUGHS",
    "DATASET_NTAS",
    "EXPECTED_BOROUGH_CODES",
    "MAX_NTAS",
    "MIN_NTAS",
    "BoundariesAdapter",
    "geojson_multipolygon_to_latlon",
    "locate",
    "multipolygon_contains",
    "parse_borough_row",
    "parse_nta_row",
    "polygon_area",
    "polygon_centroid",
    "polygon_contains",
    "representative_point",
    "validate_counts",
]
