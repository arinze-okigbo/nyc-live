"""services.places: resolve_place and locate_point.

Boundary polygons are real: `tests/fixtures/civic/boundaries_*.json` (trimmed copies of the
upstream responses) parsed with the production row parsers. Stations, cameras and Citi Bike
stations are hand-built inputs (labelled below) because their names are what the ranking
logic is exercised on; they are not presented as upstream data.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from nyc_live.cache import CachedFeed, FeedRegistry
from nyc_live.config import Settings
from nyc_live.contracts import (
    BikeStation,
    Boundary,
    Camera,
    CameraFrame,
    CameraSource,
    FeedName,
    SubwayStop,
)
from nyc_live.feeds.boundaries import parse_borough_row, parse_nta_row
from nyc_live.services.places import (
    collapse_stations,
    locate_point,
    normalize,
    resolve_place,
)
from nyc_live.services.registry import Services
from tests.mcp.conftest import DownAdapter, StaticAdapter

FIXTURES = Path(__file__).parent.parent / "fixtures" / "civic"


@functools.cache
def _parsed_boundaries() -> tuple[Boundary, ...]:
    boros = json.loads((FIXTURES / "boundaries_boroughs.json").read_text())
    ntas = json.loads((FIXTURES / "boundaries_ntas.json").read_text())
    return (*(parse_borough_row(r) for r in boros), *(parse_nta_row(r) for r in ntas))


def real_boundaries() -> list[Boundary]:
    return list(_parsed_boundaries())


class _NoFrames:
    async def get_frame(self, camera_id: str) -> CameraFrame:  # pragma: no cover
        raise AssertionError("frames are not used by place/semantic tests")


def make_services(settings: Settings, adapters: list[Any], store: Any = None) -> Services:
    registry = FeedRegistry(CachedFeed(a) for a in adapters)
    return Services(
        settings=settings,
        client=httpx.AsyncClient(),
        registry=registry,
        frames=_NoFrames(),
        store=store,
    )


def by_name(boundaries: list[Boundary], name: str) -> Boundary:
    return next(b for b in boundaries if b.name == name)


# --- hand-built inputs (labelled): real-looking GTFS names, platform-level duplicates ---------
def stops() -> list[SubwayStop]:
    def st(stop_id: str, name: str, lat: float, lon: float, parent: str | None, routes: list[str]):
        return SubwayStop(
            stop_id=stop_id, name=name, lat=lat, lon=lon, parent_station=parent, routes=routes
        )

    return [
        st("127", "Times Sq-42 St", 40.75529, -73.987495, None, ["1", "2", "3"]),
        st("127N", "Times Sq-42 St", 40.75529, -73.987495, "127", ["1", "2", "3"]),
        st("127S", "Times Sq-42 St", 40.75529, -73.987495, "127", ["1", "2", "3"]),
        st("631", "Grand Central-42 St", 40.751776, -73.976848, None, ["4", "5", "6"]),
        st("631N", "Grand Central-42 St", 40.751776, -73.976848, "631", ["4", "5", "6"]),
        st("R20", "14 St-Union Sq", 40.735736, -73.990568, None, ["4", "5", "6", "L", "N"]),
        st("A28", "34 St-Penn Station", 40.752287, -73.993391, None, ["A", "C", "E"]),
        st("128", "34 St-Penn Station", 40.750373, -73.991057, None, ["1", "2", "3"]),
        st("D24", "Atlantic Av-Barclays Ctr", 40.683666, -73.97881, None, ["B", "D", "N", "Q"]),
        st("142", "World Trade Center", 40.712582, -74.009781, None, ["E"]),
        st("L10", "Greenpoint Av", 40.731352, -73.954449, None, ["G"]),
    ]


def cameras() -> list[Camera]:
    return [
        Camera(
            id="cam-1",
            source=CameraSource.NYC_DOT,
            name="Union Square",
            is_online=True,
            image_url="https://cams.test/1",
            lat=40.7359,
            lon=-73.9906,
        ),
        Camera(
            id="cam-2",
            source=CameraSource.NYC_DOT,
            name="Metropolitan Av @ Lorimer St",
            is_online=True,
            image_url="https://cams.test/2",
            lat=40.714,
            lon=-73.9525,
        ),
    ]


def bike_stations() -> list[BikeStation]:
    return [
        BikeStation(
            station_id="b1",
            name="W 41 St & 8 Ave",
            capacity=40,
            bikes_available=5,
            ebikes_available=2,
            docks_available=35,
            is_renting=True,
            is_returning=True,
            lat=40.7565,
            lon=-73.99,
        )
    ]


def place_services(
    settings: Settings, *, boundaries_down: bool = False, with_boundaries: bool = True
) -> Services:
    adapters: list[Any] = [
        StaticAdapter(FeedName.MTA_SUBWAY_STOPS, stops()),
        StaticAdapter(FeedName.DOT_CAMERAS, cameras()),
        StaticAdapter(FeedName.CITIBIKE, bike_stations()),
    ]
    if boundaries_down:
        adapters.append(DownAdapter(FeedName.BOUNDARIES))
    elif with_boundaries:
        adapters.append(StaticAdapter(FeedName.BOUNDARIES, real_boundaries()))
    return make_services(settings, adapters)


def test_normalize_is_case_and_punctuation_insensitive() -> None:
    assert normalize("  Times Sq-42 St. ") == "times sq 42 st"
    assert normalize("W 41 St & 8 Ave") == "w 41 st and 8 ave"
    assert normalize("!!!") == ""


def test_collapse_stations_folds_platforms_into_parent() -> None:
    out = collapse_stations(stops())
    names = [s.name for s in out]
    assert names.count("Times Sq-42 St") == 1
    # distinct parents sharing a name stay distinct stations
    assert names.count("34 St-Penn Station") == 2
    times = next(s for s in out if s.name == "Times Sq-42 St")
    assert times.stop_id == "127"
    assert times.parent_station is None


async def test_exact_match_ignores_case_and_punctuation(settings: Settings) -> None:
    matches, provs = await resolve_place(place_services(settings), "TIMES SQ 42 ST!")
    assert len(matches) == 1  # three platform records collapse into one station
    m = matches[0]
    assert (m.kind, m.method, m.score) == ("subway_station", "exact", 1.0)
    assert m.name == "Times Sq-42 St"
    assert m.borough == "MANHATTAN"  # filled from the real Manhattan polygon
    assert m.suggested_radius_m == 400
    assert {p.feed for p in provs} == {
        "mta_subway_stops",
        "boundaries",
        "dot_cameras",
        "citibike",
    }
    assert all(p.status == "fresh" for p in provs)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("times square", "Times Sq-42 St"),
        ("Grand Central", "Grand Central-42 St"),
        ("penn station", "34 St-Penn Station"),
        ("barclays", "Atlantic Av-Barclays Ctr"),
        ("wtc", "World Trade Center"),
        ("World Trade Center", "World Trade Center"),
        ("union square", "14 St-Union Sq"),
    ],
)
async def test_landmark_aliases(settings: Settings, query: str, expected: str) -> None:
    matches, _ = await resolve_place(place_services(settings), query)
    top = next(m for m in matches if m.kind == "subway_station")
    assert top.name == expected
    if query == "World Trade Center":
        assert top.method == "exact"  # the official name beats the alias route
    else:
        assert top.method == "alias"
        assert top.score == 0.95


async def test_ranking_exact_over_alias_over_prefix_over_contains_over_fuzzy(
    settings: Settings,
) -> None:
    # "union square": the camera named exactly "Union Square" (exact) outranks the station
    # reached through the alias table (alias).
    matches, _ = await resolve_place(place_services(settings), "union square")
    assert [(m.method, m.kind) for m in matches[:2]] == [
        ("exact", "camera"),
        ("alias", "subway_station"),
    ]
    # prefix > contains > fuzzy, on NTA names from the real fixture
    s = place_services(settings)
    prefix, _ = await resolve_place(s, "west v")
    assert (prefix[0].method, prefix[0].name) == ("prefix", "West Village")
    contains, _ = await resolve_place(s, "village")
    assert contains[0].method == "contains"
    assert {m.name for m in contains} == {"West Village", "East Village"}
    fuzzy, _ = await resolve_place(s, "greenpint")
    assert (fuzzy[0].method, fuzzy[0].name) == ("fuzzy", "Greenpoint")
    assert 0 < fuzzy[0].score < prefix[0].score < 1
    # method ordering is strict across the whole list
    order = {"exact": 0, "alias": 1, "prefix": 2, "contains": 3, "fuzzy": 4}
    ranks = [order[m.method] for m in matches]
    assert ranks == sorted(ranks)


async def test_borough_nta_camera_and_citibike_kinds(settings: Settings) -> None:
    s = place_services(settings)
    boro, _ = await resolve_place(s, "manhattan")
    assert (boro[0].kind, boro[0].method, boro[0].borough) == ("borough", "exact", "MANHATTAN")
    assert boro[0].suggested_radius_m == 3000
    nta, _ = await resolve_place(s, "west village")
    assert (nta[0].kind, nta[0].nta, nta[0].borough) == ("nta", "MN0203", "MANHATTAN")
    assert nta[0].nta_name == "West Village"
    assert nta[0].suggested_radius_m == 1000
    cam, _ = await resolve_place(s, "metropolitan av lorimer")
    assert cam[0].kind == "camera"
    assert cam[0].borough is None or cam[0].borough == "BROOKLYN"  # no Brooklyn polygon in fixture
    bike, _ = await resolve_place(s, "w 41 st & 8 ave")
    assert (bike[0].kind, bike[0].method) == ("citibike_station", "exact")
    assert bike[0].borough == "MANHATTAN"


async def test_nta_fills_borough_from_nta_when_no_borough_polygon(settings: Settings) -> None:
    # The fixture has no Brooklyn borough polygon, only Brooklyn NTAs. A station inside the
    # Greenpoint NTA still gets its borough, taken from the NTA record.
    gp = by_name(real_boundaries(), "Greenpoint")
    stop = SubwayStop(stop_id="X1", name="Test Greenpoint Station", lat=gp.lat, lon=gp.lon)
    adapters: list[Any] = [
        StaticAdapter(FeedName.MTA_SUBWAY_STOPS, [stop]),
        StaticAdapter(FeedName.BOUNDARIES, real_boundaries()),
    ]
    matches, _ = await resolve_place(make_services(settings, adapters), "test greenpoint station")
    assert (matches[0].borough, matches[0].nta, matches[0].nta_name) == (
        "BROOKLYN",
        "BK0101",
        "Greenpoint",
    )


async def test_boundaries_down_still_matches_with_provenance(settings: Settings) -> None:
    matches, provs = await resolve_place(
        place_services(settings, boundaries_down=True), "times square"
    )
    assert matches[0].name == "Times Sq-42 St"
    assert matches[0].borough is None
    assert matches[0].nta is None
    bound = next(p for p in provs if p.feed == "boundaries")
    assert bound.status == "error"
    assert bound.error is not None
    assert bound.error.startswith("upstream_http")
    # NTA / borough names cannot be matched without the boundaries feed
    none, _ = await resolve_place(place_services(settings, boundaries_down=True), "west village")
    assert none == []


async def test_feed_absent_from_registry_is_not_consulted(settings: Settings) -> None:
    _, provs = await resolve_place(place_services(settings, with_boundaries=False), "times square")
    assert "boundaries" not in {p.feed for p in provs}


async def test_no_match_and_empty_query(settings: Settings) -> None:
    matches, provs = await resolve_place(place_services(settings), "zzzz qqqq")
    assert matches == []
    assert provs  # feeds were consulted and are reported
    matches, provs = await resolve_place(place_services(settings), "   ?!  ")
    assert (matches, provs) == ([], [])


async def test_limit_caps_matches(settings: Settings) -> None:
    matches, _ = await resolve_place(place_services(settings), "42 st", limit=2)
    assert len(matches) == 2


async def test_locate_point_inside_a_polygon(settings: Settings) -> None:
    wv = by_name(real_boundaries(), "West Village")
    match, provs = await locate_point(place_services(settings), wv.lat, wv.lon)
    assert match is not None
    assert (match.kind, match.method) == ("point", "coordinates")
    assert (match.borough, match.nta, match.nta_name) == ("MANHATTAN", "MN0203", "West Village")
    assert (match.lat, match.lon) == (wv.lat, wv.lon)
    assert [p.feed for p in provs] == ["boundaries"]
    assert provs[0].status == "fresh"


async def test_locate_point_outside_every_polygon_is_none(settings: Settings) -> None:
    # In the NYC bbox but in the Atlantic, south of Rockaway.
    match, provs = await locate_point(place_services(settings), 40.50, -73.80)
    assert match is None
    assert provs[0].status == "fresh"  # boundaries answered; the point is simply outside


async def test_locate_point_boundaries_down_or_absent(settings: Settings) -> None:
    match, provs = await locate_point(place_services(settings, boundaries_down=True), 40.73, -74.0)
    assert match is None
    assert provs[0].status == "error"
    match, provs = await locate_point(place_services(settings, with_boundaries=False), 40.73, -74.0)
    assert match is None  # absent feed is reported, never read as "outside NYC"
    assert [(p.feed, p.status) for p in provs] == [("boundaries", "not_configured")]
