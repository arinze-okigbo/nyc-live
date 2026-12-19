"""Frozen shared contracts for nyc-live.

FREEZE RULE
-----------
This file is frozen after Phase 0. Every parallel agent codes against it and
none of them may edit it. If you need a change (new field, new table, new
enum member), STOP and report the exact change you need to the orchestrator.
Do not work around a missing field with `extra` data or a side channel.

CONVENTIONS
-----------
* All datetimes are timezone-aware UTC (`AwareDatetime`).
* Every record type is a frozen Pydantic model with `extra="forbid"`: adapters
  must map upstream fields explicitly, never pass raw payloads through.
* Every tool / API response is an `Envelope` and always carries `status`,
  `fetched_at`, `stale_after`, and `error`. Consumers must check `status`.
  `status == "error"` implies `records == []` and `error is not None`.
  There is no such thing as a silent empty result.
* Feeds never fabricate data. A missing upstream is an `Envelope(status="error")`
  or a raised `FeedUnavailable`, never synthetic fill.
* Geo filtering is done in the service layer over whole snapshots, so adapters
  stay parameterless and cacheable. Located records get `distance_m` set when a
  `GeoQuery` was applied.

VERSIONS
--------
0.1.0  Phase 0 baseline.
0.2.0  Upgrade Phase 2 (docs/upgrade-plan.md section 3). Additive only: nothing in
       0.1.0 was renamed, removed or narrowed, so every 0.1.0 producer and consumer
       keeps working unchanged.
       * FeedName: LIRR, METRO_NORTH, NYC_FERRY, COMMUTER_RAIL_ALERTS, COLLISIONS,
         PERMITTED_EVENTS, STREET_CLOSURES, BOUNDARIES (with DEFAULT_TTL entries).
       * Records: TransitAgency, TransitStopTime, TransitTrip, TransitAlert,
         Collision, PermittedEvent, StreetClosure, BoundaryKind, Boundary,
         WeatherHourlyPeriod; WeatherReport.hourly (defaults to []).
       * Envelope.upstream_generated_at (defaults to None): the data's own as-of
         time, copied from the Snapshot, so publish lag reaches tools and the UI.
       * DuckDB SCHEMA_VERSION 2: tables metric_samples and city_events_log, added
         with CREATE TABLE IF NOT EXISTS; existing tables are untouched, so a v1
         file upgrades in place by opening it writable.
       Considered and deliberately NOT added (stale upstreams, see
       docs/upgrade-log.md): DOT traffic speeds (i4gi-tjb9, no rows since
       2026-12-11) and film permits (tg4x-b46p, newest entry 2026-09-14).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

CONTRACTS_VERSION = "0.2.0"
SCHEMA_VERSION = 2


def now_utc() -> datetime:
    """The one clock every module uses. Patch this in tests, never `datetime.now`."""
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Feed identity, cadence, privacy constants
# ---------------------------------------------------------------------------


class FeedName(StrEnum):
    DOT_CAMERAS = "dot_cameras"
    DOT_CAMERA_FRAMES = "dot_camera_frames"
    MTA_SUBWAY = "mta_subway"  # trip updates + vehicle positions, all NYCT feeds merged
    MTA_SUBWAY_ALERTS = "mta_subway_alerts"
    MTA_SUBWAY_STOPS = "mta_subway_stops"  # static GTFS stops, needed to place trains on a map
    MTA_SUBWAY_SHAPES = (
        "mta_subway_shapes"  # static GTFS route polylines, for drawing lines on a map
    )
    CITIBIKE = "citibike"
    NYC_311 = "nyc_311"
    DOHMH_INSPECTIONS = "dohmh_inspections"
    WEATHER = "weather"
    MTA_BUS = "mta_bus"  # deferred: key-gated (MTA_BUS_TIME_API_KEY)
    NY511_CAMERAS = "ny511_cameras"  # deferred: key-gated (NY511_API_KEY)
    NY511_EVENTS = "ny511_events"  # incidents/closures/roadwork; answers keyless today
    MTA_ELEVATOR_OUTAGES = "mta_elevator_outages"  # accessibility equipment, keyless
    AIR_QUALITY = "air_quality"  # Open-Meteo US AQI, keyless
    DENSITY = "density"  # derived by nyc-vision, served from DuckDB
    WAREHOUSE = "warehouse"  # query_warehouse tool
    # --- 0.2.0 ---
    LIRR = "lirr"  # LIRR GTFS-rt trip updates + vehicle positions, keyless
    METRO_NORTH = "metro_north"  # Metro-North GTFS-rt, keyless
    NYC_FERRY = "nyc_ferry"  # NYC Ferry GTFS-rt trip updates + vehicle positions, keyless
    COMMUTER_RAIL_ALERTS = "commuter_rail_alerts"  # LIRR + Metro-North service alerts merged
    COLLISIONS = "collisions"  # NYPD motor vehicle collisions (Socrata h9gi-nx95), ~3 day lag
    PERMITTED_EVENTS = "permitted_events"  # NYC permitted events (Socrata tvpp-9vvx)
    STREET_CLOSURES = "street_closures"  # construction street closures (Socrata i6b5-j7bu)
    BOUNDARIES = "boundaries"  # borough + NTA polygons (Socrata gthc-hcne, 9nt8-h7nd)


DEFAULT_TTL: dict[FeedName, timedelta] = {
    FeedName.DOT_CAMERAS: timedelta(minutes=10),
    FeedName.DOT_CAMERA_FRAMES: timedelta(seconds=2),
    FeedName.MTA_SUBWAY: timedelta(seconds=30),
    FeedName.MTA_SUBWAY_ALERTS: timedelta(seconds=60),
    FeedName.MTA_SUBWAY_STOPS: timedelta(hours=24),
    FeedName.MTA_SUBWAY_SHAPES: timedelta(hours=24),  # same static bundle/cadence as stops
    FeedName.CITIBIKE: timedelta(seconds=60),
    FeedName.NYC_311: timedelta(minutes=5),
    FeedName.DOHMH_INSPECTIONS: timedelta(hours=6),
    FeedName.WEATHER: timedelta(minutes=5),
    FeedName.MTA_BUS: timedelta(seconds=30),
    FeedName.NY511_CAMERAS: timedelta(minutes=10),
    FeedName.NY511_EVENTS: timedelta(minutes=2),
    FeedName.MTA_ELEVATOR_OUTAGES: timedelta(minutes=5),
    FeedName.AIR_QUALITY: timedelta(hours=1),  # upstream publishes hourly; see interval
    FeedName.DENSITY: timedelta(seconds=60),
    FeedName.WAREHOUSE: timedelta(seconds=0),
    FeedName.LIRR: timedelta(seconds=30),
    FeedName.METRO_NORTH: timedelta(seconds=30),
    FeedName.NYC_FERRY: timedelta(seconds=30),
    FeedName.COMMUTER_RAIL_ALERTS: timedelta(seconds=60),
    FeedName.COLLISIONS: timedelta(hours=1),  # upstream publishes daily with a multi-day lag
    FeedName.PERMITTED_EVENTS: timedelta(hours=1),
    FeedName.STREET_CLOSURES: timedelta(hours=6),
    FeedName.BOUNDARIES: timedelta(days=7),  # reference geometry, changes on redistricting
}
"""Minimum poll interval AND the freshness window used to compute `stale_after`."""

CAMERA_FRAME_MIN_INTERVAL = timedelta(seconds=2)
"""DOT frames refresh about every 2 s. Never fetch the same camera faster than this."""

FRAME_BUFFER_MAX_FRAMES_PER_CAMERA = 1
FRAME_BUFFER_MAX_AGE = timedelta(minutes=10)
"""Privacy: raw frames live only in memory, one per camera, evicted after this age.
Frames are never written to disk. See docs/privacy.md."""

NYC_CENTER = (40.7128, -74.0060)
NYC_BBOX = (40.4774, -74.2591, 40.9176, -73.7004)
"""(min_lat, min_lon, max_lat, max_lon). Used for sanity-checking upstream coordinates."""


# ---------------------------------------------------------------------------
# Base models
# ---------------------------------------------------------------------------


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, ser_json_bytes="base64")


class Located(StrictModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    distance_m: float | None = Field(
        default=None, description="Set only when the result was filtered by a GeoQuery."
    )


class MaybeLocated(StrictModel):
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    distance_m: float | None = None


@runtime_checkable
class HasLatLon(Protocol):
    @property
    def lat(self) -> float | None: ...
    @property
    def lon(self) -> float | None: ...


class GeoQuery(StrictModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    radius_m: float = Field(default=1000, gt=0, le=50_000)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ErrorKind(StrEnum):
    NOT_CONFIGURED = "not_configured"  # required key missing; feed intentionally skipped
    UPSTREAM_HTTP = "upstream_http"  # non-2xx from upstream
    UPSTREAM_TIMEOUT = "upstream_timeout"
    UPSTREAM_PARSE = "upstream_parse"  # body did not match expected shape
    RATE_LIMITED = "rate_limited"
    NOT_FOUND = "not_found"  # e.g. unknown camera id
    INTERNAL = "internal"


class FeedError(StrictModel):
    kind: ErrorKind
    message: str
    feed: FeedName
    url: str | None = None
    upstream_status: int | None = None
    occurred_at: AwareDatetime
    retry_after_s: float | None = None


class FeedUnavailable(Exception):
    """Raised by adapters when a feed cannot be served. Always loud, never empty."""

    def __init__(
        self,
        feed: FeedName,
        message: str,
        *,
        kind: ErrorKind = ErrorKind.UPSTREAM_HTTP,
        url: str | None = None,
        upstream_status: int | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(f"{feed.value}: {message}")
        self.feed = feed
        self.message = message
        self.kind = kind
        self.url = url
        self.upstream_status = upstream_status
        self.retry_after_s = retry_after_s

    def to_model(self) -> FeedError:
        return FeedError(
            kind=self.kind,
            message=self.message,
            feed=self.feed,
            url=self.url,
            upstream_status=self.upstream_status,
            occurred_at=now_utc(),
            retry_after_s=self.retry_after_s,
        )


class FeedNotConfigured(FeedUnavailable):
    """A key-gated feed whose key is absent. Adapters raise this from fetch()."""

    def __init__(self, feed: FeedName, env_var: str) -> None:
        super().__init__(feed, f"{env_var} is not set; feed skipped", kind=ErrorKind.NOT_CONFIGURED)
        self.env_var = env_var


# ---------------------------------------------------------------------------
# Snapshot (adapter output) and Envelope (tool / API output)
# ---------------------------------------------------------------------------


class Snapshot[RecordT: BaseModel](StrictModel):
    """One successful fetch of a whole feed. Adapters return this or raise."""

    feed: FeedName
    fetched_at: AwareDatetime
    stale_after: AwareDatetime
    source_url: str
    records: list[RecordT]
    upstream_generated_at: AwareDatetime | None = Field(
        default=None,
        description="Upstream's own timestamp (GTFS header, GBFS last_updated) when present.",
    )
    latency_ms: float | None = None


FeedStatus = Literal["fresh", "stale", "error"]


class Envelope[RecordT: BaseModel](StrictModel):
    """What every MCP tool and dashboard endpoint returns."""

    feed: FeedName
    status: FeedStatus
    fetched_at: AwareDatetime | None
    stale_after: AwareDatetime | None
    records: list[RecordT]
    error: FeedError | None = None
    query: GeoQuery | None = None
    total_before_filter: int | None = Field(
        default=None, description="Snapshot size before geo/limit filtering."
    )
    truncated: bool = False
    upstream_generated_at: AwareDatetime | None = Field(
        default=None,
        description=(
            "The data's own as-of time (copied from Snapshot.upstream_generated_at), when "
            "the upstream publishes one. `fetched_at` says when WE fetched; this says how "
            "current the upstream's data was -- e.g. 311 rows can be a day or more behind "
            "a fresh fetch. None means the upstream gives no such time, not 'now'."
        ),
    )

    @property
    def ok(self) -> bool:
        return self.status != "error"


class FeedHealth(StrictModel):
    feed: FeedName
    configured: bool
    status: FeedStatus | Literal["never_fetched"]
    ttl_s: float
    last_ok_at: AwareDatetime | None = None
    last_error: FeedError | None = None
    consecutive_failures: int = 0
    record_count: int | None = None


# ---------------------------------------------------------------------------
# Adapter protocols
# ---------------------------------------------------------------------------


@runtime_checkable
class FeedAdapter[RecordT: BaseModel](Protocol):
    """One upstream, one record type, no parameters.

    Implementations are constructed as `Adapter(client=httpx.AsyncClient, settings=Settings)`.
    `fetch()` returns a full Snapshot or raises FeedUnavailable. It must honour
    `DEFAULT_TTL[name]` as its own minimum upstream interval (the cache also
    enforces it, belt and braces). Never return an empty Snapshot when the
    upstream failed; raise.
    """

    name: FeedName
    ttl: timedelta

    def is_configured(self) -> bool: ...

    async def fetch(self) -> Snapshot[RecordT]: ...


@runtime_checkable
class FrameSource(Protocol):
    """Per-camera JPEG fetch with the 2 s cadence enforced per camera id."""

    async def get_frame(self, camera_id: str) -> CameraFrame: ...


# ---------------------------------------------------------------------------
# Record types: cameras
# ---------------------------------------------------------------------------


class CameraSource(StrEnum):
    NYC_DOT = "nyc_dot"
    NY511 = "ny511"


class Camera(Located):
    id: str = Field(description="Upstream id. DOT ids are UUIDs and rotate; never hardcode.")
    source: CameraSource
    name: str
    is_online: bool
    image_url: str
    area: str | None = None
    roadway: str | None = None
    direction: str | None = None


class CameraFrame(StrictModel):
    camera_id: str
    fetched_at: AwareDatetime
    stale_after: AwareDatetime
    content_type: str
    data: bytes = Field(repr=False, exclude=True)
    byte_size: int
    width: int | None = None
    height: int | None = None


class CameraFrameFetch(StrictModel):
    """Telemetry row for the <2 % frame-fetch failure gate."""

    camera_id: str
    ts: AwareDatetime
    ok: bool
    status_code: int | None = None
    latency_ms: float | None = None
    byte_size: int | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# Record types: subway
# ---------------------------------------------------------------------------

SubwayDirection = Literal["N", "S"]


class VehicleStatus(StrEnum):
    INCOMING_AT = "INCOMING_AT"
    STOPPED_AT = "STOPPED_AT"
    IN_TRANSIT_TO = "IN_TRANSIT_TO"


class StopTimeUpdate(StrictModel):
    stop_id: str
    arrival: AwareDatetime | None = None
    departure: AwareDatetime | None = None


class VehiclePosition(StrictModel):
    current_stop_id: str | None
    status: VehicleStatus | None
    timestamp: AwareDatetime | None
    current_stop_sequence: int | None = None


class SubwayTrip(StrictModel):
    trip_id: str
    route_id: str
    feed_slug: str = Field(description="e.g. 'gtfs-ace'; verified at runtime, 404s are fatal.")
    direction: SubwayDirection | None = None
    start_date: str | None = None
    stop_times: list[StopTimeUpdate]
    vehicle: VehiclePosition | None = None


class SubwayStop(Located):
    stop_id: str
    name: str
    parent_station: str | None = None
    routes: list[str] = Field(default_factory=list)


class SubwayRouteShape(StrictModel):
    """One physical path a subway route's trains travel, from static GTFS shapes.txt.

    A route has MANY shapes (branches, express/local segments, direction) -- every
    NYCT route in the live bundle has multiple, from 2 up to 35 -- so this is keyed by
    shape_id, the natural GTFS key, with route_id kept as a join for grouping/filtering.
    Never assume one shape per route.
    """

    shape_id: str
    route_id: str
    direction: SubwayDirection | None = None
    points: list[tuple[float, float]] = Field(
        min_length=2
    )  # (lat, lon), ordered by shape_pt_sequence


class SubwayAlert(StrictModel):
    id: str
    header: str
    description: str | None = None
    active_from: AwareDatetime | None = None
    active_until: AwareDatetime | None = None
    routes: list[str] = Field(default_factory=list)
    stop_ids: list[str] = Field(default_factory=list)
    effect: str | None = None
    updated_at: AwareDatetime | None = None


class SubwayArrival(StrictModel):
    """Derived, per-stop view served by `subway_arrivals`. Built by the service layer."""

    stop_id: str
    stop_name: str | None
    route_id: str
    trip_id: str
    direction: SubwayDirection | None
    arrival: AwareDatetime
    eta_s: float
    lat: float | None = None
    lon: float | None = None
    distance_m: float | None = None


# ---------------------------------------------------------------------------
# Record types: bus (deferred, key-gated)
# ---------------------------------------------------------------------------


class BusVehicle(Located):
    vehicle_id: str
    route_id: str | None
    trip_id: str | None
    bearing: float | None = None
    timestamp: AwareDatetime | None = None
    # SIRI MonitoredCall / Occupancy fields, present on ~99.9% of live vehicle activities
    # (verified live 2026-09-08) but absent on the ~0.1% not currently monitored -- all
    # optional, all None-defaulted, single existing consumer (dash's generic pass-through
    # route), so this is additive only.
    next_stop_id: str | None = None
    next_stop_name: str | None = None
    next_stop_eta: AwareDatetime | None = None
    next_stop_distance_m: float | None = None
    stops_away: int | None = None
    occupancy: str | None = None


# ---------------------------------------------------------------------------
# Record types: Citi Bike
# ---------------------------------------------------------------------------


class BikeStation(Located):
    station_id: str
    name: str
    capacity: int | None
    bikes_available: int
    ebikes_available: int | None
    docks_available: int
    is_renting: bool
    is_returning: bool
    is_installed: bool = True
    last_reported: AwareDatetime | None = None


# ---------------------------------------------------------------------------
# Record types: civic (Socrata) and weather
# ---------------------------------------------------------------------------


class ServiceRequest(MaybeLocated):
    unique_key: str
    created_at: AwareDatetime
    closed_at: AwareDatetime | None
    agency: str
    complaint_type: str
    descriptor: str | None
    status: str | None
    borough: str | None
    incident_zip: str | None = None
    incident_address: str | None = None
    location_type: str | None = None


class InspectionViolation(StrictModel):
    """One violation cited on a single inspection visit.

    DOHMH publishes one dataset row per violation, so a single visit spans many rows.
    The adapter collapses them onto the visit that cited them; this is that list's
    element type.
    """

    code: str | None = None
    description: str | None = None
    critical_flag: str | None = None


class RestaurantInspection(MaybeLocated):
    """One restaurant's most recent inspection visit -- one record per `camis`.

    DOHMH's dataset is one row per violation per visit, so the same restaurant appears
    many times upstream (measured: 500 raw rows covered only 140 restaurants). The
    adapter collapses that to the newest visit per restaurant, preferring the graded
    row when a date carries both a graded inspection and an ungraded ancillary one, so
    `grade`/`score` reflect what the restaurant actually got. Every violation from the
    surviving visit -- including the one mirrored in `violation_code` /
    `violation_description` -- is kept in `violations`.
    """

    camis: str
    dba: str | None
    boro: str | None
    building: str | None = None
    street: str | None = None
    zipcode: str | None = None
    cuisine: str | None = None
    inspection_date: AwareDatetime | None
    action: str | None = None
    violation_code: str | None = None
    violation_description: str | None = None
    critical_flag: str | None = None
    score: int | None = None
    grade: str | None = None
    grade_date: AwareDatetime | None = None
    inspection_type: str | None = None
    violations: list[InspectionViolation] = Field(default_factory=list)
    """Every violation cited on `inspection_date`. Empty when nothing was cited."""


class WeatherObservation(StrictModel):
    observed_at: AwareDatetime
    text: str | None
    temperature_c: float | None
    dewpoint_c: float | None = None
    humidity_pct: float | None = None
    wind_speed_kmh: float | None = None
    wind_gust_kmh: float | None = None
    wind_direction_deg: float | None = None
    pressure_pa: float | None = None
    visibility_m: float | None = None
    precip_last_hour_mm: float | None = None


class WeatherForecastPeriod(StrictModel):
    name: str
    start: AwareDatetime
    end: AwareDatetime
    is_daytime: bool
    temperature_c: float | None
    short_forecast: str
    precip_probability_pct: float | None = None
    wind_speed: str | None = None


class WeatherAlertSeverity(StrEnum):
    EXTREME = "Extreme"
    SEVERE = "Severe"
    MODERATE = "Moderate"
    MINOR = "Minor"
    UNKNOWN = "Unknown"


class WeatherAlert(StrictModel):
    """One active NWS alerts.weather.gov entry (heat advisory, flood warning, etc.).

    Distinct from WeatherForecastPeriod: a forecast period always exists and describes
    ordinary conditions; an alert exists only when NWS has issued one for the area, and
    an empty WeatherReport.alerts list is the normal, common case, not a failure.
    """

    id: str
    event: str
    headline: str | None
    severity: WeatherAlertSeverity
    urgency: str | None = None
    area_desc: str | None = None
    effective: AwareDatetime
    expires: AwareDatetime | None = None


class WeatherHourlyPeriod(StrictModel):
    """One hour of the NWS hourly forecast (`/gridpoints/{wfo}/{x},{y}/forecast/hourly`).

    Distinct from WeatherForecastPeriod (12 h day/night periods): this is the series
    that answers "is it about to rain". Units follow the rest of the contract (C,
    km/h); upstream nulls stay None.
    """

    start: AwareDatetime
    end: AwareDatetime
    is_daytime: bool
    temperature_c: float | None
    short_forecast: str
    precip_probability_pct: float | None = None
    dewpoint_c: float | None = None
    humidity_pct: float | None = None
    wind_speed_kmh: float | None = Field(
        default=None, description="Parsed from NWS strings like '3 mph'; None if unparseable."
    )
    wind_direction: str | None = Field(default=None, description="Compass point, e.g. 'SW'.")


class WeatherReport(Located):
    station_id: str
    station_name: str
    observation: WeatherObservation
    forecast: list[WeatherForecastPeriod] = Field(default_factory=list)
    alerts: list[WeatherAlert] = Field(default_factory=list)
    hourly: list[WeatherHourlyPeriod] = Field(default_factory=list)
    """0.2.0. The next hours from the NWS hourly forecast, soonest first. Empty when the
    hourly endpoint failed for this station -- the rest of the report is still real."""


class AirQualityReading(Located):
    """One hourly Open-Meteo air-quality sample for a point.

    Open-Meteo snaps a requested lat/lon to its own model grid, so `lat`/`lon` here
    are the grid point actually sampled, not the coordinates asked for -- they can be
    a kilometre or two off. Concentrations are ug/m3; `us_aqi` is the EPA index.
    """

    observed_at: AwareDatetime
    us_aqi: int | None = None
    pm2_5: float | None = None
    pm10: float | None = None
    ozone: float | None = None
    nitrogen_dioxide: float | None = None


class NY511Severity(StrEnum):
    UNKNOWN = "unknown"
    MINOR = "minor"
    MODERATE = "moderate"
    MAJOR = "major"


class NY511Event(Located):
    """A 511NY traffic incident, closure, roadwork item or special event.

    511NY's feed is statewide (~2,400 events); only those inside the NYC bbox are
    kept. `severity` is normalised to the enum above -- anything unrecognised maps to
    UNKNOWN rather than failing the whole feed, since one surprising string upstream
    should not take down a live incident layer. `event_type` / `event_subtype` stay
    free-form strings: 511NY documents four broad types but adds subtypes freely.
    """

    id: str
    event_type: str
    event_subtype: str | None = None
    severity: NY511Severity = NY511Severity.UNKNOWN
    description: str
    roadway: str | None = None
    direction: str | None = None
    county: str | None = None
    lanes_affected: str | None = None
    started_at: AwareDatetime | None = None
    planned_end: AwareDatetime | None = None
    last_updated: AwareDatetime | None = None
    points: list[tuple[float, float]] = Field(default_factory=list)
    """The affected stretch as ordered (lat, lon), decoded from 511NY's encoded polyline.

    Same shape as `SubwayRouteShape.points`. A closure or roadwork item covers a
    *segment*, not the single point `lat`/`lon` reduces it to, so drawing the segment is
    the honest rendering. Empty when upstream sends no polyline -- fall back to the point.
    """


class ElevatorEquipmentType(StrEnum):
    ELEVATOR = "elevator"
    ESCALATOR = "escalator"


class ElevatorOutage(MaybeLocated):
    """One MTA elevator/escalator currently out, or scheduled to go out.

    MaybeLocated on purpose: this feed carries a station *name* and no coordinates,
    so lat/lon are filled by joining to MTA_SUBWAY_STOPS where a confident match
    exists and left None otherwise. Never invent a coordinate to make a marker
    appear -- an unplaceable outage is still real and must survive in the list.

    `is_upcoming` distinguishes a scheduled future outage from one in effect now;
    both ship in the same upstream payload, and conflating them would tell a rider
    an elevator is broken when it is currently working.
    """

    equipment_id: str
    equipment_type: ElevatorEquipmentType
    station: str
    routes: list[str] = Field(default_factory=list)
    serving: str | None = None
    is_ada: bool = False
    reason: str | None = None
    outage_started: AwareDatetime | None = None
    estimated_return: AwareDatetime | None = None
    is_upcoming: bool = False
    is_maintenance: bool = False


# ---------------------------------------------------------------------------
# Record types: commuter rail and ferry (0.2.0)
# ---------------------------------------------------------------------------


class TransitAgency(StrEnum):
    LIRR = "lirr"
    METRO_NORTH = "metro_north"
    NYC_FERRY = "nyc_ferry"


class TransitStopTime(StrictModel):
    """One stop of a TransitTrip's GTFS-rt StopTimeUpdate, joined to static GTFS stops."""

    stop_id: str
    stop_name: str | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    arrival: AwareDatetime | None = None
    departure: AwareDatetime | None = None
    delay_s: int | None = Field(
        default=None,
        description=(
            "Upstream-published delay in seconds (positive = late) when the feed carries "
            "one. LIRR publishes it on most stops; Metro-North on few; NYC Ferry on none. "
            "None means 'not published', never 'on time'."
        ),
    )
    track: str | None = None


