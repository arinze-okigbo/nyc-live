"""Raw feed tools for the Phase 2 feeds: each returns an Envelope dump (see server.py)."""

from __future__ import annotations

from typing import Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from nyc_live import services as svc_api
from nyc_live.contracts import (
    AirQualityReading,
    Collision,
    ElevatorOutage,
    FeedName,
    NY511Event,
    PermittedEvent,
    RestaurantInspection,
    StreetClosure,
    TransitAlert,
    TransitTrip,
)
from nyc_mcp._helpers import GetServices, dump, geo, get_feed, keep

RailAgency = Literal["lirr", "metro_north"]


def _same(value: str | None, wanted: str) -> bool:
    return value is not None and value.strip().upper() == wanted.strip().upper()


def _borough_filter(borough: str | None) -> Any:
    if borough is None:
        return lambda _r: True
    if not borough.strip():
        raise ToolError("borough must not be empty")
    return lambda r: _same(r.borough, borough)


def _limit(limit: int) -> int:
    return max(1, min(limit, 1000))


def _register_city_tools(mcp: FastMCP, get: GetServices) -> None:
    @mcp.tool
    async def elevator_outages(*, station: str | None = None, limit: int = 100) -> dict[str, Any]:
        """MTA subway elevator and escalator outages (Envelope[ElevatorOutage]); 5 minute TTL.

        Each record has `equipment_id`, `equipment_type` ("elevator"/"escalator"), `station`,
        `routes`, `serving`, `is_ada`, `reason`, `outage_started`, `estimated_return`,
        `is_upcoming` (true for a scheduled future outage that is NOT out yet) and
        `is_maintenance`. `station` is a case-insensitive substring match on the station
        name. `lat`/`lon` are present only when the station could be joined to the static
        stop list; unplaced outages are still real. `status="stale"` means the last good
        list is served (see `fetched_at` and `error`); `status="error"` means the MTA feed
        is unavailable, so do not assume elevators are working.
        Example: elevator_outages(station="Times Sq").
        """
        env = await get_feed(get(), FeedName.MTA_ELEVATOR_OUTAGES, ElevatorOutage)
        if station:
            needle = station.strip().lower()
            env = keep(env, lambda o: needle in o.station.lower())
        return dump(svc_api.nearby(env, None, limit=_limit(limit)))

    @mcp.tool
    async def air_quality(*, limit: int = 20) -> dict[str, Any]:
        """Hourly modelled US AQI and pollutant levels for NYC (Envelope[AirQualityReading]).

        Each record has `observed_at`, `us_aqi`, `pm2_5`, `pm10`, `ozone`,
        `nitrogen_dioxide` (ug/m3) and the lat/lon of the Open-Meteo model grid point
        sampled, which can be a kilometre or two from the requested place. This is model
        output, not an EPA monitor reading. Any pollutant field can be null.
        `status="stale"` means the last good reading is served (see `fetched_at`);
        `status="error"` means Open-Meteo is unavailable and no AQI is known.
        Example: air_quality().
        """
        env = await get_feed(get(), FeedName.AIR_QUALITY, AirQualityReading)
        return dump(svc_api.nearby(env, None, limit=_limit(limit)))

    @mcp.tool
    async def restaurant_inspections(
        *,
        lat: float | None = None,
        lon: float | None = None,
        radius_m: float = 500,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Latest DOHMH restaurant inspection per restaurant (Envelope[RestaurantInspection]); 6 hour TTL.

        One record per restaurant (`camis`) with `dba`, `cuisine`, address parts,
        `inspection_date`, `score` (lower is better), `grade`, `critical_flag`,
        `inspection_type` and the `violations` cited on that visit. `grade` can be null
        (pending or ungraded visit): null is not a failing grade. With `lat`/`lon`,
        restaurants within `radius_m` metres nearest first with `distance_m` set; records
        without coordinates are dropped under a geo filter. `status="stale"` means the
        last good snapshot is served; `status="error"` means the Socrata endpoint is
        unavailable. Example: restaurant_inspections(lat=40.758, lon=-73.9855, radius_m=300).
        """
        env = await get_feed(get(), FeedName.DOHMH_INSPECTIONS, RestaurantInspection)
        return dump(svc_api.nearby(env, geo(lat, lon, radius_m), limit=_limit(limit)))

    @mcp.tool
    async def traffic_events_511(
        *,
        lat: float | None = None,
        lon: float | None = None,
        radius_m: float = 2000,
        limit: int = 100,
    ) -> dict[str, Any]:
        """NYC traffic incidents, closures, roadwork and special events from 511NY (Envelope[NY511Event]); 2 minute TTL.

        Each record has `id`, `event_type`, `event_subtype`, `severity` ("unknown",
        "minor", "moderate", "major"), `description`, `roadway`, `direction`, `county`,
        `lanes_affected`, `started_at` and lat/lon. Only events inside the NYC bounding
        box are kept. With `lat`/`lon`, events within `radius_m` metres nearest first.
        `status="stale"` means the last good list is served; `status="error"` means
        511NY is unavailable (not that the roads are clear).
        Example: traffic_events_511(lat=40.7033, lon=-74.017, radius_m=3000).
        """
        env = await get_feed(get(), FeedName.NY511_EVENTS, NY511Event)
        return dump(svc_api.nearby(env, geo(lat, lon, radius_m), limit=_limit(limit)))


def _register_transit_tools(mcp: FastMCP, get: GetServices) -> None:
    @mcp.tool
    async def rail_trips(*, agency: RailAgency, limit: int = 50) -> dict[str, Any]:
        """Active LIRR or Metro-North trips with realtime stop times (Envelope[TransitTrip]).

        `agency` is "lirr" or "metro_north". Each record has `trip_id`, `route_id`,
        `route_name`, `headsign`, `vehicle_status`, `current_stop_id`, `stop_times`
        (stop name, arrival, departure, `delay_s`, `track`) and lat/lon when the vehicle
        position is published (Metro-North publishes none). `delay_s` is the upstream's
        published delay in seconds; null means "not published", never "on time".
        `status="stale"` means the last good snapshot is served (see `fetched_at`);
        `status="error"` means the agency feed is unavailable.
        Example: rail_trips(agency="lirr", limit=10).
        """
        feed = FeedName.LIRR if agency == "lirr" else FeedName.METRO_NORTH
        env = await get_feed(get(), feed, TransitTrip)
        return dump(svc_api.nearby(env, None, limit=_limit(limit)))

    @mcp.tool
    async def commuter_rail_alerts(*, limit: int = 100) -> dict[str, Any]:
        """Active LIRR and Metro-North service alerts merged (Envelope[TransitAlert]).

        Each record has `agency`, `id`, `header`, `description`, `routes`, `stop_ids`,
        `effect`, `active_from`, `active_until` and `updated_at`. An empty record list
        with `status="fresh"` means the agencies published no active alert.
        `status="stale"` means the last good alerts are served (see `fetched_at`);
        `status="error"` means the alerts feed is unavailable and absence of alerts
        cannot be assumed. Example: commuter_rail_alerts().
        """
        env = await get_feed(get(), FeedName.COMMUTER_RAIL_ALERTS, TransitAlert)
        return dump(svc_api.nearby(env, None, limit=_limit(limit)))

    @mcp.tool
    async def ferry_trips(*, limit: int = 50) -> dict[str, Any]:
        """Active NYC Ferry trips with realtime stop times (Envelope[TransitTrip]).

        Same record shape as `rail_trips`: `trip_id`, `route_id`, `route_name`,
        `headsign`, `vehicle_status`, `stop_times` and the vessel lat/lon. NYC Ferry
        publishes no `delay_s`, so it is always null here (not "on time").
        `status="stale"` means the last good snapshot is served (see `fetched_at`);
        `status="error"` means the ferry feed is unavailable.
        Example: ferry_trips(limit=20).
        """
        env = await get_feed(get(), FeedName.NYC_FERRY, TransitTrip)
        return dump(svc_api.nearby(env, None, limit=_limit(limit)))


def _register_civic_tools(mcp: FastMCP, get: GetServices) -> None:
    @mcp.tool
    async def collisions(
        *,
        lat: float | None = None,
        lon: float | None = None,
        radius_m: float = 500,
        borough: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Recent NYPD-reported motor vehicle collisions (Envelope[Collision]); historical, not live.

        The dataset publishes a few days behind, so the newest crash is typically 2-4 days
        old; check `fetched_at` and each `crashed_at`. Records carry `crashed_at`,
        `borough`, `on_street`, `cross_street`, `persons_injured`, `persons_killed`,
        pedestrian / cyclist / motorist splits, `contributing_factors`, `vehicle_types`
        and lat/lon when geocoded (ungeocoded crashes are dropped under a geo filter).
        `borough` is MANHATTAN, BROOKLYN, QUEENS, BRONX or STATEN ISLAND
        (case-insensitive). `status="stale"` means the last good snapshot is served;
        `status="error"` means the Socrata endpoint is unavailable.
        Example: collisions(borough="BROOKLYN", limit=20).
        """
        env = await get_feed(get(), FeedName.COLLISIONS, Collision)
        env = keep(env, _borough_filter(borough))
        return dump(svc_api.nearby(env, geo(lat, lon, radius_m), limit=_limit(limit)))

    @mcp.tool
    async def permitted_events(*, borough: str | None = None, limit: int = 50) -> dict[str, Any]:
        """NYC permitted events: parades, street fairs, sports, filming (Envelope[PermittedEvent]).

        Each record has `event_id`, `name`, `event_type`, `agency`, `borough`, `location`
        (free text), `starts_at`, `ends_at`, `street_closure_type`, `community_boards`
        and `police_precincts`. The dataset has NO coordinates, so lat/lon are normally
        null and there is no geo filter; filter by `borough` (MANHATTAN, BROOKLYN, QUEENS,
        BRONX or STATEN ISLAND, case-insensitive). `status="stale"` means the last good
        snapshot is served; `status="error"` means the Socrata endpoint is unavailable.
        Example: permitted_events(borough="MANHATTAN", limit=25).
        """
        env = await get_feed(get(), FeedName.PERMITTED_EVENTS, PermittedEvent)
        env = keep(env, _borough_filter(borough))
        return dump(svc_api.nearby(env, None, limit=_limit(limit)))

    @mcp.tool
    async def street_closures(
        *,
        lat: float | None = None,
        lon: float | None = None,
        radius_m: float = 1000,
        borough: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Construction street closures by block (Envelope[StreetClosure]).

        Each record has `id`, `segment_id`, `on_street`, `from_street`, `to_street`,
        `borough`, `purpose`, `work_starts`, `work_ends`, `lines` (closed block polylines
        as (lat, lon) pairs) and a representative lat/lon. With `lat`/`lon`, closures
        within `radius_m` metres nearest first with `distance_m` set. `borough` is
        MANHATTAN, BROOKLYN, QUEENS, BRONX or STATEN ISLAND (case-insensitive).
        `status="stale"` means the last good snapshot is served; `status="error"` means
        the Socrata endpoint is unavailable. Example: street_closures(lat=40.758,
        lon=-73.9855, radius_m=800).
        """
        env = await get_feed(get(), FeedName.STREET_CLOSURES, StreetClosure)
        env = keep(env, _borough_filter(borough))
        return dump(svc_api.nearby(env, geo(lat, lon, radius_m), limit=_limit(limit)))


def _register_place_tools(mcp: FastMCP, get: GetServices) -> None:
    # Imported here, after `nyc_live.services.semantic` is loaded by server.py: places.py
    # and semantic/now.py currently import each other, so importing places first fails.
    from nyc_live.services import places  # noqa: PLC0415

    @mcp.tool
    async def locate(*, lat: float, lon: float) -> dict[str, Any]:
        """Which borough and neighborhood (2020 NTA) contain a point.

        Returns `{"status": "ok", "match": {...}, "provenance": [...]}` where `match` is a
        PlaceMatch (`kind="point"`, `borough` upper-case, `nta` code, `nta_name`,
        `suggested_radius_m`) built from the boundaries feed, which is cached for a day.
        A point outside NYC is a tool error saying so. If the boundaries feed is down
        or unconfigured the result is `{"status": "error", "match": null, ...}` with the
        reason and provenance: that is not the same as "outside NYC".
        Example: locate(lat=40.758, lon=-73.9855).
        """
        try:
            match, prov = await places.locate_point(get(), lat, lon)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        provenance = [p.model_dump(mode="json") for p in prov]
        if match is not None:
            return {
                "status": "ok",
                "match": match.model_dump(mode="json"),
                "provenance": provenance,
            }
        failed = [p for p in prov if p.status in ("error", "not_configured", "never_fetched")]
        if failed:
            return {
                "status": "error",
                "match": None,
                "error": "; ".join(f"{p.feed}: {p.error or p.status}" for p in failed),
                "provenance": provenance,
            }
        raise ToolError(f"({lat}, {lon}) is not inside any NYC borough boundary")

    @mcp.tool
    async def resolve_place(*, query: str, limit: int = 5) -> dict[str, Any]:
        """Resolve a place name to coordinates, borough and NTA, best match first.

        Tries subway station names, neighborhood (NTA) and borough names, DOT camera
        names and Citi Bike station names. Returns `{"status", "query", "matches",
        "provenance"}`; each match has `name`, `kind`, `method` ("exact", "alias",
        "prefix", "contains", "fuzzy"), `score` (0-1), lat/lon, `borough`, `nta`,
        `nta_name` and `suggested_radius_m`. `status` is "resolved", "not_resolved" (no
        match; street addresses are not geocoded) or "error" (no match and a feed needed
        for the lookup failed; see `provenance`). Never guesses a coordinate.
        Example: resolve_place(query="Times Square").
        """
        if not query.strip():
            raise ToolError("query must not be empty")
        try:
            matches, prov = await places.resolve_place(get(), query, limit=max(1, min(limit, 20)))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        status = "resolved"
        if not matches:
            failed = [p for p in prov if p.status in ("error", "not_configured")]
            status = "error" if failed else "not_resolved"
        return {
            "status": status,
            "query": query,
            "matches": [m.model_dump(mode="json") for m in matches],
            "provenance": [p.model_dump(mode="json") for p in prov],
        }


def register_raw_tools(mcp: FastMCP, get: GetServices) -> None:
    _register_city_tools(mcp, get)
    _register_transit_tools(mcp, get)
    _register_civic_tools(mcp, get)
    _register_place_tools(mcp, get)
