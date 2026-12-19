"""Rows for the four raw history tables.

Column mappings (all names are the exact DDL columns in contracts.DUCKDB_SCHEMA):

* bike_station_status: one row per BikeStation; ts = snapshot upstream_generated_at,
  else fetched_at (every station in one poll shares a ts, so PK (station_id, ts) is
  unique per poll and a re-insert of the same poll is ignored).
* weather_observations: one row per WeatherReport; PK (station_id, observed_at) so a
  re-poll of an unchanged observation is ignored.
* service_requests_311: one row per ServiceRequest, last_seen_at = fetched_at; the
  writer upserts so status / closed_at refresh.
* subway_positions: one row per SubwayTrip that has a `vehicle`; ts = vehicle.timestamp,
  else fetched_at; direction/current_stop_id/status from the trip and vehicle. Vehicles
  stamped more than a minute after the fetch (trips not started yet) are skipped.
Nothing in these four tables is unmappable from the record models.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from nyc_collect.events import failure_reason, fetch_envelopes
from nyc_live.contracts import Envelope, FeedName
from nyc_live.services.registry import Services

log = logging.getLogger(__name__)

# The MTA feed lists trips assigned for later in the day with a vehicle whose timestamp is
# the scheduled start (observed 2026-12-17: trip 109800_* = 18:18 local, stamped an hour
# ahead, no status). Those are not observed positions, so they are not stored.
FUTURE_VEHICLE_TOLERANCE = timedelta(minutes=1)

TableRows = dict[str, tuple[tuple[str, ...], list[Sequence[Any]]]]
"""table -> (columns, rows) ready for Store.insert_rows."""

BIKE_COLUMNS = (
    "station_id",
    "ts",
    "bikes_available",
    "ebikes_available",
    "docks_available",
    "is_renting",
    "is_returning",
)
WEATHER_COLUMNS = (
    "station_id",
    "observed_at",
    "text",
    "temperature_c",
    "dewpoint_c",
    "humidity_pct",
    "wind_speed_kmh",
    "wind_gust_kmh",
    "wind_direction_deg",
    "pressure_pa",
    "visibility_m",
    "precip_last_hour_mm",
)
R311_COLUMNS = (
    "unique_key",
    "created_at",
    "closed_at",
    "agency",
    "complaint_type",
    "descriptor",
    "status",
    "borough",
    "lat",
    "lon",
    "last_seen_at",
)
SUBWAY_COLUMNS = ("trip_id", "ts", "route_id", "direction", "current_stop_id", "status")

_TABLE_FEEDS: dict[str, FeedName] = {
    "bike_station_status": FeedName.CITIBIKE,
    "weather_observations": FeedName.WEATHER,
    "service_requests_311": FeedName.NYC_311,
    "subway_positions": FeedName.MTA_SUBWAY,
}


def _bike_rows(env: Envelope[Any]) -> list[Sequence[Any]]:
    ts = env.upstream_generated_at or env.fetched_at
    return [
        (
            s.station_id,
            ts,
            s.bikes_available,
            s.ebikes_available,
            s.docks_available,
            s.is_renting,
            s.is_returning,
        )
        for s in env.records
    ]


def _weather_rows(env: Envelope[Any]) -> list[Sequence[Any]]:
    rows: list[Sequence[Any]] = []
    for r in env.records:
        o = r.observation
        rows.append(
            (
                r.station_id,
                o.observed_at,
                o.text,
                o.temperature_c,
                o.dewpoint_c,
                o.humidity_pct,
                o.wind_speed_kmh,
                o.wind_gust_kmh,
                o.wind_direction_deg,
                o.pressure_pa,
                o.visibility_m,
                o.precip_last_hour_mm,
            )
        )
    return rows


def _311_rows(env: Envelope[Any]) -> list[Sequence[Any]]:
    return [
        (
            r.unique_key,
            r.created_at,
            r.closed_at,
            r.agency,
            r.complaint_type,
            r.descriptor,
            r.status,
            r.borough,
            r.lat,
            r.lon,
            env.fetched_at,
        )
        for r in env.records
    ]


def _subway_rows(env: Envelope[Any]) -> list[Sequence[Any]]:
    rows: list[Sequence[Any]] = []
    future = 0
    for t in env.records:
        v = t.vehicle
        if v is None:
            continue
        fetched = env.fetched_at
        if (
            v.timestamp is not None
            and fetched is not None
            and v.timestamp > fetched + FUTURE_VEHICLE_TOLERANCE
        ):
            future += 1
            continue
        rows.append(
            (
                t.trip_id,
                v.timestamp or env.fetched_at,
                t.route_id,
                t.direction,
                v.current_stop_id,
                v.status.value if v.status is not None else None,
            )
        )
    if future:
        log.info("subway_positions: skipped %d vehicles stamped in the future", future)
    return rows


async def snapshot_tables(services: Services) -> tuple[TableRows, dict[str, str]]:
    """bike_station_status, weather_observations, service_requests_311, subway_positions.

    A table whose feed is in error, absent or stale is omitted from the rows and named
    in the failures dict ({table: reason}).
    """
    feeds = tuple(_TABLE_FEEDS.values())
    envs = await fetch_envelopes(services, feeds)
    builders = {
        "bike_station_status": (BIKE_COLUMNS, _bike_rows),
        "weather_observations": (WEATHER_COLUMNS, _weather_rows),
        "service_requests_311": (R311_COLUMNS, _311_rows),
        "subway_positions": (SUBWAY_COLUMNS, _subway_rows),
    }
    out: TableRows = {}
    failures: dict[str, str] = {}
    for table, feed in _TABLE_FEEDS.items():
        env = envs[feed]
        reason = failure_reason(feed, env)
        if reason is not None or env is None:
            failures[table] = reason or "unavailable"
            continue
        columns, build = builders[table]
        out[table] = (columns, build(env))
    return out, failures