class TransitTrip(MaybeLocated):
    """One active LIRR, Metro-North or NYC Ferry trip.

    `lat`/`lon` are the vehicle's reported position when the upstream publishes one
    (LIRR and NYC Ferry do; Metro-North vehicle positions carry no coordinates), and
    None otherwise -- never interpolated from the schedule.
    """

    agency: TransitAgency
    trip_id: str
    route_id: str | None = None
    route_name: str | None = Field(default=None, description="Static GTFS route long/short name.")
    headsign: str | None = None
    direction_id: int | None = None
    start_date: str | None = None
    vehicle_id: str | None = None
    vehicle_status: VehicleStatus | None = None
    current_stop_id: str | None = None
    position_at: AwareDatetime | None = None
    stop_times: list[TransitStopTime] = Field(default_factory=list)


class TransitAlert(StrictModel):
    """A service alert for LIRR or Metro-North. Same fields as SubwayAlert plus `agency`."""

    agency: TransitAgency
    id: str
    header: str
    description: str | None = None
    active_from: AwareDatetime | None = None
    active_until: AwareDatetime | None = None
    routes: list[str] = Field(default_factory=list)
    stop_ids: list[str] = Field(default_factory=list)
    effect: str | None = None
    updated_at: AwareDatetime | None = None


# ---------------------------------------------------------------------------
# Record types: collisions, permitted events, street closures (0.2.0)
# ---------------------------------------------------------------------------


