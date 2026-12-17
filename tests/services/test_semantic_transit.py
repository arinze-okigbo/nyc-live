"""transit_status: every section's happy path and degraded paths, offline.

All records below are hand-built inputs for exercising the aggregation logic (labelled
synthetic); they are not upstream fixtures and are never presented as real data.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any, cast

import httpx
import pytest

from nyc_live.cache import CachedFeed, FeedRegistry
from nyc_live.config import Settings
from nyc_live.contracts import (
    ElevatorEquipmentType,
    ElevatorOutage,
    FeedName,
    Snapshot,
    StopTimeUpdate,
    SubwayAlert,
    SubwayTrip,
    TransitAgency,
    TransitAlert,
    TransitStopTime,
    TransitTrip,
    now_utc,
)
from nyc_live.feeds import ADAPTER_SPECS
from nyc_live.services.registry import Services
from nyc_live.services.semantic.metrics import get_metric
from nyc_live.services.semantic.transit import transit_status
from nyc_live.services.semantic.types import Missing, Section
from tests.mcp.conftest import DownAdapter, StaticAdapter, buses

KEY_GATED = {FeedName.MTA_BUS, FeedName.NY511_CAMERAS}


class LaggedAdapter[R: Any](StaticAdapter[R]):
    """StaticAdapter whose snapshot carries an upstream timestamp `lag_s` seconds old."""

    def __init__(self, name: FeedName, records: list[R], lag_s: float) -> None:
        super().__init__(name, records)
        self.lag_s = lag_s

    async def fetch(self) -> Snapshot[R]:
        snap = await super().fetch()
        return snap.model_copy(
            update={"upstream_generated_at": snap.fetched_at - timedelta(seconds=self.lag_s)}
        )


def _trip(trip_id: str, route: str, stops: list[tuple[str, int]]) -> SubwayTrip:
    t = now_utc()
    return SubwayTrip(
        trip_id=trip_id,
        route_id=route,
        feed_slug="gtfs",
        stop_times=[
            StopTimeUpdate(stop_id=s, arrival=t + timedelta(seconds=sec)) for s, sec in stops
        ],
    )


def subway_trips() -> list[SubwayTrip]:
    return [
        # route 1: two trains at 127N 360 s apart, plus one at 142N
        _trip("t1", "1", [("142N", 120), ("127N", 240)]),
        _trip("t2", "1", [("127N", 600)]),
        # route A: three trains at A27N, gaps 300 s and 900 s
        _trip("t3", "A", [("A27N", 100)]),
        _trip("t4", "A", [("A27N", 400)]),
        _trip("t5", "A", [("A27N", 1300)]),
        # route 6: a trip with no predictions at all
        SubwayTrip(trip_id="t6", route_id="6", feed_slug="gtfs", stop_times=[]),
    ]


def subway_alerts() -> list[SubwayAlert]:
    out = [SubwayAlert(id="a1", header="1 trains skip South Ferry", routes=["1"])]
    out += [
        SubwayAlert(id=f"g{i}", header=f"GS shuttle notice {i}", routes=["GS"]) for i in range(5)
    ]
    out.append(SubwayAlert(id="sys", header="System-wide notice"))  # no route
    return out


def rail_trips(agency: TransitAgency, delays: list[list[int | None]]) -> list[TransitTrip]:
    t = now_utc()
    return [
        TransitTrip(
            agency=agency,
            trip_id=f"{agency.value}-{i}",
            stop_times=[
                TransitStopTime(stop_id=f"s{j}", arrival=t + timedelta(minutes=j), delay_s=d)
                for j, d in enumerate(ds)
            ],
        )
        for i, ds in enumerate(delays)
    ]


def rail_alerts() -> list[TransitAlert]:
    return [
        TransitAlert(agency=TransitAgency.LIRR, id="r1", header="LIRR Babylon branch delays"),
        TransitAlert(agency=TransitAgency.METRO_NORTH, id="r2", header="Hudson line suspended"),
    ]


def elevators() -> list[ElevatorOutage]:
    def o(i: str, station: str, routes: list[str], **kw: Any) -> ElevatorOutage:
        return ElevatorOutage(
            equipment_id=i,
            equipment_type=ElevatorEquipmentType.ELEVATOR,
            station=station,
            routes=routes,
            **kw,
        )

    return [
        o("e1", "Times Sq-42 St", ["1", "2", "3"], is_ada=True),
        o("e2", "Times Sq-42 St", ["1", "2", "3"]),
        o("e3", "14 St-Union Sq", ["L", "4"]),
        o("e4", "Fulton St", ["A"], is_upcoming=True),
    ]


def default_overrides() -> dict[FeedName, Any]:
    return {
        FeedName.MTA_SUBWAY: StaticAdapter(FeedName.MTA_SUBWAY, subway_trips()),
        FeedName.MTA_SUBWAY_ALERTS: StaticAdapter(FeedName.MTA_SUBWAY_ALERTS, subway_alerts()),
        FeedName.LIRR: StaticAdapter(
            FeedName.LIRR,
            rail_trips(TransitAgency.LIRR, [[0, 60, 400], [None, None], [120, 330], [10]]),
        ),
        FeedName.METRO_NORTH: StaticAdapter(
            FeedName.METRO_NORTH, rail_trips(TransitAgency.METRO_NORTH, [[None, None]])
        ),
        FeedName.COMMUTER_RAIL_ALERTS: StaticAdapter(FeedName.COMMUTER_RAIL_ALERTS, rail_alerts()),
        FeedName.NYC_FERRY: StaticAdapter(
            FeedName.NYC_FERRY,
            [
                TransitTrip(agency=TransitAgency.NYC_FERRY, trip_id="f1", route_name="East River"),
                TransitTrip(agency=TransitAgency.NYC_FERRY, trip_id="f2", route_name="East River"),
                TransitTrip(agency=TransitAgency.NYC_FERRY, trip_id="f3", route_name="Astoria"),
            ],
        ),
        FeedName.MTA_ELEVATOR_OUTAGES: StaticAdapter(FeedName.MTA_ELEVATOR_OUTAGES, elevators()),
    }


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as c:
        yield c


def make_services(
    settings: Settings,
    http: httpx.AsyncClient,
    overrides: dict[FeedName, Any],
    *,
    drop: frozenset[FeedName] = frozenset(),
) -> Services:
    adapters: list[Any] = []
    for spec in ADAPTER_SPECS:
        if spec.feed in drop:
            continue
        adapters.append(
            overrides.get(spec.feed)
            or StaticAdapter(spec.feed, [], configured=spec.feed not in KEY_GATED)
        )
    return Services(
        settings=settings,
        client=http,
        registry=FeedRegistry(CachedFeed(a) for a in adapters),
        frames=cast(Any, None),
        store=None,
    )


@pytest.fixture
def svc(settings: Settings, http: httpx.AsyncClient) -> Services:
    return make_services(settings, http, default_overrides())


def sec(ans: Any, name: str) -> Section:
    s = ans.sections[name]
    assert isinstance(s, Section), s
    return s


def route(ans: Any, rid: str) -> dict[str, Any]:
    return next(r for r in sec(ans, "subway").data["routes"] if r["route_id"] == rid)


# -- happy paths ----------------------------------------------------------------------


async def test_subway_routes_headways_alerts_and_proxy_note(svc: Services) -> None:
    ans = await transit_status(svc, mode="subway")
    assert set(ans.sections) == {"subway", "elevators"}
    s = sec(ans, "subway")
    assert get_metric("subway.headway_s_median").proxy_note in s.notes
    r1, ra = route(ans, "1"), route(ans, "A")
    assert (r1["status"], r1["trains_active"], r1["headway_s_median"]) == ("alerts", 2, 360.0)
    assert r1["headway_s_max"] == 360.0
    assert r1["active_alerts"] == ["1 trains skip South Ferry"]
    assert (ra["status"], ra["trains_active"], ra["alerts_total"]) == ("running", 3, 0)
    assert (ra["headway_s_median"], ra["headway_s_max"]) == (600.0, 900.0)
    assert route(ans, "6")["status"] == "no_trains_seen"
    assert route(ans, "6")["headway_s_median"] is None
    assert s.data["alerts_without_route"] == 1
    assert {p.feed for p in s.provenance} == {"mta_subway", "mta_subway_alerts"}
    assert ans.counts["subway_trains"] == 5
    assert any("Subway:" in line and "routes" in line for line in ans.summary)


async def test_alert_headers_capped_at_three_per_route(svc: Services) -> None:
    gs = route(await transit_status(svc, mode="subway"), "GS")
    assert gs["alerts_total"] == 5
    assert len(gs["active_alerts"]) == 3
    assert gs["status"] == "alerts"


async def test_rail_delays_and_alerts(svc: Services) -> None:
    ans = await transit_status(svc, mode="rail")
    assert set(ans.sections) == {"rail"}
    s = sec(ans, "rail")
    lirr = next(e for e in s.data["agencies"] if e["agency"] == "lirr")
    # published delays 0,60,400,120,330,10 -> sorted 0,10,60,120,330,400
    assert lirr["trips_active"] == 4
    assert lirr["trips_with_published_delay"] == 3
    assert lirr["delay_s_median"] == 90.0
    assert lirr["delay_s_p90"] == 400.0
    assert lirr["trips_delayed_ge_300s"] == 2
    assert lirr["active_alerts"] == ["LIRR Babylon branch delays"]
    mnr = next(e for e in s.data["agencies"] if e["agency"] == "metro_north")
    assert mnr["delay_s_median"] is None and mnr["trips_active"] == 1
    assert mnr["active_alerts"] == ["Hudson line suspended"]
    assert any("publishes no per-stop delay" in n for n in s.notes)
    assert not any("may not be real time" in n for n in s.notes)


async def test_rail_lag_note_when_upstream_older_than_60s(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    ov = default_overrides()
    ov[FeedName.LIRR] = LaggedAdapter(
        FeedName.LIRR, rail_trips(TransitAgency.LIRR, [[30]]), lag_s=125
    )
    ov[FeedName.METRO_NORTH] = LaggedAdapter(
        FeedName.METRO_NORTH, rail_trips(TransitAgency.METRO_NORTH, [[5]]), lag_s=20
    )
    ans = await transit_status(make_services(settings, http, ov), mode="rail")
    s = sec(ans, "rail")
    lag_notes = [n for n in s.notes if "data may not be real time" in n]
    assert len(lag_notes) == 1 and "LIRR" in lag_notes[0] and "125" in lag_notes[0]
    lirr = next(e for e in s.data["agencies"] if e["agency"] == "lirr")
    assert lirr["upstream_lag_s"] == 125.0
    assert any(p.upstream_generated_at is not None for p in s.provenance)


async def test_ferry_section(svc: Services) -> None:
    ans = await transit_status(svc, mode="ferry")
    s = sec(ans, "ferry")
    assert s.data["trips_active"] == 3
    assert s.data["routes_seen"] == ["Astoria", "East River"]
    assert ans.counts["ferry_trips"] == 3


async def test_elevators_count_and_top_stations(svc: Services) -> None:
    s = sec(await transit_status(svc, mode="subway"), "elevators")
    assert s.data["outages_active"] == 3  # the upcoming one is excluded
    assert s.data["upcoming_outages"] == 1
    assert s.data["outages_ada"] == 1
    assert s.data["top_stations"][0] == {"station": "Times Sq-42 St", "outages": 2}


async def test_bus_section_when_configured(settings: Settings, http: httpx.AsyncClient) -> None:
    ov = default_overrides()
    ov[FeedName.MTA_BUS] = StaticAdapter(FeedName.MTA_BUS, buses())
    ans = await transit_status(make_services(settings, http, ov), mode="bus")
    s = sec(ans, "bus")
    assert s.data["vehicles_active"] == 2 and s.data["routes_seen"] == 2


async def test_mode_all_has_every_section(svc: Services) -> None:
    ans = await transit_status(svc)
    assert set(ans.sections) == {"subway", "rail", "ferry", "bus", "elevators"}


# -- degraded paths -------------------------------------------------------------------


async def test_bus_not_configured_names_the_key(svc: Services) -> None:
    ans = await transit_status(svc, mode="bus")
    m = ans.sections["bus"]
    assert isinstance(m, Missing)
    assert m.reason == "not_configured" and m.feed == "mta_bus"
    assert "MTA_BUS_TIME_API_KEY" in m.message
    assert m.provenance is not None and m.provenance.status == "not_configured"


async def test_feed_down_is_missing_not_zero(settings: Settings, http: httpx.AsyncClient) -> None:
    ov = default_overrides()
    ov[FeedName.MTA_SUBWAY] = DownAdapter(FeedName.MTA_SUBWAY)
    ov[FeedName.NYC_FERRY] = DownAdapter(FeedName.NYC_FERRY)
    ov[FeedName.MTA_ELEVATOR_OUTAGES] = DownAdapter(FeedName.MTA_ELEVATOR_OUTAGES)
    ov[FeedName.LIRR] = DownAdapter(FeedName.LIRR)
    ans = await transit_status(make_services(settings, http, ov))
    for name in ("subway", "ferry", "elevators"):
        m = ans.sections[name]
        assert isinstance(m, Missing), name
        assert m.reason == "upstream_http"
        assert m.provenance is not None and m.provenance.status == "error"
    # one agency down, one up: partial section, never a fake zero for the down one
    s = sec(ans, "rail")
    lirr = next(e for e in s.data["agencies"] if e["agency"] == "lirr")
    assert lirr["available"] is False and "upstream_http" in lirr["error"]
    assert "trips_active" not in lirr
    assert any(p.status == "error" for p in s.provenance)
    assert "subway" not in ans.counts and "ferry_trips" not in ans.counts


async def test_all_rail_feeds_down_is_missing(settings: Settings, http: httpx.AsyncClient) -> None:
    ov = default_overrides()
    ov[FeedName.LIRR] = DownAdapter(FeedName.LIRR)
    ov[FeedName.METRO_NORTH] = DownAdapter(FeedName.METRO_NORTH)
    ans = await transit_status(make_services(settings, http, ov), mode="rail")
    assert isinstance(ans.sections["rail"], Missing)


async def test_subway_alerts_down_gives_null_alerts_not_zero(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    ov = default_overrides()
    ov[FeedName.MTA_SUBWAY_ALERTS] = DownAdapter(FeedName.MTA_SUBWAY_ALERTS)
    ans = await transit_status(make_services(settings, http, ov), mode="subway")
    s = sec(ans, "subway")
    r1 = route(ans, "1")
    assert r1["alerts_total"] is None and r1["active_alerts"] is None
    assert any("alerts feed unavailable" in n for n in s.notes)
    assert any(p.feed == "mta_subway_alerts" and p.status == "error" for p in s.provenance)


async def test_feed_absent_from_registry_is_not_configured(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    svc = make_services(
        settings,
        http,
        default_overrides(),
        drop=frozenset({FeedName.NYC_FERRY, FeedName.MTA_ELEVATOR_OUTAGES}),
    )
    ans = await transit_status(svc)
    for name in ("ferry", "elevators"):
        m = ans.sections[name]
        assert isinstance(m, Missing) and m.reason == "not_configured"


# -- line filter ----------------------------------------------------------------------


@pytest.mark.parametrize("line", ["a", "A", " a "])
async def test_subway_line_filter_is_case_insensitive(svc: Services, line: str) -> None:
    ans = await transit_status(svc, line=line)
    assert set(ans.sections) == {"subway", "elevators"}
    routes = sec(ans, "subway").data["routes"]
    assert [r["route_id"] for r in routes] == ["A"]
    assert ans.scope["line"] == "a"


async def test_line_filter_filters_elevators_by_route(svc: Services) -> None:
    s = sec(await transit_status(svc, line="1"), "elevators")
    assert s.data["outages_active"] == 2
    assert s.data["upcoming_outages"] is None
    assert any("route 1" in n for n in s.notes)


@pytest.mark.parametrize("line", ["lirr", "LIRR"])
async def test_line_lirr_only_that_agency(svc: Services, line: str) -> None:
    ans = await transit_status(svc, line=line)
    assert set(ans.sections) == {"rail"}
    assert [e["agency"] for e in sec(ans, "rail").data["agencies"]] == ["lirr"]


@pytest.mark.parametrize("line", ["metro-north", "mnr", "MNR"])
async def test_line_metro_north_aliases(svc: Services, line: str) -> None:
    ans = await transit_status(svc, line=line)
    assert [e["agency"] for e in sec(ans, "rail").data["agencies"]] == ["metro_north"]


async def test_line_ferry(svc: Services) -> None:
    ans = await transit_status(svc, line="ferry")
    assert set(ans.sections) == {"ferry"}


async def test_unknown_line_lists_valid_lines_from_data(svc: Services) -> None:
    with pytest.raises(ValueError) as ei:
        await transit_status(svc, line="Q99")
    msg = str(ei.value)
    for valid in ("1", "A", "6", "GS", "ferry", "lirr", "metro-north"):
        assert valid in msg


async def test_line_conflicting_with_mode_raises(svc: Services) -> None:
    with pytest.raises(ValueError, match="subway line"):
        await transit_status(svc, mode="rail", line="A")


async def test_unknown_line_not_rejected_when_subway_feed_down(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    ov = default_overrides()
    ov[FeedName.MTA_SUBWAY] = DownAdapter(FeedName.MTA_SUBWAY)
    ans = await transit_status(make_services(settings, http, ov), line="Q99")
    assert isinstance(ans.sections["subway"], Missing)
