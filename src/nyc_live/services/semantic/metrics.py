"""Frozen metric catalog for `metric_samples` (contracts 0.2.0 DDL), version 1.

One name per measurable thing. Phase 3 reads these (`history_query`, `is_it_unusual`);
Phase 4 collectors write them. A metric's samples are stored at `ts` = the start of its
bucket (UTC, floored to the metric's cadence), `value` in `unit`, and `n` = how many
raw observations were aggregated into that value.

Scope types:
* ``city`` -- scope_id ``"nyc"``
* ``borough`` -- scope_id is the upper-case borough name (``"BROOKLYN"``; Staten Island
  is ``"STATEN ISLAND"``), matching 311/collisions spelling
* ``nta`` -- scope_id is the 2020 NTA code (``"MN0502"``)
* ``route`` -- scope_id is the GTFS route_id (``"A"``, ``"6"``)
* ``agency`` -- scope_id is a `TransitAgency` value (``"lirr"``, ``"metro_north"``)
* ``borough_category`` -- scope_id is ``"<BOROUGH>|<category>"`` (311 complaint type)
* ``camera`` -- scope_id is the DOT camera id

Adding a metric is additive (bump `METRICS_VERSION` minor). Renaming one is breaking.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from nyc_live.contracts import FeedName

METRICS_VERSION = "1.0"

ScopeType = Literal["city", "borough", "nta", "route", "agency", "borough_category", "camera"]
Cadence = Literal["hour", "day"]

BOROUGHS: tuple[str, ...] = ("MANHATTAN", "BROOKLYN", "QUEENS", "BRONX", "STATEN ISLAND")

MIN_BASELINE_SAMPLES = 6
"""A baseline with fewer matching samples than this is `insufficient_history`."""

BASELINE_WEEKS = 8


@dataclass(frozen=True, slots=True)
class MetricDef:
    name: str
    unit: str
    cadence: Cadence
    scopes: tuple[ScopeType, ...]
    source_feed: FeedName
    description: str
    proxy_note: str | None = None
    lag_note: str | None = None


METRICS: tuple[MetricDef, ...] = (
    MetricDef(
        "subway.trains_active",
        "trains",
        "hour",
        ("city", "route"),
        FeedName.MTA_SUBWAY,
        "Distinct trips with realtime predictions at sample time (mean over the hour).",
    ),
    MetricDef(
        "subway.alerts_active",
        "alerts",
        "hour",
        ("city", "route"),
        FeedName.MTA_SUBWAY_ALERTS,
        "Active MTA subway alerts affecting the route (mean over the hour).",
    ),
    MetricDef(
        "subway.headway_s_median",
        "seconds",
        "hour",
        ("route",),
        FeedName.MTA_SUBWAY,
        "Median gap between consecutive predicted arrivals at the route's stops.",
        proxy_note=(
            "Observed headway from predictions, a service-gap proxy. NYCT publishes no "
            "delay figure; this is not 'minutes late'."
        ),
    ),
    MetricDef(
        "subway.headway_s_max",
        "seconds",
        "hour",
        ("route",),
        FeedName.MTA_SUBWAY,
        "Largest gap between consecutive predicted arrivals at any of the route's stops.",
        proxy_note="Service-gap proxy; see subway.headway_s_median.",
    ),
    MetricDef(
        "rail.trips_active",
        "trips",
        "hour",
        ("agency",),
        FeedName.LIRR,
        "LIRR / Metro-North trips with realtime data serving NYC (source_feed per agency).",
    ),
    MetricDef(
        "rail.delay_s_median",
        "seconds",
        "hour",
        ("agency",),
        FeedName.LIRR,
        "Median published per-stop delay over trips with a published delay.",
    ),
    MetricDef(
        "rail.alerts_active",
        "alerts",
        "hour",
        ("agency",),
        FeedName.COMMUTER_RAIL_ALERTS,
        "Active LIRR / Metro-North alerts.",
    ),
    MetricDef(
        "ferry.trips_active",
        "trips",
        "hour",
        ("city",),
        FeedName.NYC_FERRY,
        "NYC Ferry trips with realtime trip updates.",
    ),
    MetricDef(
        "nyc311.requests",
        "requests",
        "day",
        ("city", "borough", "borough_category"),
        FeedName.NYC_311,
        "311 service requests created in the day (America/New_York calendar day).",
        lag_note="NYC Open Data publishes 311 roughly a day or more behind.",
    ),
    MetricDef(
        "collisions.crashes",
        "crashes",
        "day",
        ("city", "borough"),
        FeedName.COLLISIONS,
        "NYPD-reported motor vehicle crashes in the day.",
        lag_note="Published a few days behind.",
    ),
    MetricDef(
        "collisions.injured",
        "persons",
        "day",
        ("city", "borough"),
        FeedName.COLLISIONS,
        "Persons injured in NYPD-reported crashes in the day.",
        lag_note="Published a few days behind.",
    ),
    MetricDef(
        "citibike.bikes_available",
        "bikes",
        "hour",
        ("city", "borough"),
        FeedName.CITIBIKE,
        "Bikes available across reporting stations (mean over the hour).",
    ),
    MetricDef(
        "citibike.docks_available",
        "docks",
        "hour",
        ("city", "borough"),
        FeedName.CITIBIKE,
        "Empty docks across reporting stations (mean over the hour).",
    ),
    MetricDef(
        "weather.temperature_c",
        "degC",
        "hour",
        ("city",),
        FeedName.WEATHER,
        "Observed air temperature at the selected NWS station.",
    ),
    MetricDef(
        "air.us_aqi",
        "aqi",
        "hour",
        ("city", "borough"),
        FeedName.AIR_QUALITY,
        "US AQI from Open-Meteo (model output, not a regulatory monitor).",
        proxy_note="Modelled air quality, not an EPA monitor reading.",
    ),
    MetricDef(
        "elevator.outages_active",
        "outages",
        "hour",
        ("city",),
        FeedName.MTA_ELEVATOR_OUTAGES,
        "Subway elevators and escalators reported out of service.",
    ),
    MetricDef(
        "events.permitted_active",
        "events",
        "hour",
        ("city", "borough"),
        FeedName.PERMITTED_EVENTS,
        "Permitted events in progress (occurrences keyed on event_id + starts_at).",
    ),
    MetricDef(
        "closures.active",
        "closures",
        "day",
        ("city", "borough"),
        FeedName.STREET_CLOSURES,
        "Street closure segments in effect for construction.",
    ),
    MetricDef(
        "density.persons",
        "persons",
        "hour",
        ("camera", "nta"),
        FeedName.DENSITY,
        "Mean persons detected per sampled frame (YOLO; counts only, no identity).",
        proxy_note="Detections in a camera's view, not a headcount of the area.",
    ),
    MetricDef(
        "density.vehicles",
        "vehicles",
        "hour",
        ("camera", "nta"),
        FeedName.DENSITY,
        "Mean vehicles detected per sampled frame.",
        proxy_note="Detections in a camera's view, not a traffic count.",
    ),
)

METRICS_BY_NAME: dict[str, MetricDef] = {m.name: m for m in METRICS}


def get_metric(name: str) -> MetricDef:
    """Look up a metric; raises KeyError listing valid names."""
    try:
        return METRICS_BY_NAME[name]
    except KeyError:
        raise KeyError(f"unknown metric {name!r}; valid: {sorted(METRICS_BY_NAME)}") from None


@dataclass(frozen=True, slots=True)
class MetricSample:
    """One `metric_samples` row (column order matches the contracts 0.2.0 DDL)."""

    metric: str
    scope_type: ScopeType
    scope_id: str
    ts: datetime  # aware UTC, floored to the metric's cadence bucket start
    value: float
    n: int
    borough: str | None
    nta: str | None
    source_feed: str
    collector: str  # who wrote it, e.g. "semantic.compute" or "nyc-collect/transit"


@dataclass(frozen=True, slots=True)
class Baseline:
    """Same-slot history for a metric: hour-of-week for hourly, day-of-week for daily."""

    metric: str
    scope_type: ScopeType
    scope_id: str
    slot: str  # e.g. "Thu 08:00 America/New_York" or "Thu America/New_York"
    median: float
    p10: float
    p90: float
    n_samples: int
    window_start: datetime
    window_end: datetime