class Collision(MaybeLocated):
    """One NYPD-reported motor vehicle collision (Socrata h9gi-nx95).

    Historical, not live: the dataset publishes with a multi-day lag (newest crash
    2026-12-14 when fetched 2026-12-17). `crashed_at` combines `crash_date` and
    `crash_time`, which NYPD records in America/New_York.
    """

    collision_id: str
    crashed_at: AwareDatetime
    borough: str | None = None
    zip_code: str | None = None
    on_street: str | None = None
    cross_street: str | None = None
    off_street: str | None = None
    persons_injured: int = 0
    persons_killed: int = 0
    pedestrians_injured: int = 0
    pedestrians_killed: int = 0
    cyclists_injured: int = 0
    cyclists_killed: int = 0
    motorists_injured: int = 0
    motorists_killed: int = 0
    contributing_factors: list[str] = Field(default_factory=list)
    vehicle_types: list[str] = Field(default_factory=list)


class PermittedEvent(MaybeLocated):
    """One NYC permitted event (Socrata tvpp-9vvx): parades, street fairs, sports, filming.

    The dataset carries a borough and a free-text location but NO coordinates, so
    `lat`/`lon` stay None unless an adapter resolves them from a real geocoder and
    records that it did. Never place an event at a borough centroid to make it map.
    """

    event_id: str
    name: str
    event_type: str | None = None
    agency: str | None = None
    borough: str | None = None
    location: str | None = None
    starts_at: AwareDatetime
    ends_at: AwareDatetime | None = None
    street_closure_type: str | None = Field(
        default=None, description="Upstream's value; 'N/A' is normalised to None."
    )
    community_boards: list[str] = Field(default_factory=list)
    police_precincts: list[str] = Field(default_factory=list)


