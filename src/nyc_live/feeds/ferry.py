"""NYC Ferry adapter: GTFS-realtime trip updates + vehicle positions, joined to static GTFS.

Upstreams (keyless; probed 2026-12-17, HTTP 200)
-------------------------------------------------
* ``{settings.nyc_ferry_gtfs_rt_base}/tripupdate``: 24 trip updates when recorded. Every
  ``route_id`` is empty, so the route comes from static ``trips.txt`` (24 of 24 joined).
  No per-stop ``delay`` is published, so ``delay_s`` is None throughout.
* ``{settings.nyc_ferry_gtfs_rt_base}/vehicleposition``: 18 vehicles with positions; 5 had
  an empty ``trip.trip_id`` (boats between trips) and are dropped and counted, because a
  TransitTrip needs a trip_id and guessing one from the vehicle would be invention.
* Both are fetched concurrently and merged on trip_id. Either feed failing fails the whole
  fetch: a snapshot of trip updates without positions (or the reverse) would look complete.
* Static GTFS ``settings.nyc_ferry_static_gtfs_url`` (24 h cache via ``transit.py``'s shared
  ``RawBytesCache``, parsed in a worker thread) for stop names/coords, route names,
  headsigns, and the schedule used by the empty-feed rule below.

Empty feeds
-----------
Unlike the railroads, NYC Ferry legitimately has no boats out overnight: the 2026-12-17
static bundle schedules nothing for 274 min after midnight on a Thursday, 435 min on a
Saturday and 533 min on a Sunday. So zero decoded trips is checked against the schedule:
if static GTFS has trips in progress now (America/New_York service day, with a
``SCHEDULE_SLACK`` margin either side), an empty feed is an upstream fault and raises;
if it schedules none, the empty snapshot is genuine and is returned with an info log.

Geo rule: the normal bbox rule. A trip whose reported vehicle position is outside
``geo.in_nyc_bbox`` is dropped and counted. A position of (0, 0) counts as absent.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from nyc_live.config import Settings
from nyc_live.contracts import (
    DEFAULT_TTL,
    ErrorKind,
    FeedName,
    FeedUnavailable,
    Snapshot,
    TransitAgency,
    TransitTrip,
    now_utc,
)
from nyc_live.feeds.rail import (
    StaticGtfs,
    build_trip,
    header_time,
    load_static,
    pair_entities,
)
from nyc_live.feeds.transit import RawFetch, parse_feed_message, raw_cache
from nyc_live.geo import in_nyc_bbox

log = logging.getLogger(__name__)

FERRY_TZ = ZoneInfo("America/New_York")
SCHEDULE_SLACK = timedelta(minutes=15)
TRIP_UPDATE_PATH = "tripupdate"
VEHICLE_POSITION_PATH = "vehicleposition"


def ferry_url(base: str, path: str) -> str:
    return f"{base.rstrip('/')}/{path}"


def scheduled_in_progress(static: StaticGtfs, at: datetime, slack: timedelta) -> int:
    """How many static trips are scheduled to be under way at `at` (+/- slack).

    Considers today's and yesterday's service days, since GTFS times past 24:00 belong to
    the previous service day. Service day start is taken as local midnight (GTFS defines it
    as noon minus 12 h, which differs only on DST-change days).
    """
    local = at.astimezone(FERRY_TZ)
    slack_s = int(slack.total_seconds())
    count = 0
    for days_back in (0, 1):
        service_day = local.date() - timedelta(days=days_back)
        service_ids = static.active_service_ids(service_day)
        if not service_ids:
            continue
        start = datetime(service_day.year, service_day.month, service_day.day, tzinfo=FERRY_TZ)
        now_s = int((local - start).total_seconds())
        for tid, (first, last) in static.trip_spans.items():
            trip = static.trips.get(tid)
            if trip is None or trip.service_id not in service_ids:
                continue
            if first - slack_s <= now_s <= last + slack_s:
                count += 1
    return count


class NycFerryAdapter:
    """NYC Ferry trips: trip updates and vehicle positions merged on trip_id."""

    name = FeedName.NYC_FERRY
    ttl = DEFAULT_TTL[FeedName.NYC_FERRY]
    agency = TransitAgency.NYC_FERRY

    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        self.client = client
        self.settings = settings

    def is_configured(self) -> bool:
        return True

    def url_for(self, path: str) -> str:
        return ferry_url(self.settings.nyc_ferry_gtfs_rt_base, path)

    @property
    def source_url(self) -> str:
        return self.url_for("{" + f"{TRIP_UPDATE_PATH},{VEHICLE_POSITION_PATH}" + "}")

    async def _raw(self, path: str) -> RawFetch:
        url = self.url_for(path)
        try:
            return await raw_cache().get(
                self.client, url, feed=self.name, ttl=self.ttl, retries=self.settings.http_retries
            )
        except FeedUnavailable as exc:
            if exc.kind is ErrorKind.NOT_FOUND:
                raise FeedUnavailable(
                    self.name,
                    f"NYC Ferry {path!r} returned 404 at {url}; the GTFS-rt path is wrong",
                    kind=ErrorKind.NOT_FOUND,
                    url=url,
                    upstream_status=404,
                ) from exc
            raise FeedUnavailable(
                self.name,
                f"NYC Ferry {path!r}: {exc.message}",
                kind=exc.kind,
                url=url,
                upstream_status=exc.upstream_status,
                retry_after_s=exc.retry_after_s,
            ) from exc

    async def fetch(self) -> Snapshot[TransitTrip]:
        started = time.perf_counter()
        tu_raw, vp_raw, static = await asyncio.gather(
            self._raw(TRIP_UPDATE_PATH),
            self._raw(VEHICLE_POSITION_PATH),
            load_static(
                self.client,
                self.settings,
                self.settings.nyc_ferry_static_gtfs_url,
                feed=self.name,
                with_schedule=True,
            ),
        )
        tu_msg = parse_feed_message(
            tu_raw.body, feed=self.name, url=tu_raw.url, slug=TRIP_UPDATE_PATH
        )
        vp_msg = parse_feed_message(
            vp_raw.body, feed=self.name, url=vp_raw.url, slug=VEHICLE_POSITION_PATH
        )
        pairs, no_tid, entities = pair_entities([tu_msg, vp_msg])
        if no_tid:
            log.info(
                "nyc_ferry: dropped %d vehicle/trip entities with no trip_id (boats not on a trip)",
                no_tid,
            )
        built = [build_trip(p, agency=self.agency, static=static) for p in pairs]
        records: list[TransitTrip] = []
        out_of_bbox = 0
        for trip in built:
            if (
                trip.lat is not None
                and trip.lon is not None
                and not in_nyc_bbox(trip.lat, trip.lon)
            ):
                out_of_bbox += 1
                continue
            records.append(trip)
        if out_of_bbox:
            log.warning(
                "nyc_ferry: dropped %d trips with a vehicle outside the NYC bbox", out_of_bbox
            )
        unrouted = sum(1 for t in records if t.route_id is None)
        if unrouted:
            log.warning("nyc_ferry: %d trips not found in static trips.txt (no route)", unrouted)

        if not built:
            now = now_utc()
            scheduled = scheduled_in_progress(static, now, SCHEDULE_SLACK)
            if scheduled:
                raise FeedUnavailable(
                    self.name,
                    f"realtime decoded with zero trips ({entities} entities) while static GTFS "
                    f"schedules {scheduled} trips in progress at {now.isoformat()}; treating it "
                    "as an upstream fault",
                    kind=ErrorKind.UPSTREAM_PARSE,
                    url=self.source_url,
                )
            log.info("nyc_ferry: zero trips, and static GTFS schedules none now; no service")
        elif not records:
            raise FeedUnavailable(
                self.name,
                f"all {len(built)} decoded trips had vehicle positions outside the NYC bbox",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=self.source_url,
            )

        generated = [g for g in (header_time(tu_msg), header_time(vp_msg)) if g is not None]
        fetched_at = min(tu_raw.fetched_at, vp_raw.fetched_at)
        return Snapshot[TransitTrip](
            feed=self.name,
            fetched_at=fetched_at,
            stale_after=fetched_at + self.ttl,
            source_url=self.source_url,
            records=records,
            upstream_generated_at=min(generated) if generated else None,
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
        )


__all__ = ["SCHEDULE_SLACK", "NycFerryAdapter", "ferry_url", "scheduled_in_progress"]
