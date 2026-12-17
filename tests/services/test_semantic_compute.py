"""compute.current_samples.

Every record below is a CONSTRUCTED input (not an upstream fixture), built to exercise
the arithmetic and the completeness / error rules. Time is frozen via compute.now_utc.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from pydantic import BaseModel

from nyc_live.cache import CachedFeed, FeedRegistry
from nyc_live.contracts import (
    BikeStation,
    Boundary,
    BoundaryKind,
    Collision,
    DensitySample,
    DetectionClass,
    FeedName,
    ServiceRequest,
    StopTimeUpdate,
    SubwayAlert,
    SubwayTrip,
    TransitAgency,
    TransitStopTime,
    TransitTrip,
)
from nyc_live.services.registry import Services
from nyc_live.services.semantic import compute
from nyc_live.services.semantic.compute import current_samples, missing_metric
from nyc_live.services.semantic.metrics import MetricSample
from nyc_live.store import Store
from tests.mcp.conftest import DownAdapter, StaticAdapter

NOW = datetime(2026, 9, 8, 15, 20, tzinfo=UTC)  # 11:20 America/New_York (EDT)


def make_services(
    adapters: Iterable[Any] = (), store: Store | None = None, *, now: datetime = NOW
) -> Services:
    reg = FeedRegistry(CachedFeed(a) for a in adapters)
    return Services(
        settings=cast(Any, None),
        client=cast(Any, None),
        registry=reg,
        frames=cast(Any, None),
        store=store,
    )


def static[T: BaseModel](name: FeedName, records: list[T]) -> StaticAdapter[T]:
    return StaticAdapter(name, records)


@pytest.fixture(autouse=True)
def frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compute, "now_utc", lambda: NOW)


def by(samples: list[MetricSample], metric: str) -> dict[tuple[str, str], MetricSample]:
    return {(s.scope_type, s.scope_id): s for s in samples if s.metric == metric}


def trip(tid: str, route: str, stop: str, arrival: datetime, direction: str = "N") -> SubwayTrip:
    return SubwayTrip(
        trip_id=tid,
        route_id=route,
        feed_slug="gtfs",
        direction=cast(Any, direction),
        stop_times=[StopTimeUpdate(stop_id=stop, arrival=arrival)],
    )


async def test_subway_trains_headway_and_hour_floor() -> None:
    m = timedelta(minutes=1)
    trips = [
        trip("a", "1", "127N", NOW + 2 * m),
        trip("b", "1", "127N", NOW + 7 * m),
        trip("c", "1", "127N", NOW + 13 * m),
        trip("d", "1", "142N", NOW + 3 * m),  # lone prediction at its stop: no gap
        trip("e", "2", "127N", NOW + 5 * m),
        trip("f", "2", "127S", NOW + 6 * m, direction="S"),
    ]
    svc = make_services([static(FeedName.MTA_SUBWAY, trips)])
    samples, provs, missing = await current_samples(
        svc, ["subway.trains_active", "subway.headway_s_median", "subway.headway_s_max"]
    )
    assert missing == []
    assert [p.feed for p in provs] == ["mta_subway"]
    trains = by(samples, "subway.trains_active")
    assert trains[("city", "nyc")].value == 6
    assert trains[("route", "1")].value == 4
    hour = datetime(2026, 9, 8, 15, 0, tzinfo=UTC)
    assert trains[("city", "nyc")].ts == hour
    med = by(samples, "subway.headway_s_median")
    mx = by(samples, "subway.headway_s_max")
    assert med[("route", "1")].value == 330.0  # gaps 300 and 360
    assert mx[("route", "1")].value == 360.0
    assert med[("route", "1")].n == 2
    assert ("route", "2") not in med  # one prediction per stop/direction: no gaps


async def test_subway_alerts_only_active_counted() -> None:
    alerts = [
        SubwayAlert(id="a", header="x", routes=["1", "2"]),
        SubwayAlert(id="b", header="y", routes=["1"], active_until=NOW - timedelta(hours=1)),
        SubwayAlert(id="c", header="z", routes=["G"], active_from=NOW + timedelta(hours=1)),
    ]
    svc = make_services([static(FeedName.MTA_SUBWAY_ALERTS, alerts)])
    samples, _, _ = await current_samples(svc, ["subway.alerts_active"])
    got = by(samples, "subway.alerts_active")
    assert got[("city", "nyc")].value == 1
    assert got[("route", "1")].value == 1 and ("route", "G") not in got


def rail_trip(agency: TransitAgency, tid: str, delay: int | None) -> TransitTrip:
    return TransitTrip(
        agency=agency,
        trip_id=tid,
        stop_times=[TransitStopTime(stop_id="s", delay_s=delay)],
    )


async def test_rail_source_feed_per_agency_and_down_feed_is_missing() -> None:
    lirr = [
        rail_trip(TransitAgency.LIRR, "1", 60),
        rail_trip(TransitAgency.LIRR, "2", 180),
        rail_trip(TransitAgency.LIRR, "3", None),
    ]
    svc = make_services(
        [static(FeedName.LIRR, lirr), DownAdapter(FeedName.METRO_NORTH)],
    )
    samples, provs, missing = await current_samples(
        svc, ["rail.trips_active", "rail.delay_s_median"]
    )
    trips = by(samples, "rail.trips_active")
    assert set(trips) == {("agency", "lirr")}
    assert trips[("agency", "lirr")].source_feed == "lirr"
    assert trips[("agency", "lirr")].value == 3
    delay = by(samples, "rail.delay_s_median")[("agency", "lirr")]
    assert delay.value == 120.0 and delay.n == 2
    # Metro-North down: Missing for both metrics, never a zero sample
    assert {(missing_metric(m), m.feed, m.reason) for m in missing} == {
        ("rail.trips_active", "metro_north", "upstream_http"),
        ("rail.delay_s_median", "metro_north", "upstream_http"),
    }
    assert {p.feed: p.status for p in provs} == {"lirr": "fresh", "metro_north": "error"}


async def test_feed_down_and_unregistered_never_zero() -> None:
    svc = make_services([DownAdapter(FeedName.NYC_FERRY)])
    samples, _, missing = await current_samples(
        svc, ["ferry.trips_active", "weather.temperature_c"]
    )
    assert samples == []
    reasons = {m.feed: m.reason for m in missing}
    assert reasons == {"nyc_ferry": "upstream_http", "weather": "not_configured"}


def req(key: str, created: datetime, borough: str | None, ctype: str = "Noise") -> ServiceRequest:
    return ServiceRequest(
        unique_key=key,
        created_at=created,
        closed_at=None,
        agency="NYPD",
        complaint_type=ctype,
        descriptor=None,
        status="Open",
        borough=borough,
    )


async def test_311_uses_newest_complete_day_only() -> None:
    # NY day 2026-09-06 = 04:00Z .. 04:00Z next day. Snapshot spans 09-05 evening .. 09-07 midday.
    d_start = datetime(2026, 9, 6, 4, 0, tzinfo=UTC)
    recs = [
        req("old", datetime(2026, 9, 6, 1, 0, tzinfo=UTC), "BRONX"),  # 09-05 local, outside day
        req("1", d_start + timedelta(hours=1), "BROOKLYN", "Noise"),
        req("2", d_start + timedelta(hours=2), "BROOKLYN", "Noise"),
        req("3", d_start + timedelta(hours=3), "Brooklyn", "Heat"),
        req("4", d_start + timedelta(hours=4), "QUEENS", "Noise"),
        req("5", d_start + timedelta(hours=5), None, "Noise"),
        req("partial", datetime(2026, 9, 7, 12, 0, tzinfo=UTC), "BRONX"),  # newest, partial day
    ]
    svc = make_services([static(FeedName.NYC_311, recs)])
    samples, _, missing = await current_samples(svc, ["nyc311.requests"])
    assert missing == []
    got = by(samples, "nyc311.requests")
    assert all(s.ts == d_start for s in got.values())
    assert got[("city", "nyc")].value == 5  # includes the unlocated row
    assert got[("borough", "BROOKLYN")].value == 3  # "Brooklyn" normalised
    assert got[("borough", "STATEN ISLAND")].value == 0  # complete day: a real zero
    assert got[("borough_category", "BROOKLYN|Noise")].value == 2
    assert got[("borough_category", "BROOKLYN|Heat")].n == 1


async def test_311_window_not_covering_a_whole_day_emits_nothing() -> None:
    # oldest row is mid-day 09-06, so 09-06 cannot be shown complete
    recs = [
        req("1", datetime(2026, 9, 6, 10, 0, tzinfo=UTC), "BRONX"),
        req("2", datetime(2026, 9, 7, 12, 0, tzinfo=UTC), "BRONX"),
    ]
    svc = make_services([static(FeedName.NYC_311, recs)])
    samples, _, missing = await current_samples(svc, ["nyc311.requests"])
    assert samples == []
    assert len(missing) == 1 and missing[0].reason == "insufficient_history"
    assert missing_metric(missing[0]) == "nyc311.requests"


def crash(cid: str, at: datetime, borough: str | None, injured: int) -> Collision:
    return Collision(collision_id=cid, crashed_at=at, borough=borough, persons_injured=injured)


async def test_collisions_complete_day() -> None:
    d = datetime(2026, 9, 5, 4, 0, tzinfo=UTC)  # NY 2026-09-05
    recs = [
        crash("x", d - timedelta(hours=2), "BRONX", 9),  # before the day
        crash("1", d + timedelta(hours=1), "QUEENS", 2),
        crash("2", d + timedelta(hours=9), "QUEENS", 0),
        crash("3", d + timedelta(hours=10), "MANHATTAN", 1),
        crash("4", d + timedelta(hours=11), None, 4),
        crash("new", datetime(2026, 9, 6, 9, 0, tzinfo=UTC), "BRONX", 7),  # next (partial) day
    ]
    svc = make_services([static(FeedName.COLLISIONS, recs)])
    samples, _, missing = await current_samples(svc, ["collisions.crashes", "collisions.injured"])
    assert missing == []
    crashes = by(samples, "collisions.crashes")
    injured = by(samples, "collisions.injured")
    assert crashes[("city", "nyc")].value == 4 and crashes[("city", "nyc")].ts == d
    assert crashes[("borough", "QUEENS")].value == 2
    assert crashes[("borough", "BROOKLYN")].value == 0
    assert injured[("city", "nyc")].value == 7
    assert injured[("borough", "QUEENS")].value == 2 and injured[("borough", "QUEENS")].n == 2


async def test_citibike_city_and_borough_via_boundaries() -> None:
    def st(sid: str, lat: float, lon: float, bikes: int, docks: int) -> BikeStation:
        return BikeStation(
            station_id=sid,
            name=sid,
            capacity=bikes + docks,
            bikes_available=bikes,
            ebikes_available=None,
            docks_available=docks,
            is_renting=True,
            is_returning=True,
            lat=lat,
            lon=lon,
        )

    square = [(40.70, -74.02), (40.70, -73.95), (40.80, -73.95), (40.80, -74.02), (40.70, -74.02)]
    boundary = Boundary(
        kind=BoundaryKind.BOROUGH,
        id="1",
        name="Manhattan",
        lat=40.75,
        lon=-73.98,
        polygons=[[square]],
    )
    stations = [
        st("a", 40.75, -74.0, 5, 10),
        st("b", 40.76, -73.99, 3, 7),
        st("c", 41.5, -70.0, 9, 9),
    ]
    svc = make_services(
        [static(FeedName.CITIBIKE, stations), static(FeedName.BOUNDARIES, [boundary])]
    )
    samples, _, missing = await current_samples(svc, ["citibike.bikes_available"])
    assert missing == []
    got = by(samples, "citibike.bikes_available")
    assert got[("city", "nyc")].value == 17 and got[("city", "nyc")].n == 3
    assert got[("borough", "MANHATTAN")].value == 8 and got[("borough", "MANHATTAN")].n == 2

    # boundaries down: city value still there, borough scope is a Missing
    svc2 = make_services([static(FeedName.CITIBIKE, stations), DownAdapter(FeedName.BOUNDARIES)])
    samples2, _, missing2 = await current_samples(svc2, ["citibike.docks_available"])
    assert ("city", "nyc") in by(samples2, "citibike.docks_available")
    assert ("borough", "MANHATTAN") not in by(samples2, "citibike.docks_available")
    assert [(m.feed, missing_metric(m)) for m in missing2] == [
        ("boundaries", "citibike.docks_available")
    ]


async def test_density_store_none_is_missing_and_store_rows_become_samples(store: Store) -> None:
    svc = make_services([], store=None)
    samples, _, missing = await current_samples(svc, ["density.persons", "density.vehicles"])
    assert samples == []
    assert {m.reason for m in missing} == {"no_store"}

    t = NOW - timedelta(minutes=1)
    store.insert_density_samples(
        [
            DensitySample(camera_id="c1", ts=t, cls=DetectionClass.PERSON, count=4, model="m"),
            DensitySample(camera_id="c1", ts=t, cls=DetectionClass.CAR, count=2, model="m"),
        ]
    )
    store.execute(
        "INSERT INTO cameras VALUES ('c1', 'nyc_dot', 'Cam', 40.75, -73.98, true, ?, ?)", [t, t]
    )
    # c2 sits in the same NTA with 3 frames; c3 is outside every NTA.
    for i, persons in enumerate((1, 1, 1)):
        ts = t - timedelta(seconds=10 * (i + 1))
        store.insert_density_samples(
            [
                DensitySample(
                    camera_id="c2", ts=ts, cls=DetectionClass.PERSON, count=persons, model="m"
                )
            ]
        )
    store.insert_density_samples(
        [DensitySample(camera_id="c3", ts=t, cls=DetectionClass.PERSON, count=9, model="m")]
    )
    store.execute(
        "INSERT INTO cameras VALUES ('c2', 'nyc_dot', 'Cam2', 40.76, -73.99, true, ?, ?),"
        " ('c3', 'nyc_dot', 'Cam3', 40.60, -73.80, true, ?, ?)",
        [t, t, t, t],
    )
    square = [(40.70, -74.02), (40.70, -73.95), (40.80, -73.95), (40.80, -74.02), (40.70, -74.02)]
    nta = Boundary(
        kind=BoundaryKind.NTA,
        id="MN0502",
        name="Midtown",
        borough="Manhattan",
        lat=40.75,
        lon=-73.98,
        polygons=[[square]],
    )
    svc2 = make_services([static(FeedName.BOUNDARIES, [nta])], store=store)
    samples2, provs, missing2 = await current_samples(svc2, ["density.persons", "density.vehicles"])
    assert missing2 == []
    persons = by(samples2, "density.persons")
    assert persons[("camera", "c1")].value == 4.0
    assert persons[("camera", "c1")].nta == "MN0502"
    assert persons[("camera", "c1")].borough == "MANHATTAN"
    assert persons[("camera", "c3")].nta is None
    assert by(samples2, "density.vehicles")[("camera", "c1")].value == 2.0
    assert persons[("camera", "c1")].ts == datetime(2026, 9, 8, 15, 0, tzinfo=UTC)
    # NTA = frame-weighted mean over its cameras (c1: 1 frame of 4, c2: 3 frames of 1);
    # n counts frames, so confidence can be read from it. c3 contributes nothing.
    rolled = persons[("nta", "MN0502")]
    assert rolled.n == 4
    assert rolled.value == pytest.approx((4 * 1 + 1 * 3) / 4)
    assert "density" in {p.feed for p in provs}

    # boundaries down: camera values remain, the NTA rollup is a Missing
    svc3 = make_services([DownAdapter(FeedName.BOUNDARIES)], store=store)
    samples3, _, missing3 = await current_samples(svc3, ["density.persons"])
    assert ("camera", "c1") in by(samples3, "density.persons")
    assert ("nta", "MN0502") not in by(samples3, "density.persons")
    assert {m.feed for m in missing3} == {"boundaries"}


async def test_unknown_metric_raises() -> None:
    with pytest.raises(ValueError, match="unknown metric"):
        await current_samples(make_services(), ["nope"])
