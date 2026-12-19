"""BoundariesAdapter: geometry, interior point, count guard, locate, replay, live.

Fixtures (see tests/fixtures/civic/RECORD.md) are trimmed REAL responses recorded
2026-12-17 with the exact query the adapter sends. Trimming dropped whole rows only;
coordinates are untouched:

* ``boundaries_boroughs.json``: Socrata gthc-hcne, 2 of 5 rows -- Manhattan (code 1;
  36 polygons, one with a hole) and Staten Island (code 5; 4 polygons, concave).
* ``boundaries_ntas.json``: Socrata 9nt8-h7nd, 5 of 262 rows -- BK0101 Greenpoint,
  BK1891 Marine Park-Plumb Island and BK1893 Canarsie Park & Pier (both: area
  centroid of the largest polygon falls OUTSIDE it, so they exercise the chord
  fallback), MN0203 West Village (one hole), MN0303 East Village (7 polygons).

Because of the trim the production count guard (5 boroughs, 150-400 NTAs) rejects
the replayed set; replay tests that expect success lower the adapter's thresholds
explicitly, and one test asserts the default guard rejects it.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from nyc_live.config import Settings
from nyc_live.contracts import (
    DEFAULT_TTL,
    Boundary,
    BoundaryKind,
    ErrorKind,
    FeedName,
    FeedUnavailable,
)
from nyc_live.feeds.boundaries import (
    DATASET_BOROUGHS,
    DATASET_NTAS,
    BoundariesAdapter,
    geojson_multipolygon_to_latlon,
    locate,
    multipolygon_contains,
    parse_borough_row,
    parse_nta_row,
    polygon_area,
    polygon_centroid,
    polygon_contains,
    representative_point,
    validate_counts,
)
from nyc_live.feeds.socrata import soda_resource_url
from nyc_live.geo import in_nyc_bbox
from nyc_live.http import make_client

FIXTURES = Path(__file__).parent.parent / "fixtures" / "civic"

# Recorded response headers (2026-12-17) for the replay.
BOROUGHS_LAST_MODIFIED = "Mon, 02 Nov 2026 19:28:10 GMT"
NTAS_LAST_MODIFIED = "Mon, 02 Nov 2026 19:20:20 GMT"


def _load(name: str) -> Any:
    path = FIXTURES / name
    if not path.exists():
        pytest.skip(f"fixture not recorded yet: {path}")
    return json.loads(path.read_text())


def _borough_rows() -> list[dict[str, Any]]:
    return _load("boundaries_boroughs.json")


def _nta_rows() -> list[dict[str, Any]]:
    return _load("boundaries_ntas.json")


def _row(rows: list[dict[str, Any]], key: str, value: str) -> dict[str, Any]:
    return next(r for r in rows if r[key] == value)


def _all() -> list[Boundary]:
    return [parse_borough_row(r) for r in _borough_rows()] + [parse_nta_row(r) for r in _nta_rows()]


# ---------------------------------------------------------------------------
# GeoJSON (lon, lat) -> contract (lat, lon)
# ---------------------------------------------------------------------------


def test_geometry_swaps_to_lat_lon_and_keeps_every_ring() -> None:
    row = _row(_borough_rows(), "borocode", "5")
    geom = row["the_geom"]
    polygons = geojson_multipolygon_to_latlon(geom)
    assert len(polygons) == len(geom["coordinates"]) == 4
    for poly, raw_poly in zip(polygons, geom["coordinates"], strict=True):
        assert len(poly) == len(raw_poly)
        for ring, raw_ring in zip(poly, raw_poly, strict=True):
            assert ring == [(lat, lon) for lon, lat in raw_ring]  # exact, unrounded
    lon0, lat0 = geom["coordinates"][0][0][0]
    assert polygons[0][0][0] == (lat0, lon0)
    assert 40 < polygons[0][0][0][0] < 41 and -75 < polygons[0][0][0][1] < -73


def test_geometry_rejects_non_polygon() -> None:
    with pytest.raises(ValueError, match="MultiPolygon"):
        geojson_multipolygon_to_latlon({"type": "Point", "coordinates": [-74.0, 40.7]})


# ---------------------------------------------------------------------------
# holes
# ---------------------------------------------------------------------------


def test_holes_preserved_and_excluded() -> None:
    wv = parse_nta_row(_row(_nta_rows(), "nta2020", "MN0203"))
    holed = [p for p in wv.polygons if len(p) > 1]
    assert len(holed) == 1 and len(holed[0]) == 2  # exterior + one real hole
    exterior, hole = holed[0]
    # A point strictly inside the hole ring: inside the exterior, but not the polygon.
    in_hole = representative_point([[hole]])
    assert polygon_contains([exterior], *in_hole)
    assert not polygon_contains(holed[0], *in_hole)
    assert not multipolygon_contains(wv.polygons, *in_hole)
    # The Manhattan borough polygon carries the same hole (13 vertices) -- locate agrees.
    manhattan = parse_borough_row(_row(_borough_rows(), "borocode", "1"))
    assert [len(r) for p in manhattan.polygons if len(p) > 1 for r in p[1:]] == [len(hole)]
    assert locate(*in_hole, [manhattan, wv]) is None


def test_polygon_area_subtracts_holes() -> None:
    wv = parse_nta_row(_row(_nta_rows(), "nta2020", "MN0203"))
    poly = wv.polygons[0]
    assert polygon_area(poly) < polygon_area([poly[0]])


# ---------------------------------------------------------------------------
# representative point
# ---------------------------------------------------------------------------


def test_every_fixture_representative_point_is_inside() -> None:
    for b in _all():
        assert multipolygon_contains(b.polygons, b.lat, b.lon), b.id
        largest = max(b.polygons, key=polygon_area)
        assert polygon_contains(largest, b.lat, b.lon), b.id


@pytest.mark.parametrize("code", ["BK1891", "BK1893"])
def test_concave_nta_centroid_outside_uses_chord_fallback(code: str) -> None:
    """Real concave NTAs whose area centroid lies outside the shape (2 of 262 live)."""
    b = parse_nta_row(_row(_nta_rows(), "nta2020", code))
    largest = max(b.polygons, key=polygon_area)
    centroid = polygon_centroid(largest)
    assert centroid is not None
    assert not polygon_contains(largest, *centroid)  # the naive answer would be wrong
    assert (b.lat, b.lon) != centroid
    assert polygon_contains(largest, b.lat, b.lon)


def test_staten_island_concave_point_inside_main_island() -> None:
    si = parse_borough_row(_row(_borough_rows(), "borocode", "5"))
    largest = max(si.polygons, key=polygon_area)
    assert polygon_contains(largest, si.lat, si.lon)
    # Real landmarks: St. George ferry terminal is on land; New York Bay east of it is not.
    assert multipolygon_contains(si.polygons, 40.6437, -74.0736)
    assert not multipolygon_contains(si.polygons, 40.6437, -74.0400)


def test_representative_point_is_deterministic() -> None:
    row = _row(_nta_rows(), "nta2020", "BK1891")
    assert parse_nta_row(row) == parse_nta_row(copy.deepcopy(row))


# ---------------------------------------------------------------------------
# locate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lat", "lon", "expected"),
    [
        (40.7334, -74.0027, ("1", "MN0203")),  # Bleecker St & Christopher St
        (40.7265, -73.9815, ("1", "MN0303")),  # East Village
        (40.7302, -73.9543, (None, "BK0101")),  # Greenpoint; Brooklyn not in the fixture
        (40.6437, -74.0736, ("5", None)),  # St. George; no SI NTA in the fixture
        (40.7500, -74.0170, None),  # Hudson River
        (40.5000, -73.8500, None),  # Atlantic Ocean
    ],
)
def test_locate(lat: float, lon: float, expected: tuple[str | None, str | None] | None) -> None:
    result = locate(lat, lon, _all())
    if expected is None:
        assert result is None
        return
    assert result is not None
    borough, nta = result
    assert (borough.id if borough else None, nta.id if nta else None) == expected
    if borough:
        assert borough.kind is BoundaryKind.BOROUGH
    if nta:
        assert nta.kind is BoundaryKind.NTA


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------


def test_count_guard() -> None:
    boroughs = [parse_borough_row(r) for r in _borough_rows()]
    ntas = [parse_nta_row(r) for r in _nta_rows()]
    with pytest.raises(ValueError, match="borough codes"):
        validate_counts(boroughs, ntas)  # 2 of 5 boroughs
    with pytest.raises(ValueError, match="NTAs"):
        validate_counts(boroughs, ntas, borough_codes=frozenset({"1", "5"}))  # 5 < 150
    with pytest.raises(ValueError, match="borough codes"):
        validate_counts([*boroughs, boroughs[0]], ntas, borough_codes=frozenset({"1", "5"}))
    with pytest.raises(ValueError, match="duplicate"):
        validate_counts(boroughs, [*ntas, ntas[0]], borough_codes=frozenset({"1", "5"}), min_ntas=1)
    validate_counts(boroughs, ntas, borough_codes=frozenset({"1", "5"}), min_ntas=5)


def test_out_of_bbox_vertex_rejected() -> None:
    # In-test mutation of a real row: one vertex moved to London.
    row = copy.deepcopy(_row(_nta_rows(), "nta2020", "BK0101"))
    row["the_geom"]["coordinates"][0][0][3] = [-0.1278, 51.5074]
    with pytest.raises(ValueError, match="outside the NYC bbox"):
        parse_nta_row(row)


def test_missing_name_rejected() -> None:
    row = copy.deepcopy(_row(_nta_rows(), "nta2020", "BK0101"))
    row["ntaname"] = " "
    with pytest.raises(ValueError, match="ntaname"):
        parse_nta_row(row)


# ---------------------------------------------------------------------------
# adapter replay
# ---------------------------------------------------------------------------


def _adapter(
    settings: Settings, *, trimmed: bool = True
) -> tuple[BoundariesAdapter, httpx.AsyncClient]:
    client = make_client(settings)
    adapter = BoundariesAdapter(client=client, settings=settings)
    adapter.backoff_s = 0.0
    if trimmed:
        adapter.borough_codes = frozenset({"1", "5"})
        adapter.min_ntas = 5
    return adapter, client


def _mock(
    mock: respx.MockRouter,
    settings: Settings,
    *,
    boroughs: httpx.Response | None = None,
    ntas: httpx.Response | None = None,
) -> tuple[respx.Route, respx.Route]:
    b = mock.get(soda_resource_url(settings, DATASET_BOROUGHS)).mock(
        return_value=boroughs
        or httpx.Response(
            200,
            json=_borough_rows(),
            headers={"X-SODA2-Truth-Last-Modified": BOROUGHS_LAST_MODIFIED},
        )
    )
    n = mock.get(soda_resource_url(settings, DATASET_NTAS)).mock(
        return_value=ntas
        or httpx.Response(
            200, json=_nta_rows(), headers={"X-SODA2-Truth-Last-Modified": NTAS_LAST_MODIFIED}
        )
    )
    return b, n


async def test_replay_boundaries(settings: Settings) -> None:
    adapter, client = _adapter(settings)
    async with client, respx.mock(assert_all_called=True) as mock:
        b_route, n_route = _mock(mock, settings)
        snap = await adapter.fetch()
    assert snap.feed is FeedName.BOUNDARIES
    assert [r.id for r in snap.records] == [
        "1",
        "5",
        "BK0101",
        "BK1891",
        "BK1893",
        "MN0203",
        "MN0303",
    ]
    assert snap.stale_after - snap.fetched_at == DEFAULT_TTL[FeedName.BOUNDARIES]
    assert snap.upstream_generated_at is not None
    assert snap.upstream_generated_at.isoformat() == "2026-11-02T19:20:20+00:00"  # the older
    params = b_route.calls[0].request.url.params
    assert params["$select"] == "borocode,boroname,the_geom"
    assert params["$order"] == "borocode"
    assert n_route.calls[0].request.url.params["$select"] == "nta2020,ntaname,boroname,the_geom"
    assert "x-app-token" not in b_route.calls[0].request.headers
    for r in snap.records:
        assert in_nyc_bbox(r.lat, r.lon)
        assert multipolygon_contains(r.polygons, r.lat, r.lon)
    nta = next(r for r in snap.records if r.id == "MN0203")
    assert (nta.name, nta.borough, nta.kind) == ("West Village", "Manhattan", BoundaryKind.NTA)


async def test_replay_default_count_guard_rejects_trimmed_set(settings: Settings) -> None:
    adapter, client = _adapter(settings, trimmed=False)
    async with client, respx.mock() as mock:
        _mock(mock, settings)
        with pytest.raises(FeedUnavailable) as exc_info:
            await adapter.fetch()
    assert exc_info.value.kind is ErrorKind.UPSTREAM_PARSE
    assert "borough codes" in exc_info.value.message


async def test_app_token_sent_when_configured(settings: Settings) -> None:
    configured = settings.model_copy(update={"socrata_app_token": "tok-test"})
    adapter, client = _adapter(configured)
    async with client, respx.mock() as mock:
        b_route, n_route = _mock(mock, configured)
        await adapter.fetch()
    assert b_route.calls[0].request.headers["x-app-token"] == "tok-test"
    assert n_route.calls[0].request.headers["x-app-token"] == "tok-test"


async def test_one_dataset_down_fails_whole_feed(settings: Settings) -> None:
    adapter, client = _adapter(settings)
    # The 503 body is the one Socrata really returned for 9nt8-h7nd at 19:20:36 GMT today.
    down = httpx.Response(
        503,
        json={"message": "Service unavailable", "errorCode": "service-unavailable", "data": {}},
    )
    async with client, respx.mock() as mock:
        _mock(mock, settings, ntas=down)
        with pytest.raises(FeedUnavailable) as exc_info:
            await adapter.fetch()
    assert exc_info.value.kind is ErrorKind.UPSTREAM_HTTP
    assert exc_info.value.upstream_status == 503


async def test_404_is_not_found(settings: Settings) -> None:
    adapter, client = _adapter(settings)
    async with client, respx.mock() as mock:
        _mock(mock, settings, boroughs=httpx.Response(404, text="not found"))
        with pytest.raises(FeedUnavailable) as exc_info:
            await adapter.fetch()
    assert exc_info.value.kind is ErrorKind.NOT_FOUND


async def test_non_array_body_is_parse_error(settings: Settings) -> None:
    adapter, client = _adapter(settings)
    async with client, respx.mock() as mock:
        _mock(mock, settings, boroughs=httpx.Response(200, json={"error": True}))
        with pytest.raises(FeedUnavailable) as exc_info:
            await adapter.fetch()
    assert exc_info.value.kind is ErrorKind.UPSTREAM_PARSE


# ---------------------------------------------------------------------------
# live
# ---------------------------------------------------------------------------


@pytest.mark.live
async def test_live_boundaries(settings: Settings) -> None:
    async with make_client(settings) as client:
        snap = await BoundariesAdapter(client=client, settings=settings).fetch()
    boroughs = [r for r in snap.records if r.kind is BoundaryKind.BOROUGH]
    ntas = [r for r in snap.records if r.kind is BoundaryKind.NTA]
    assert sorted(b.id for b in boroughs) == ["1", "2", "3", "4", "5"]
    assert 150 <= len(ntas) <= 400
    for r in snap.records:
        assert multipolygon_contains(r.polygons, r.lat, r.lon), r.id
    result = locate(40.7334, -74.0027, snap.records)  # Bleecker St & Christopher St
    assert result is not None
    borough, nta = result
    assert borough is not None and borough.name == "Manhattan"
    assert nta is not None and nta.id == "MN0203"
