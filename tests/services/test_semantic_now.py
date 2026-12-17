"""city_now / near_me / what_changed.

Inputs: boundary polygons are real (tests/fixtures/civic/boundaries_*.json, parsed with the
production row parsers). Every other record below is a HAND-BUILT input for exercising the
aggregation logic (counts, windows, filters); none of it is presented as upstream data.
`now` is frozen by patching the module clock.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nyc_live import cache as cache_mod
from nyc_live.cache import CachedFeed
from nyc_live.config import Settings
from nyc_live.contracts import (
    AirQualityReading,
    BikeStation,
    BusVehicle,
    Camera,
    CameraSource,
    Collision,
    ElevatorEquipmentType,
    ElevatorOutage,
    ErrorKind,
    FeedName,
    FeedUnavailable,
    NY511Event,
    NY511Severity,
    PermittedEvent,
    ServiceRequest,
    Snapshot,
    StopTimeUpdate,
    StreetClosure,
    SubwayAlert,
    SubwayTrip,
    TransitAgency,
    TransitAlert,
    TransitStopTime,
    TransitTrip,
    WeatherAlert,
    WeatherAlertSeverity,
    WeatherForecastPeriod,
    WeatherHourlyPeriod,
    WeatherObservation,
    WeatherReport,
)
from nyc_live.feeds.boundaries import locate
from nyc_live.services.registry import Services
from nyc_live.services.semantic import now as now_mod
from nyc_live.services.semantic.now import (
    BoroughIndex,
    city_now,
    near_me,
    normalize_borough,
    what_changed,
)
from nyc_live.services.semantic.types import Missing, Section, SemanticAnswer
from nyc_live.store import Store
from tests.mcp.conftest import DownAdapter, StaticAdapter
from tests.services.test_places import by_name, make_services, real_boundaries, stops

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)  # 10:00 America/New_York
TIMES_SQ = (40.7553, -73.9875)


def h(hours: float) -> datetime:
    return NOW + timedelta(hours=hours)


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(now_mod, "now_utc", lambda: NOW)


# ---------------------------------------------------------------------------
# hand-built records
# ---------------------------------------------------------------------------


def weather() -> list[WeatherReport]:
    def hour(start: float, temp: float, text: str) -> WeatherHourlyPeriod:
        return WeatherHourlyPeriod(
            start=h(start),
            end=h(start + 1),
            is_daytime=True,
            temperature_c=temp,
            short_forecast=text,
            precip_probability_pct=10,
        )

    return [
        WeatherReport(
            station_id="KNYC",
            station_name="New York City, Central Park",
            lat=40.7789,
            lon=-73.9692,
            observation=WeatherObservation(observed_at=h(-0.3), text="Cloudy", temperature_c=3.46),
            forecast=[
                WeatherForecastPeriod(
                    name="Today",
                    start=h(-3),
                    end=h(9),
                    is_daytime=True,
                    temperature_c=5,
                    short_forecast="Cloudy",
                )
            ],
            alerts=[
                WeatherAlert(
                    id="w1",
                    event="Wind Advisory",
                    headline="Wind Advisory until 6 PM",
                    severity=WeatherAlertSeverity.MINOR,
                    effective=h(-2),
                    expires=h(3),
                ),
                WeatherAlert(  # expired: must not count
                    id="w2",
                    event="Frost Advisory",
                    headline=None,
                    severity=WeatherAlertSeverity.MINOR,
                    effective=h(-20),
                    expires=h(-1),
                ),
            ],
            hourly=[
                hour(-1.5, 3, "Past hour (already ended)"),
                hour(-0.5, 4, "Cloudy"),
                hour(0.5, 5, "Rain"),
                hour(1.5, 6, "Rain"),
                hour(2.5, 6, "Clearing"),
            ],
        )
    ]


def trips() -> list[SubwayTrip]:
    return [
        SubwayTrip(
            trip_id="t1",
            route_id="1",
            feed_slug="gtfs",
            direction="N",
            stop_times=[
                StopTimeUpdate(stop_id="127N", arrival=NOW + timedelta(minutes=3)),
            ],
        ),
        SubwayTrip(
            trip_id="t2",
            route_id="A",
            feed_slug="gtfs-ace",
            direction="S",
            stop_times=[StopTimeUpdate(stop_id="A28", arrival=NOW + timedelta(minutes=7))],
        ),
        SubwayTrip(  # only past predictions: not active
            trip_id="t3",
            route_id="2",
            feed_slug="gtfs",
            direction="S",
            stop_times=[StopTimeUpdate(stop_id="127S", arrival=NOW - timedelta(minutes=5))],
        ),
    ]


def subway_alerts() -> list[SubwayAlert]:
    return [
        SubwayAlert(id="a1", header="1 and 2 delays", routes=["1", "2"], active_from=h(-0.5)),
        SubwayAlert(id="a2", header="1 trains slow", routes=["1"], active_from=h(-5)),
        SubwayAlert(  # ended
            id="a3", header="old", routes=["A"], active_from=h(-9), active_until=h(-8)
        ),
        SubwayAlert(  # not started yet
            id="a4", header="planned", routes=["G"], active_from=h(30), active_until=h(40)
        ),
        SubwayAlert(id="a5", header="G station note", routes=["G"]),  # no start time
    ]


def _trip(
    agency: TransitAgency, trip_id: str, delay: int | None, *, lat: float | None = None
) -> TransitTrip:
    return TransitTrip(
        agency=agency,
        trip_id=trip_id,
        lat=lat,
        lon=-73.9 if lat is not None else None,
        stop_times=[TransitStopTime(stop_id="s", delay_s=delay)],
    )


def lirr() -> list[TransitTrip]:
    return [
        _trip(TransitAgency.LIRR, "l1", 60),
        _trip(TransitAgency.LIRR, "l2", 180),
        _trip(TransitAgency.LIRR, "l3", None),
    ]


def metro_north() -> list[TransitTrip]:
    return [_trip(TransitAgency.METRO_NORTH, "m1", None)]


def rail_alerts() -> list[TransitAlert]:
    return [
        TransitAlert(
            agency=TransitAgency.LIRR, id="r1", header="LIRR delays", active_from=h(-0.25)
        ),
        TransitAlert(
            agency=TransitAgency.METRO_NORTH,
            id="r2",
            header="old",
            active_from=h(-10),
            active_until=h(-9),
        ),
    ]


def ferry() -> list[TransitTrip]:
    return [_trip(TransitAgency.NYC_FERRY, f"f{i}", None) for i in range(3)]


def bikes() -> list[BikeStation]:
    wv = by_name(real_boundaries(), "West Village")
    gp = by_name(real_boundaries(), "Greenpoint")

    def bs(sid: str, name: str, bikes: int, docks: int, lat: float, lon: float, **kw: Any):
        return BikeStation(
            station_id=sid,
            name=name,
            capacity=bikes + docks,
            bikes_available=bikes,
            ebikes_available=0,
            docks_available=docks,
            is_renting=True,
            is_returning=True,
            lat=lat,
            lon=lon,
            **kw,
        )

    return [
        bs("b1", "W 41 St & 8 Ave", 5, 10, TIMES_SQ[0], TIMES_SQ[1]),
        bs("b2", "Perry St & Bleecker St", 0, 20, wv.lat, wv.lon),
        bs("b3", "Greenpoint Ave & Manhattan Ave", 7, 3, gp.lat, gp.lon),
        bs("b4", "Not installed", 9, 9, wv.lat, wv.lon, is_installed=False),
    ]


def _req(key: str, hours_ago: float, ctype: str, boro: str, near: bool = False) -> ServiceRequest:
    return ServiceRequest(
        unique_key=key,
        created_at=NOW - timedelta(hours=hours_ago),
        closed_at=None,
        agency="NYPD",
        complaint_type=ctype,
        descriptor=None,
        status="Open",
        borough=boro,
        lat=TIMES_SQ[0] + 0.001 if near else None,
        lon=TIMES_SQ[1] if near else None,
    )


def requests_311() -> list[ServiceRequest]:
    # newest is 26 h before NOW; "newest 24 h" = created within 24 h before that.
    return [
        _req("1", 26, "Noise - Residential", "BROOKLYN"),
        _req("2", 27, "Noise - Residential", "BROOKLYN"),
        _req("3", 28, "Street Condition", "MANHATTAN", near=True),
        _req("4", 60, "Heat/Hot Water", "BRONX"),  # older than newest-24h
    ]


def _crash(cid: str, at: datetime, boro: str, hurt: int, killed: int, near: bool = False):
    return Collision(
        collision_id=cid,
        crashed_at=at,
        borough=boro,
        persons_injured=hurt,
        persons_killed=killed,
        on_street="W 42 ST" if near else None,
        lat=TIMES_SQ[0] if near else None,
        lon=TIMES_SQ[1] if near else None,
    )


def collisions() -> list[Collision]:
    # 2026-12-15T01:47Z is 20:47 on 2026-12-14 in New York: same local day as 15:00Z that day.
    late = datetime(2026, 12, 15, 1, 47, tzinfo=UTC)
    return [
        _crash("c1", late, "BROOKLYN", 1, 0),
        _crash("c2", datetime(2026, 12, 14, 15, 0, tzinfo=UTC), "BROOKLYN", 2, 1),
        _crash("c3", datetime(2026, 12, 14, 12, 0, tzinfo=UTC), "MANHATTAN", 0, 0, near=True),
        _crash("c4", datetime(2026, 12, 13, 12, 0, tzinfo=UTC), "QUEENS", 4, 0),
        _crash("c5", datetime(2026, 12, 1, 12, 0, tzinfo=UTC), "MANHATTAN", 9, 9, near=True),
    ]


def _event(eid: str, start: float, end: float | None, boro: str, name: str = "Fair"):
    return PermittedEvent(
        event_id=eid,
        name=name,
        borough=boro,
        location="Somewhere",
        starts_at=h(start),
        ends_at=h(end) if end is not None else None,
    )


def events() -> list[PermittedEvent]:
    return [
        _event("e1", -2, 2, "Manhattan", "Parade"),
        _event("e1", -2, 2, "Manhattan", "Parade"),  # duplicate occurrence row
        _event("e1", -26, -22, "Manhattan", "Parade"),  # yesterday's occurrence of the same id
        _event("e2", 3, 6, "Brooklyn", "Street fair"),  # 13:00 local today
        _event("e3", 20, 22, "Queens"),  # tomorrow
        _event("e4", -3, None, "Bronx"),  # no end time
        _event("e5", -0.5, 0.25, "Staten Island"),
        _event("e6", -4, -0.25, "Brooklyn", "Done"),  # ended 15 minutes ago
    ]


def _closure(cid: str, start: float | None, end: float | None, boro: str, near: bool = False):
    lat, lon = (TIMES_SQ[0] + 0.0005, TIMES_SQ[1]) if near else (40.60, -73.95)
    return StreetClosure(
        id=cid,
        on_street="W 42 ST" if near else "Some Ave",
        from_street="A",
        to_street="B",
        borough=boro,
        purpose="Construction",
        work_starts=h(start) if start is not None else None,
        work_ends=h(end) if end is not None else None,
        lat=lat,
        lon=lon,
    )


def closures() -> list[StreetClosure]:
    return [
        _closure("k1", -30, 30, "Manhattan", near=True),  # in effect
        _closure("k2", -80, -30, "Manhattan"),  # ended yesterday
        _closure("k3", None, None, "Queens"),  # undated
        _closure("k4", -2, 100, "Brooklyn"),  # starts today (07:00 local), in effect
    ]


def outages() -> list[ElevatorOutage]:
    def eo(eid: str, station: str, *, placed: bool = False, upcoming: bool = False):
        return ElevatorOutage(
            equipment_id=eid,
            equipment_type=ElevatorEquipmentType.ELEVATOR,
            station=station,
            serving="Street to mezzanine",
            lat=TIMES_SQ[0] if placed else None,
            lon=TIMES_SQ[1] if placed else None,
            is_upcoming=upcoming,
        )

    wv = by_name(real_boundaries(), "West Village")
    return [
        eo("o1", "Times Sq-42 St", placed=True),
        eo("o2", "Grand Central-42 St"),  # unplaced, far station
        eo("o3", "Times Sq-42 St", upcoming=True),
        eo("o4", "Times Sq-42 St"),  # unplaced; matched by station name
        ElevatorOutage(
            equipment_id="o5",
            equipment_type=ElevatorEquipmentType.ESCALATOR,
            station="Perry",
            lat=wv.lat,
            lon=wv.lon,
        ),
    ]


def air() -> list[AirQualityReading]:
    return [
        AirQualityReading(lat=40.8, lon=-74.0, observed_at=h(-0.5), us_aqi=56),
        AirQualityReading(lat=40.8, lon=-73.9, observed_at=h(-0.5), us_aqi=70),
    ]


def cameras() -> list[Camera]:
    return [
        Camera(
            id="cam-3",
            source=CameraSource.NYC_DOT,
            name="7 Ave @ 42 St",
            is_online=True,
            image_url="https://cams.test/3",
            lat=TIMES_SQ[0],
            lon=TIMES_SQ[1] + 0.001,
        ),
        Camera(
            id="cam-4",
            source=CameraSource.NYC_DOT,
            name="Broadway @ 43 St",
            is_online=False,
            image_url="https://cams.test/4",
            lat=TIMES_SQ[0] + 0.002,
            lon=TIMES_SQ[1],
        ),
    ]


def ny511() -> list[NY511Event]:
    return [
        NY511Event(
            id="n1",
            event_type="accidentsAndIncidents",
            severity=NY511Severity.MAJOR,
            description="Crash",
            lat=TIMES_SQ[0],
            lon=TIMES_SQ[1],
        ),
        NY511Event(
            id="n2",
            event_type="roadwork",
            severity=NY511Severity.MINOR,
            description="Lane closed",
            lat=40.50,
            lon=-73.80,  # in the water: in no borough
        ),
    ]


class GeneratedAdapter(StaticAdapter[Any]):
    """StaticAdapter that also publishes an upstream as-of time."""

    def __init__(self, name: FeedName, records: list[Any], generated_at: datetime) -> None:
        super().__init__(name, records)
        self.generated_at = generated_at

    async def fetch(self) -> Snapshot[Any]:
        snap = await super().fetch()
        return snap.model_copy(update={"upstream_generated_at": self.generated_at})


class FlakyAdapter(StaticAdapter[Any]):
    """Serves once, then fails: lets the cache fall back to a stale snapshot."""

    async def fetch(self) -> Snapshot[Any]:
        if self.fetches >= 1:
            raise FeedUnavailable(self.name, "boom", kind=ErrorKind.UPSTREAM_HTTP)
        return await super().fetch()


def defaults() -> dict[FeedName, list[Any]]:
    return {
        FeedName.WEATHER: weather(),
        FeedName.MTA_SUBWAY: trips(),
        FeedName.MTA_SUBWAY_ALERTS: subway_alerts(),
        FeedName.MTA_SUBWAY_STOPS: stops(),
        FeedName.LIRR: lirr(),
        FeedName.METRO_NORTH: metro_north(),
        FeedName.COMMUTER_RAIL_ALERTS: rail_alerts(),
        FeedName.NYC_FERRY: ferry(),
        FeedName.CITIBIKE: bikes(),
        FeedName.NYC_311: requests_311(),
        FeedName.COLLISIONS: collisions(),
        FeedName.PERMITTED_EVENTS: events(),
        FeedName.STREET_CLOSURES: closures(),
        FeedName.MTA_ELEVATOR_OUTAGES: outages(),
        FeedName.AIR_QUALITY: air(),
        FeedName.DOT_CAMERAS: cameras(),
        FeedName.BOUNDARIES: real_boundaries(),
    }


def build(
    settings: Settings,
    *,
    down: set[FeedName] | None = None,
    omit: set[FeedName] | None = None,
    store: Store | None = None,
    override: dict[FeedName, Any] | None = None,
    with_gated: bool = True,
) -> Services:
    adapters: list[Any] = []
    for feed, recs in defaults().items():
        if feed in (omit or set()):
            continue
        if feed in (down or set()):
            adapters.append(DownAdapter(feed))
        elif override and feed in override:
            adapters.append(override[feed])
        else:
            adapters.append(StaticAdapter(feed, recs))
    if with_gated:  # key-gated feeds, unconfigured as in a keyless deployment
        adapters.append(StaticAdapter(FeedName.MTA_BUS, [], configured=False))
        adapters.append(StaticAdapter(FeedName.NY511_EVENTS, [], configured=False))
    return make_services(settings, adapters, store)


def sec(answer: SemanticAnswer, name: str) -> Section:
    s = answer.sections[name]
    assert isinstance(s, Section), f"{name} is {s!r}"
    return s


def miss(answer: SemanticAnswer, name: str) -> Missing:
    m = answer.sections[name]
    assert isinstance(m, Missing), f"{name} is a Section"
    return m


_NUM = re.compile(r"\d+(?:\.\d+)?")


def assert_summary_restates_sections(answer: SemanticAnswer) -> None:
    """Every number in a summary line appears in the section data / counts / scope."""
    data = {k: s.data for k, s in answer.sections.items() if isinstance(s, Section)}
    hay = json.dumps(data, default=str) + " ".join(answer.sections)
    hay += json.dumps(answer.counts) + json.dumps(answer.scope, default=str)
    known = {float(t) for t in _NUM.findall(hay)}
    assert answer.summary
    for line in answer.summary:
        for tok in _NUM.findall(line):
            assert float(tok) in known, f"{tok!r} in summary line {line!r} is not in the sections"


# ---------------------------------------------------------------------------
# borough input and index
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("bk", "BROOKLYN"),
        ("Brooklyn", "BROOKLYN"),
        (" BROOKLYN ", "BROOKLYN"),
        ("Staten Island", "STATEN ISLAND"),
        ("si", "STATEN ISLAND"),
        ("the bronx", "BRONX"),
        ("BX", "BRONX"),
        ("mn", "MANHATTAN"),
        ("Queens", "QUEENS"),
        (None, None),
    ],
)
def test_normalize_borough(raw: str | None, expected: str | None) -> None:
    assert normalize_borough(raw) == expected


def test_normalize_borough_rejects_unknown() -> None:
    with pytest.raises(ValueError, match="unknown borough 'Gotham'"):
        normalize_borough("Gotham")


def test_borough_index_agrees_with_feeds_boundaries_locate() -> None:
    bounds = real_boundaries()
    index = BoroughIndex(bounds)
    points = [
        TIMES_SQ,  # Manhattan
        (40.5795, -74.1502),  # Staten Island
        (40.50, -73.80),  # water
        (40.7061, -74.0088),  # lower Manhattan
        (40.64, -74.08),  # upper bay, near the Staten Island shore
    ]
    for lat, lon in points:
        hit = locate(lat, lon, [b for b in bounds if b.kind.value == "borough"])
        expected = hit[0].name.upper() if hit and hit[0] else None
        assert index.borough_of(lat, lon) == expected, (lat, lon)


# ---------------------------------------------------------------------------
# city_now
# ---------------------------------------------------------------------------


async def test_city_now_happy_path(settings: Settings) -> None:
    a = await city_now(build(settings))
    assert a.tool == "city_now"
    assert a.asked_at == NOW
    assert a.scope == {"city": "nyc", "borough": None}

    w = sec(a, "weather").data
    assert w["temperature_c"] == 3.5
    assert w["conditions"] == "Cloudy"
    assert w["alerts_active"] == 1  # the expired Frost Advisory is not counted
    assert [p["short_forecast"] for p in w["next_hours"]] == ["Cloudy", "Rain", "Rain"]

    sub = sec(a, "subway").data
    assert sub["trains_active"] == 2
    assert sub["alerts_active"] == 3  # a1, a2, a5 (undated = active); not a3 (ended) / a4 (future)
    assert sub["top_affected_routes"][0] == {"route": "1", "alerts": 2}

    rail = sec(a, "rail").data
    assert rail["lirr"] == {
        "trips_active": 3,
        "median_delay_s": 120.0,
        "trips_with_published_delay": 2,
    }
    assert rail["metro_north"]["median_delay_s"] is None  # not published: null, not 0
    assert rail["commuter_rail_alerts"] == 1

    assert sec(a, "ferry").data == {"trips_active": 3}

    bike = sec(a, "citibike").data
    assert bike == {
        "bikes_available": 12,  # b4 is not installed
        "docks_available": 33,
        "stations_reporting": 3,
        "stations_empty": 1,
    }

    c311 = sec(a, "nyc311").data
    assert c311["requests_24h"] == 3
    assert c311["top_complaint_types"][0] == {"complaint_type": "Noise - Residential", "count": 2}
    assert c311["lag_hours"] == 26.0
    assert c311["lag_basis"] == "newest_created_at"

    col = sec(a, "collisions").data
    assert col["newest_day"] == "2026-12-14"  # New York local date, not the UTC date
    assert (col["crashes"], col["injured"], col["killed"]) == (3, 3, 1)
    assert col["lag_days"] == 3

    ev = sec(a, "events").data
    assert ev["in_progress_count"] == 2  # e1 (deduplicated, yesterday's occurrence excluded), e5
    assert {e["event_id"] for e in ev["in_progress"]} == {"e1", "e5"}
    assert ev["later_today_count"] == 1
    assert ev["later_today"][0]["event_id"] == "e2"

    clo = sec(a, "closures").data
    assert clo["in_effect_today"] == 2  # k1, k4; k2 ended, k3 undated
    assert any("1 closures carry no dates" in n for n in sec(a, "closures").notes)

    assert sec(a, "elevators").data == {"outages_active": 4, "upcoming_scheduled": 1}
    assert sec(a, "air").data["us_aqi_max"] == 70
    assert sec(a, "air").data["us_aqi_min"] == 56

    # key-gated feeds are Missing, not zero
    for name, feed in (("bus", "mta_bus"), ("traffic_511", "ny511_events")):
        m = miss(a, name)
        assert (m.feed, m.reason) == (feed, "not_configured")

    assert a.counts["subway"] == 2
    assert a.counts["nyc311"] == 3
    assert a.counts["rail"] == 4
    assert "bus" not in a.counts


async def test_city_now_summary_lines(settings: Settings) -> None:
    a = await city_now(build(settings))
    assert a.summary[0] == "Weather: 3.5 C, Cloudy; active NWS alerts: 1."
    assert (
        a.summary[1] == "Subway: 2 trains active, 3 active alerts, most affected routes: 1, 2, G."
    )
    assert "Citi Bike: 12 bikes and 33 docks available across 3 stations, 1 empty." in a.summary
    assert (
        "Collisions on 2026-12-14 (newest published day): 3 crashes, 3 injured, 1 killed."
        in a.summary
    )
    assert a.summary[-1] == "Not available now: bus (not_configured), traffic_511 (not_configured)."
    assert_summary_restates_sections(a)


async def test_city_now_provenance_covers_every_input(settings: Settings) -> None:
    a = await city_now(build(settings))
    feeds = {p.feed for p in a.provenance}
    assert {"weather", "mta_subway", "mta_subway_alerts", "lirr", "citibike", "nyc_311"} <= feeds
    for s in a.sections.values():
        if isinstance(s, Section):
            assert s.provenance
    assert all(p.status == "fresh" for p in a.provenance if p.feed == "weather")
    assert all(p.fetched_at is not None for p in a.provenance if p.status == "fresh")


@pytest.mark.parametrize(
    ("feed", "section"),
    [
        (FeedName.WEATHER, "weather"),
        (FeedName.NYC_FERRY, "ferry"),
        (FeedName.CITIBIKE, "citibike"),
        (FeedName.NYC_311, "nyc311"),
        (FeedName.COLLISIONS, "collisions"),
        (FeedName.PERMITTED_EVENTS, "events"),
        (FeedName.STREET_CLOSURES, "closures"),
        (FeedName.MTA_ELEVATOR_OUTAGES, "elevators"),
        (FeedName.AIR_QUALITY, "air"),
    ],
)
async def test_city_now_feed_down_is_missing_with_reason(
    settings: Settings, feed: FeedName, section: str
) -> None:
    a = await city_now(build(settings, down={feed}))
    m = miss(a, section)
    assert (m.feed, m.reason) == (feed.value, "upstream_http")
    assert m.provenance is not None
    assert m.provenance.status == "error"
    assert f"{section} (upstream_http)" in a.summary[-1]
    # every other domain is unaffected
    assert sum(isinstance(s, Section) for s in a.sections.values()) >= 9
    assert_summary_restates_sections(a)


async def test_city_now_composite_sections_degrade_per_input(settings: Settings) -> None:
    a = await city_now(build(settings, down={FeedName.MTA_SUBWAY}))
    s = sec(a, "subway")
    assert "trains_active" not in s.data  # omitted, never zero
    assert s.data["alerts_active"] == 3
    assert any("mta_subway unavailable (upstream_http)" in n for n in s.notes)
    assert {p.feed: p.status for p in s.provenance}["mta_subway"] == "error"
    assert a.counts["subway"] == 0  # headline count falls back; the section note says why
    assert_summary_restates_sections(a)

    a = await city_now(build(settings, down={FeedName.MTA_SUBWAY, FeedName.MTA_SUBWAY_ALERTS}))
    assert miss(a, "subway").reason == "upstream_http"

    a = await city_now(build(settings, down={FeedName.LIRR, FeedName.COMMUTER_RAIL_ALERTS}))
    rail = sec(a, "rail")
    assert set(rail.data) == {"metro_north"}
    a = await city_now(
        build(settings, down={FeedName.LIRR, FeedName.METRO_NORTH, FeedName.COMMUTER_RAIL_ALERTS})
    )
    assert miss(a, "rail").reason == "upstream_http"


async def test_city_now_not_registered_is_not_configured(settings: Settings) -> None:
    a = await city_now(build(settings, omit={FeedName.AIR_QUALITY, FeedName.NYC_FERRY}))
    for name, feed in (("air", "air_quality"), ("ferry", "nyc_ferry")):
        m = miss(a, name)
        assert (m.feed, m.reason) == (feed, "not_configured")


async def test_city_now_configured_gated_feeds_report_data(settings: Settings) -> None:
    bus = [
        BusVehicle(lat=40.75, lon=-73.99, vehicle_id="v1", route_id="M15", trip_id=None),
        BusVehicle(lat=40.76, lon=-73.98, vehicle_id="v2", route_id="M15", trip_id=None),
        BusVehicle(lat=40.77, lon=-73.97, vehicle_id="v3", route_id="M42", trip_id=None),
    ]
    svc = build(settings, with_gated=False)
    svc.registry.add(CachedFeed(StaticAdapter(FeedName.MTA_BUS, bus)))
    svc.registry.add(CachedFeed(StaticAdapter(FeedName.NY511_EVENTS, ny511())))
    a = await city_now(svc)
    assert sec(a, "bus").data == {"vehicles_active": 3, "routes_active": 2}
    t = sec(a, "traffic_511").data
    assert t["events_active"] == 2
    assert t["by_severity"] == {"major": 1, "minor": 1}
    assert_summary_restates_sections(a)


async def test_city_now_stale_feed_is_used_and_marked_stale(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    flaky = FlakyAdapter(FeedName.WEATHER, weather())
    svc = build(settings, override={FeedName.WEATHER: flaky})
    first = await svc.registry[FeedName.WEATHER].get()
    assert first.status == "fresh"
    real_now = cache_mod.now_utc()
    monkeypatch.setattr(cache_mod, "now_utc", lambda: real_now + timedelta(minutes=10))
    a = await city_now(svc)
    w = sec(a, "weather")
    assert w.data["temperature_c"] == 3.5  # last good data is still served
    prov = next(p for p in w.provenance if p.feed == "weather")
    assert prov.status == "stale"
    assert prov.fetched_at is not None


async def test_city_now_311_lag_uses_upstream_generated_at(settings: Settings) -> None:
    gen = NOW - timedelta(hours=40)
    svc = build(
        settings,
        override={FeedName.NYC_311: GeneratedAdapter(FeedName.NYC_311, requests_311(), gen)},
    )
    d = sec(await city_now(svc), "nyc311").data
    assert d["lag_basis"] == "upstream_generated_at"
    assert d["lag_hours"] == 40.0


@pytest.mark.parametrize("alias", ["bk", "Brooklyn", "BROOKLYN"])
async def test_city_now_borough_filter_tagged_records(settings: Settings, alias: str) -> None:
    a = await city_now(build(settings), borough=alias)
    assert a.scope["borough"] == "BROOKLYN"
    assert sec(a, "nyc311").data["requests_24h"] == 2  # the two Brooklyn noise complaints
    col = sec(a, "collisions").data
    assert (col["crashes"], col["injured"], col["killed"]) == (2, 3, 1)
    ev = sec(a, "events").data
    assert (ev["in_progress_count"], ev["later_today_count"]) == (0, 1)
    assert sec(a, "closures").data["in_effect_today"] == 1  # k4 only
    # weather and air are city-wide
    assert sec(a, "weather").data["alerts_active"] == 1
    assert any("not filtered by borough" in n for n in sec(a, "weather").notes)
    assert any("not filtered by borough" in n for n in sec(a, "air").notes)
    # trips and alerts carry neither a borough nor a position: stay city-wide, and say so
    assert any("city-wide" in n for n in sec(a, "subway").notes)
    assert_summary_restates_sections(a)


async def test_city_now_borough_filter_located_records_uses_polygons(settings: Settings) -> None:
    a = await city_now(build(settings), borough="manhattan")
    bike = sec(a, "citibike").data
    # b1 (Times Sq) and b2 (West Village) are inside Manhattan; b3 (Greenpoint) is not
    assert (bike["stations_reporting"], bike["bikes_available"]) == (2, 5)
    assert bike["stations_empty"] == 1
    el = sec(a, "elevators")
    assert el.data == {"outages_active": 2}  # o1 and o5 are placed in Manhattan
    assert any("2 outages have no coordinates" in n for n in el.notes)
    assert sec(a, "nyc311").data["requests_24h"] == 1


async def test_city_now_borough_filter_without_boundaries(settings: Settings) -> None:
    a = await city_now(build(settings, down={FeedName.BOUNDARIES}), borough="queens")
    for name in ("citibike", "elevators"):
        m = miss(a, name)
        assert (m.feed, m.reason) == ("boundaries", "upstream_http")
    # tag-based domains still answer
    assert isinstance(a.sections["nyc311"], Section)
    a = await city_now(build(settings, omit={FeedName.BOUNDARIES}), borough="queens")
    assert miss(a, "citibike").reason == "not_configured"


async def test_city_now_rejects_unknown_borough(settings: Settings) -> None:
    with pytest.raises(ValueError, match="unknown borough"):
        await city_now(build(settings), borough="Gotham")


# ---------------------------------------------------------------------------
# near_me
# ---------------------------------------------------------------------------


async def test_near_me_happy_path(settings: Settings) -> None:
    a = await near_me(build(settings), lat=TIMES_SQ[0], lon=TIMES_SQ[1], radius_m=800)
    assert a.tool == "near_me"
    assert a.scope["borough"] == "MANHATTAN"

    place = sec(a, "place").data
    assert place["borough"] == "MANHATTAN"
    assert place["lat"] == TIMES_SQ[0]

    sub = sec(a, "subway").data
    names = [s["name"] for s in sub["stations"]]
    assert names[0] == "Times Sq-42 St"  # nearest first, platforms collapsed
    assert names.count("34 St-Penn Station") == 2
    assert sub["stations_in_radius"] == 3  # Grand Central is ~1 km away
    first = sub["stations"][0]
    assert first["next_arrivals"] == [{"route": "1", "direction": "N", "eta_s": 180}]
    assert sub["stations"][0]["distance_m"] < sub["stations"][1]["distance_m"]

    al = sec(a, "subway_alerts").data
    assert al["alerts_active"] == 2  # a1, a2 serve nearby routes; the G alert does not
    ids = {x["id"] for x in al["alerts"]}
    assert {"a1", "a2"} <= ids

    bk = sec(a, "citibike").data
    assert bk["stations_in_radius"] == 1
    assert bk["stations"][0]["name"] == "W 41 St & 8 Ave"
    assert (bk["bikes_available"], bk["docks_available"]) == (5, 10)

    cams = sec(a, "cameras").data
    assert cams["cameras_in_radius"] == 2
    assert cams["cameras_online"] == 1
    assert cams["cameras"][0]["camera_id"] == "cam-3"

    n311 = sec(a, "nyc311").data
    assert n311["requests_24h"] == 1
    assert n311["nearest"][0]["complaint_type"] == "Street Condition"
    assert n311["lag_hours"] == 26.0

    col = sec(a, "collisions").data
    assert col["window_days"] == 7
    assert col["crashes"] == 1  # c3; c5 is 13 days older than the newest published crash
    assert col["nearest"][0]["distance_m"] is not None

    ev = sec(a, "events").data
    assert ev["borough"] == "MANHATTAN"
    assert ev["in_progress_count"] == 1  # e1 (Manhattan); e5 is Staten Island
    assert any("borough level" in n for n in sec(a, "events").notes)

    assert sec(a, "closures").data["in_effect_today"] == 1
    assert sec(a, "closures").data["nearest"][0]["on_street"] == "W 42 ST"

    el = sec(a, "elevators").data
    assert el["outages_nearby"] == 2  # o1 by distance, o4 by station name
    assert {o["station"] for o in el["outages"]} == {"Times Sq-42 St"}

    assert_summary_restates_sections(a)
    assert a.summary[0] == "Place: Manhattan."
    assert a.summary[1].startswith("Subway: 3 stations within the radius; nearest Times Sq-42 St (")
    assert a.summary[1].endswith(", next: 1 in 180 s.")


async def test_near_me_no_coverage_is_missing_not_zero(settings: Settings) -> None:
    gp = by_name(real_boundaries(), "Greenpoint")
    a = await near_me(build(settings), lat=gp.lat, lon=gp.lon, radius_m=50)
    assert sec(a, "place").data["nta_name"] == "Greenpoint"
    assert sec(a, "place").data["borough"] == "BROOKLYN"
    # b3 is exactly at this point, but no camera is within 50 m
    assert sec(a, "citibike").data["stations_in_radius"] == 1
    m = miss(a, "cameras")
    assert (m.feed, m.reason) == ("dot_cameras", "no_coverage")
    # zero crashes nearby is a real answer, not a gap
    assert sec(a, "collisions").data["crashes"] == 0


async def test_near_me_point_outside_every_polygon(settings: Settings) -> None:
    a = await near_me(build(settings), lat=40.50, lon=-73.80, radius_m=800)
    p = miss(a, "place")
    assert (p.feed, p.reason) == ("boundaries", "no_coverage")
    assert miss(a, "events").reason == "place_not_resolved"
    assert a.scope["borough"] is None


@pytest.mark.parametrize(
    ("feed", "sections"),
    [
        (FeedName.MTA_SUBWAY_STOPS, ["subway", "subway_alerts"]),
        (FeedName.MTA_SUBWAY_ALERTS, ["subway_alerts"]),
        (FeedName.CITIBIKE, ["citibike"]),
        (FeedName.DOT_CAMERAS, ["cameras"]),
        (FeedName.NYC_311, ["nyc311"]),
        (FeedName.COLLISIONS, ["collisions"]),
        (FeedName.PERMITTED_EVENTS, ["events"]),
        (FeedName.STREET_CLOSURES, ["closures"]),
        (FeedName.MTA_ELEVATOR_OUTAGES, ["elevators"]),
        (FeedName.BOUNDARIES, ["place", "events"]),
    ],
)
async def test_near_me_feed_down(settings: Settings, feed: FeedName, sections: list[str]) -> None:
    a = await near_me(build(settings, down={feed}), lat=TIMES_SQ[0], lon=TIMES_SQ[1])
    for name in sections:
        m = miss(a, name)
        assert m.reason in {"upstream_http", "place_not_resolved"}, (name, m)
    if feed is not FeedName.MTA_SUBWAY_STOPS and feed is not FeedName.BOUNDARIES:
        assert any(isinstance(s, Section) for s in a.sections.values())
    assert miss(a, sections[0]).reason == "upstream_http"
    assert_summary_restates_sections(a)


async def test_near_me_trips_down_keeps_stations_without_arrivals(settings: Settings) -> None:
    a = await near_me(build(settings, down={FeedName.MTA_SUBWAY}), lat=TIMES_SQ[0], lon=TIMES_SQ[1])
    s = sec(a, "subway")
    assert s.data["stations"][0]["name"] == "Times Sq-42 St"
    assert "next_arrivals" not in s.data["stations"][0]  # absent, not an empty list
    assert any("mta_subway unavailable" in n for n in s.notes)


async def test_near_me_not_registered_feeds(settings: Settings) -> None:
    a = await near_me(
        build(settings, omit={FeedName.CITIBIKE, FeedName.BOUNDARIES}),
        lat=TIMES_SQ[0],
        lon=TIMES_SQ[1],
    )
    assert miss(a, "citibike").reason == "not_configured"
    assert miss(a, "place").reason == "not_configured"


@pytest.mark.parametrize(
    ("lat", "lon", "radius", "message"),
    [
        (41.5, -73.99, 800, "outside the NYC bounding box"),
        (40.75, -75.0, 800, "outside the NYC bounding box"),
        (40.75, -73.99, 49.9, "radius_m must be between 50 and 5000"),
        (40.75, -73.99, 5000.1, "radius_m must be between 50 and 5000"),
        (float("nan"), -73.99, 800, "finite"),
    ],
)
async def test_near_me_validates_inputs(
    settings: Settings, lat: float, lon: float, radius: float, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        await near_me(build(settings), lat=lat, lon=lon, radius_m=radius)


async def test_near_me_accepts_radius_bounds(settings: Settings) -> None:
    for r in (50, 5000):
        a = await near_me(build(settings), lat=TIMES_SQ[0], lon=TIMES_SQ[1], radius_m=r)
        assert a.scope["radius_m"] == r


# ---------------------------------------------------------------------------
# what_changed
# ---------------------------------------------------------------------------


def log_store(rows: list[tuple[Any, ...]] | None = None) -> Store:
    store = Store(":memory:")
    for r in rows or []:
        store.execute(
            "INSERT INTO city_events_log (source_feed, item_id, first_seen, last_seen, "
            "cleared_at, category, severity, title, borough) VALUES (?,?,?,?,?,?,?,?,?)",
            list(r),
        )
    return store


async def test_what_changed_happy_path_default_window(settings: Settings) -> None:
    a = await what_changed(build(settings))
    assert a.tool == "what_changed"
    assert a.scope["since"] == (NOW - timedelta(minutes=60)).isoformat()
    assert a.scope["minutes"] == 60

    sub = sec(a, "subway_alerts").data
    assert sub["started_count"] == 1  # a1 started 30 min ago; a2 5 h ago; a5 has no start
    assert sub["started"][0]["id"] == "a1"
    assert any("no start time" in n for n in sec(a, "subway_alerts").notes)

    rail = sec(a, "rail_alerts").data
    assert rail["started_count"] == 1
    assert rail["started"][0]["agency"] == "lirr"

    # 311 and collisions: newest published rows are a day old, so the hour is empty because of
    # publish lag: reported as a lagged zero, not as an error.
    c311 = sec(a, "nyc311")
    assert c311.data["created_count"] == 0
    assert c311.data["lag_hours"] == 26.0
    assert any("publish lag" in n for n in c311.notes)
    col = sec(a, "collisions")
    assert col.data["crashes"] == 0
    assert any("publish lag" in n for n in col.notes)

    ev = sec(a, "events").data
    assert ev["started_count"] == 1  # e5 started 30 min ago
    assert ev["ended_count"] == 1  # e6 ended 15 min ago

    clo = sec(a, "closures").data
    assert clo["starting_today"] == 1  # k4 starts 07:00 local today
    assert clo["items"][0]["on_street"] == "Some Ave"

    m = miss(a, "history")
    assert (m.feed, m.reason) == ("warehouse:city_events_log", "no_store")
    assert "Phase 4" in m.message

    assert a.summary[0] == "Subway alerts started in the window: 1."
    assert a.summary[-1] == "Not available now: history (no_store)."
    assert_summary_restates_sections(a)


async def test_what_changed_wider_window_and_since(settings: Settings) -> None:
    a = await what_changed(build(settings), minutes=7 * 24 * 60)
    assert sec(a, "nyc311").data["created_count"] == 4
    assert sec(a, "collisions").data["crashes"] == 4  # c5 is 16 days old
    ev = sec(a, "events").data
    assert ev["ended_count"] == 2  # e1's occurrence from yesterday, and e6
    assert ev["started_count"] == 5  # both e1 occurrences, e4, e5, e6
    a48 = await what_changed(build(settings), minutes=48 * 60)
    assert sec(a48, "nyc311").data["created_count"] == 3  # the 60 h old request is outside
    assert sec(a48, "collisions").data["crashes"] == 0  # newest crash is 61 h old: publish lag
    a2 = await what_changed(build(settings), since=NOW - timedelta(hours=6))
    assert sec(a2, "subway_alerts").data["started_count"] == 2  # a1 and a2
    assert a2.scope["minutes"] == 360


async def test_what_changed_events_started_and_ended(settings: Settings) -> None:
    a = await what_changed(build(settings), minutes=120)
    ev = sec(a, "events").data
    started = {e["event_id"] for e in ev["started"]}
    ended = {e["event_id"] for e in ev["ended"]}
    assert started == {"e1", "e5"}  # e1 started 2 h ago (exactly at the window edge)
    assert ended == {"e6"}  # e6 ended 15 min ago; e5 ends in 15 minutes


async def test_what_changed_borough_filter(settings: Settings) -> None:
    a = await what_changed(build(settings), minutes=7 * 24 * 60, borough="bk")
    assert a.scope["borough"] == "BROOKLYN"
    assert sec(a, "nyc311").data["created_count"] == 2
    col = sec(a, "collisions").data
    assert (col["crashes"], col["injured"], col["killed"]) == (2, 3, 1)
    assert sec(a, "closures").data["starting_today"] == 1
    assert any("not filtered by borough" in n for n in sec(a, "subway_alerts").notes)
    a = await what_changed(build(settings), minutes=7 * 24 * 60, borough="si")
    assert sec(a, "events").data["started_count"] == 1  # e5, Staten Island


@pytest.mark.parametrize(
    ("feed", "section"),
    [
        (FeedName.MTA_SUBWAY_ALERTS, "subway_alerts"),
        (FeedName.COMMUTER_RAIL_ALERTS, "rail_alerts"),
        (FeedName.NYC_311, "nyc311"),
        (FeedName.COLLISIONS, "collisions"),
        (FeedName.PERMITTED_EVENTS, "events"),
        (FeedName.STREET_CLOSURES, "closures"),
    ],
)
async def test_what_changed_feed_down_and_not_registered(
    settings: Settings, feed: FeedName, section: str
) -> None:
    a = await what_changed(build(settings, down={feed}))
    m = miss(a, section)
    assert (m.feed, m.reason) == (feed.value, "upstream_http")
    a = await what_changed(build(settings, omit={feed}))
    assert miss(a, section).reason == "not_configured"


async def test_what_changed_reads_city_events_log(settings: Settings) -> None:
    rows = [
        # appeared 20 min ago, still open
        ("mta_subway_alerts", "x1", h(-0.33), h(-0.1), None, "alert", "major", "A suspended", None),
        # appeared yesterday, cleared 10 min ago
        (
            "street_closures",
            "k9",
            h(-30),
            h(-0.2),
            h(-0.17),
            "closure",
            None,
            "W 42 St",
            "MANHATTAN",
        ),
        # appeared 40 min ago in Brooklyn
        (
            "mta_elevator_outages",
            "e7",
            h(-0.67),
            h(-0.1),
            None,
            "outage",
            None,
            "Atlantic",
            "BROOKLYN",
        ),
        # outside the window entirely
        ("mta_subway_alerts", "old", h(-100), h(-99), h(-98), "alert", None, "old", None),
    ]
    store = log_store(rows)
    a = await what_changed(build(settings, store=store))
    log = sec(a, "history")
    assert log.data["appeared_count"] == 2
    assert log.data["cleared_count"] == 1
    assert {i["item_id"] for i in log.data["appeared"]} == {"x1", "e7"}
    assert log.data["cleared"][0]["item_id"] == "k9"
    assert {r["source_feed"] for r in log.data["appeared_by_source"]} == {
        "mta_subway_alerts",
        "mta_elevator_outages",
    }
    prov = log.provenance[0]
    assert prov.feed == "warehouse:city_events_log"
    assert prov.record_count == 4
    assert "Event log: 2 appeared and 1 cleared in the window." in a.summary
    assert_summary_restates_sections(a)

    bk = await what_changed(build(settings, store=store), borough="brooklyn")
    d = sec(bk, "history").data
    assert (d["appeared_count"], d["cleared_count"]) == (1, 0)
    store.close()


async def test_what_changed_log_that_starts_after_window_says_so(settings: Settings) -> None:
    store = log_store(
        [("mta_subway_alerts", "x1", h(-0.1), h(-0.05), None, "alert", None, "t", None)]
    )
    a = await what_changed(build(settings, store=store), minutes=600)
    assert any("log only starts at" in n for n in sec(a, "history").notes)
    store.close()


async def test_what_changed_empty_log_and_no_store(settings: Settings) -> None:
    store = log_store()
    a = await what_changed(build(settings, store=store))
    m = miss(a, "history")
    assert m.reason == "insufficient_history"
    assert m.provenance is not None
    assert m.provenance.record_count == 0
    store.close()
    a = await what_changed(build(settings, store=None))
    assert miss(a, "history").reason == "no_store"


async def test_what_changed_closed_store_degrades_to_internal_missing(settings: Settings) -> None:
    store = log_store()
    store.close()
    a = await what_changed(build(settings, store=store))
    m = miss(a, "history")
    assert m.reason == "internal"
    assert m.provenance is not None
    assert m.provenance.status == "error"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"since": NOW - timedelta(days=7, minutes=1)}, "capped at 7 days"),
        ({"minutes": 7 * 24 * 60 + 1}, "capped at 7 days"),
        ({"since": datetime(2026, 12, 17, 14, 0)}, "timezone-aware"),
        ({"since": NOW + timedelta(minutes=1)}, "in the future"),
        ({"minutes": 0}, "minutes must be >= 1"),
    ],
)
async def test_what_changed_validates_window(
    settings: Settings, kwargs: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        await what_changed(build(settings), **kwargs)


async def test_what_changed_exactly_seven_days_is_allowed(settings: Settings) -> None:
    a = await what_changed(build(settings), minutes=7 * 24 * 60)
    assert a.scope["minutes"] == 7 * 24 * 60