class StreetClosure(Located):
    """One block closed for construction (Socrata i6b5-j7bu).

    `lines` is the closed block's geometry as (lat, lon) polylines from the
    upstream MultiLineString; `lat`/`lon` is a representative point on it.
    """

    id: str
    segment_id: str | None = None
    on_street: str | None = None
    from_street: str | None = None
    to_street: str | None = None
    borough: str | None = None
    purpose: str | None = None
    work_starts: AwareDatetime | None = None
    work_ends: AwareDatetime | None = None
    lines: list[list[tuple[float, float]]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Record types: reference boundaries (0.2.0)
# ---------------------------------------------------------------------------


class BoundaryKind(StrEnum):
    BOROUGH = "borough"
    NTA = "nta"  # Neighborhood Tabulation Area (2020), the city's neighborhood unit


class Boundary(Located):
    """A borough or NTA polygon, from the city's published boundary datasets.

    `lat`/`lon` is a representative interior point. `polygons` is a list of
    polygons, each a list of rings, each ring a list of (lat, lon); the first ring
    of each polygon is the exterior. Fetched live and cached; never bundled.
    """

    kind: BoundaryKind
    id: str = Field(description="Borough code (e.g. '3') or NTA 2020 code (e.g. 'BK0101').")
    name: str
    borough: str | None = None
    polygons: list[list[list[tuple[float, float]]]] = Field(min_length=1)


# ---------------------------------------------------------------------------
# Record types: vision / density
# ---------------------------------------------------------------------------


class DetectionClass(StrEnum):
    PERSON = "person"
    BICYCLE = "bicycle"
    CAR = "car"
    MOTORCYCLE = "motorcycle"
    BUS = "bus"
    TRUCK = "truck"


VEHICLE_CLASSES: frozenset[DetectionClass] = frozenset(
    {DetectionClass.CAR, DetectionClass.MOTORCYCLE, DetectionClass.BUS, DetectionClass.TRUCK}
)


class DensitySample(StrictModel):
    """One row of `density_samples`. Counts and box statistics only, never pixels."""

    camera_id: str
    ts: AwareDatetime
    cls: DetectionClass
    count: int = Field(ge=0)
    confidence_mean: float | None = Field(default=None, ge=0, le=1)
    bbox_area_frac_mean: float | None = Field(
        default=None, ge=0, le=1, description="Mean box area as a fraction of frame area."
    )
    model: str
    inference_ms: float | None = None
    frame_w: int | None = None
    frame_h: int | None = None


class CameraDensity(Located):
    """Aggregate served by `density_now` / `density_history`."""

    camera_id: str
    name: str | None
    window_start: AwareDatetime
    window_end: AwareDatetime
    sample_count: int
    person_mean: float
    vehicle_mean: float
    person_max: int
    vehicle_max: int
    latest_ts: AwareDatetime | None = None


# ---------------------------------------------------------------------------
# Warehouse
# ---------------------------------------------------------------------------


class WarehouseResult(StrictModel):
    sql: str
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: float


# ---------------------------------------------------------------------------
# DuckDB schema (applied by nyc_live.store; frozen with this file)
# ---------------------------------------------------------------------------

DUCKDB_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key   VARCHAR PRIMARY KEY,
        value VARCHAR NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cameras (
        camera_id  VARCHAR PRIMARY KEY,
        source     VARCHAR NOT NULL,
        name       VARCHAR,
        lat        DOUBLE,
        lon        DOUBLE,
        is_online  BOOLEAN,
        first_seen TIMESTAMPTZ NOT NULL,
        last_seen  TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS camera_frame_fetches (
        camera_id   VARCHAR NOT NULL,
        ts          TIMESTAMPTZ NOT NULL,
        ok          BOOLEAN NOT NULL,
        status_code INTEGER,
        latency_ms  DOUBLE,
        byte_size   INTEGER,
        error       VARCHAR
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS density_samples (
        camera_id           VARCHAR NOT NULL,
        ts                  TIMESTAMPTZ NOT NULL,
        class               VARCHAR NOT NULL,
        count               INTEGER NOT NULL,
        confidence_mean     DOUBLE,
        bbox_area_frac_mean DOUBLE,
        model               VARCHAR NOT NULL,
        inference_ms        DOUBLE,
        frame_w             INTEGER,
        frame_h             INTEGER,
        PRIMARY KEY (camera_id, ts, class)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS feed_fetches (
        feed         VARCHAR NOT NULL,
        ts           TIMESTAMPTZ NOT NULL,
        ok           BOOLEAN NOT NULL,
        status_code  INTEGER,
        latency_ms   DOUBLE,
        record_count INTEGER,
        error_kind   VARCHAR,
        error        VARCHAR
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bike_station_status (
        station_id       VARCHAR NOT NULL,
        ts               TIMESTAMPTZ NOT NULL,
        bikes_available  INTEGER,
        ebikes_available INTEGER,
        docks_available  INTEGER,
        is_renting       BOOLEAN,
        is_returning     BOOLEAN,
        PRIMARY KEY (station_id, ts)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS weather_observations (
        station_id          VARCHAR NOT NULL,
        observed_at         TIMESTAMPTZ NOT NULL,
        text                VARCHAR,
        temperature_c       DOUBLE,
        dewpoint_c          DOUBLE,
        humidity_pct        DOUBLE,
        wind_speed_kmh      DOUBLE,
        wind_gust_kmh       DOUBLE,
        wind_direction_deg  DOUBLE,
        pressure_pa         DOUBLE,
        visibility_m        DOUBLE,
        precip_last_hour_mm DOUBLE,
        PRIMARY KEY (station_id, observed_at)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS service_requests_311 (
        unique_key     VARCHAR PRIMARY KEY,
        created_at     TIMESTAMPTZ NOT NULL,
        closed_at      TIMESTAMPTZ,
        agency         VARCHAR,
        complaint_type VARCHAR,
        descriptor     VARCHAR,
        status         VARCHAR,
        borough        VARCHAR,
        lat            DOUBLE,
        lon            DOUBLE,
        last_seen_at   TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS subway_positions (
        trip_id         VARCHAR NOT NULL,
        ts              TIMESTAMPTZ NOT NULL,
        route_id        VARCHAR NOT NULL,
        direction       VARCHAR,
        current_stop_id VARCHAR,
        status          VARCHAR,
        PRIMARY KEY (trip_id, ts)
    )
    """,
    # --- SCHEMA_VERSION 2 (contracts 0.2.0) -----------------------------------
    # Generic time series for time-travel questions ("normal for this hour",
    # "worse than yesterday"). One row per metric, scope and timestamp. `n` is the
    # number of underlying observations aggregated into `value`, so every
    # baseline can report its sample count. Writers live in packages/nyc-collect.
    """
    CREATE TABLE IF NOT EXISTS metric_samples (
        metric      VARCHAR NOT NULL,
        scope_type  VARCHAR NOT NULL,
        scope_id    VARCHAR NOT NULL,
        ts          TIMESTAMPTZ NOT NULL,
        value       DOUBLE NOT NULL,
        n           INTEGER NOT NULL,
        borough     VARCHAR,
        nta         VARCHAR,
        source_feed VARCHAR NOT NULL,
        collector   VARCHAR NOT NULL,
        PRIMARY KEY (metric, scope_type, scope_id, ts)
    )
    """,
    # Appearance and clearance of discrete things (alerts, disruptions, closures,
    # outages), which `what_changed` diffs. A row is opened on first sight and
    # closed (cleared_at set) when a later complete snapshot no longer has it.
    """
    CREATE TABLE IF NOT EXISTS city_events_log (
        source_feed VARCHAR NOT NULL,
        item_id     VARCHAR NOT NULL,
        first_seen  TIMESTAMPTZ NOT NULL,
        last_seen   TIMESTAMPTZ NOT NULL,
        cleared_at  TIMESTAMPTZ,
        category    VARCHAR,
        severity    VARCHAR,
        title       VARCHAR,
        borough     VARCHAR,
        lat         DOUBLE,
        lon         DOUBLE,
        PRIMARY KEY (source_feed, item_id, first_seen)
    )
    """,
)

PARQUET_ARCHIVE_TABLES: tuple[str, ...] = (
    "density_samples",
    "camera_frame_fetches",
    "feed_fetches",
    "bike_station_status",
    "weather_observations",
    "subway_positions",
    "metric_samples",
)
"""Append-only tables archived to Parquet by day under $NYC_LIVE_DATA_DIR/archive/<table>/."""

WAREHOUSE_READ_ONLY_TABLES: tuple[str, ...] = tuple(
    t
    for t in (
        "cameras",
        "camera_frame_fetches",
        "density_samples",
        "feed_fetches",
        "bike_station_status",
        "weather_observations",
        "service_requests_311",
        "subway_positions",
        "metric_samples",
        "city_events_log",
    )
)
"""The only tables `query_warehouse` may reference. Queries are SELECT-only."""
