"""MTA commuter rail adapters: LIRR and Metro-North trips, plus their merged service alerts.

Upstreams (keyless; probed 2026-12-17, all HTTP 200)
-----------------------------------------------------
* Realtime, under ``settings.mta_gtfs_base`` with ``%2F`` sent verbatim (one path segment,
  exactly like the NYCT slugs in ``transit.py``):

  - ``lirr%2Fgtfs-lirr``: separate trip_update (``<trip>_T``) and vehicle (``<trip>_V``)
    entities, joined on trip_id. Per-stop ``delay`` on most StopTimeUpdates (1541 of 1597
    on 2026-12-17); the rest are ``NO_DATA`` stops with no times at all.
  - ``mnr%2Fgtfs-mnr``: ONE entity per train carrying BOTH a trip_update and a vehicle.
    The vehicle's ``trip.trip_id`` is the public train number (== entity id == vehicle id),
    NOT the trip_update's trip_id, so a trip_id join matches 0 of 304. Trip update and
    vehicle are therefore paired per entity first. Delay is published on few stops (298 of
    3605). Vehicle positions are mostly absent (36 of 304 had ``position`` on 2026-12-17):
    absent means ``lat``/``lon`` None, never 0.0.
  - ``camsys%2Flirr-alerts`` and ``camsys%2Fmnr-alerts``: headers are routinely hours old
    (4.6 h and 2.1 h when recorded); that is normal for alerts, not staleness of the feed.

* Static GTFS (``settings.lirr_static_gtfs_url`` / ``settings.mnr_static_gtfs_url``) gives
  stop names and coordinates, route names, headsigns and direction_id. Fetched through
  ``transit.py``'s shared ``RawBytesCache`` with a 24 h TTL, parsed once per download in a
  worker thread. A realtime fetch fails loudly if its static bundle cannot be had, because
  the NYC bbox rule below cannot be applied without stop coordinates.

  Metro-North realtime trip_ids are not in static ``trips.txt`` (0 of 304). Its train
  number (the vehicle id) matches static ``trip_short_name`` within the same route (302 of
  304, each with a single headsign/direction), so that is the fallback join. Ambiguous
  train numbers get no headsign rather than a guessed one.

Mapping rules
-------------
* ``delay_s`` is the upstream value only: ``arrival.delay``, else ``departure.delay``, else
  None ("not published"). Never computed from the schedule here.
* ``track`` is None. Every LIRR/MNR StopTimeUpdate carries an MTA protobuf extension (field
  1005, apparently track and an "On-Time" status string), but it is not in the compiled
  ``gtfs-realtime-bindings`` and is deliberately not hand-decoded.
* NYC bbox rule for commuter rail: a trip is kept if at least one of its stops is inside
  ``geo.in_nyc_bbox``; trips serving no NYC stop are dropped and counted. A trip with no
  stop updates at all is kept only if its vehicle is inside the NYC bbox. A vehicle position
  outside the NYC bbox is kept only within ``METRO_SANITY_BOX``; otherwise lat/lon become
  None (the trip stays) and it is counted.
* Zero trips decoded is an upstream fault at any hour: static GTFS (2026-12-17 bundles)
  schedules at least 6 LIRR trips in progress at every minute of every day checked, and
  Metro-North has at least one except a 3-minute weekend gap at 04:11, while its realtime
  feed lists trains up to ~2 h before departure.

Alerts merge (``CommuterRailAlertsAdapter``)
--------------------------------------------
Both alert feeds are fetched concurrently. If one agency fails transiently (timeout, 5xx,
429, unparseable body) its alerts are omitted, a warning is logged, ``source_url`` names
only the feed actually served, and the other agency's alerts are returned: each record
carries ``agency``. If both fail, it raises. A 404 on either is fatal regardless, because
a wrong slug is a permanent misconfiguration that a partial result would hide forever.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import time
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import ClassVar

import httpx
from google.transit import gtfs_realtime_pb2

from nyc_live.config import Settings
from nyc_live.contracts import (
    DEFAULT_TTL,
    ErrorKind,
    FeedName,
    FeedUnavailable,
    Snapshot,
    TransitAgency,
    TransitAlert,
    TransitStopTime,
    TransitTrip,
    VehicleStatus,
)
from nyc_live.feeds.transit import RawFetch, parse_feed_message, raw_cache
from nyc_live.geo import in_nyc_bbox

log = logging.getLogger(__name__)

LIRR_RT_SLUG = "lirr%2Fgtfs-lirr"
MNR_RT_SLUG = "mnr%2Fgtfs-mnr"
LIRR_ALERTS_SLUG = "camsys%2Flirr-alerts"
MNR_ALERTS_SLUG = "camsys%2Fmnr-alerts"

STATIC_GTFS_TTL = timedelta(hours=24)

METRO_SANITY_BOX = (40.0, -75.5, 42.5, -71.5)
"""(min_lat, min_lon, max_lat, max_lon): the NY metro region commuter rail actually serves
(Montauk ~-71.9, Port Jervis ~-74.7, Poughkeepsie/Wassaic ~41.7-41.8). A reported position
outside it is not plausible for these railroads and is discarded (set to None)."""


def mta_feed_url(base: str, slug: str) -> str:
    return f"{base.rstrip('/')}/{slug}"


def in_metro_sanity_box(lat: float, lon: float) -> bool:
    min_lat, min_lon, max_lat, max_lon = METRO_SANITY_BOX
    return min_lat <= lat <= max_lat and min_lon <= lon <= max_lon


# ---------------------------------------------------------------------------
# Static GTFS (stops, routes, trips; optionally calendar + stop_times spans)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StaticStop:
    name: str | None
    lat: float | None
    lon: float | None


@dataclass(frozen=True)
class StaticTrip:
    route_id: str | None
    headsign: str | None
    direction_id: int | None
    short_name: str | None
    service_id: str | None


@dataclass(frozen=True)
class StaticGtfs:
    stops: dict[str, StaticStop]
    routes: dict[str, str | None]
    trips: dict[str, StaticTrip]
    by_short_name: dict[tuple[str, str], StaticTrip | None]
    """(route_id, trip_short_name) -> the trip when its headsign/direction is unambiguous,
    None when several static trips share the key with different headsigns/directions."""
    # Schedule, parsed only when requested (NYC Ferry's empty-feed check).
    calendar: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    calendar_dates: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    trip_spans: dict[str, tuple[int, int]] = field(default_factory=dict[str, tuple[int, int]])
    """trip_id -> (first, last) scheduled stop time, in seconds from the start of the
    service day (GTFS times, so values past 24:00 mean after midnight)."""

    def stop(self, stop_id: str) -> StaticStop | None:
        return self.stops.get(stop_id)

    def active_service_ids(self, day: date) -> set[str]:
        ds = day.strftime("%Y%m%d")
        weekday = day.strftime("%A").lower()
        active = {
            r["service_id"]
            for r in self.calendar
            if r.get("start_date", "") <= ds <= r.get("end_date", "") and r.get(weekday) == "1"
        }
        for r in self.calendar_dates:
            if r.get("date") == ds:
                if r.get("exception_type") == "1":
                    active.add(r["service_id"])
                elif r.get("exception_type") == "2":
                    active.discard(r["service_id"])
        return active


def _read_csv(zf: zipfile.ZipFile, name: str) -> list[dict[str, str]]:
    with zf.open(name) as f:
        return list(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline="")))


def _float(raw: str | None) -> float | None:
    try:
        return float(raw) if raw not in (None, "") else None
    except ValueError:
        return None


def _int(raw: str | None) -> int | None:
    try:
        return int(raw) if raw not in (None, "") else None
    except ValueError:
        return None


def _gtfs_time_s(raw: str) -> int | None:
    """'25:10:00' -> 90600. GTFS times may exceed 24:00 for after-midnight service."""
    parts = raw.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        h, m, s = (int(p) for p in parts)
    except ValueError:
        return None
    return h * 3600 + m * 60 + s


def parse_static_bundle(
    body: bytes, *, feed: FeedName, url: str, with_schedule: bool = False
) -> StaticGtfs:
    """Parse stops/routes/trips (and optionally calendar + stop_times spans). Thread-safe."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(body))
    except zipfile.BadZipFile as exc:
        raise FeedUnavailable(
            feed,
            f"static GTFS body ({len(body)} bytes) is not a zip archive: {exc}",
            kind=ErrorKind.UPSTREAM_PARSE,
            url=url,
        ) from exc
    with zf:
        names = set(zf.namelist())
        required = {"stops.txt", "routes.txt", "trips.txt"}
        if with_schedule:
            required |= {"stop_times.txt"}
        missing = sorted(required - names)
        if missing:
            raise FeedUnavailable(
                feed,
                f"static GTFS zip lacks {missing} (members: {sorted(names)[:12]})",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=url,
            )
        stop_rows = _read_csv(zf, "stops.txt")
        route_rows = _read_csv(zf, "routes.txt")
        trip_rows = _read_csv(zf, "trips.txt")
        calendar = (
            _read_csv(zf, "calendar.txt") if with_schedule and "calendar.txt" in names else []
        )
        calendar_dates = (
            _read_csv(zf, "calendar_dates.txt")
            if with_schedule and "calendar_dates.txt" in names
            else []
        )
        spans: dict[str, tuple[int, int]] = {}
        if with_schedule:
            for row in _read_csv(zf, "stop_times.txt"):
                t = _gtfs_time_s(row.get("departure_time") or row.get("arrival_time") or "")
                tid = row.get("trip_id") or ""
                if t is None or not tid:
                    continue
                lo, hi = spans.get(tid, (t, t))
                spans[tid] = (min(lo, t), max(hi, t))

    stops = {
        r["stop_id"]: StaticStop(
            name=(r.get("stop_name") or "").strip() or None,
            lat=_float(r.get("stop_lat")),
            lon=_float(r.get("stop_lon")),
        )
        for r in stop_rows
        if r.get("stop_id")
    }
    routes = {
        r["route_id"]: (
            (r.get("route_long_name") or "").strip() or (r.get("route_short_name") or "").strip()
        )
        or None
        for r in route_rows
        if r.get("route_id")
    }
    trips: dict[str, StaticTrip] = {}
    groups: dict[tuple[str, str], list[StaticTrip]] = {}
    for r in trip_rows:
        tid = r.get("trip_id")
        if not tid:
            continue
        st = StaticTrip(
            route_id=r.get("route_id") or None,
            headsign=(r.get("trip_headsign") or "").strip() or None,
            direction_id=_int(r.get("direction_id")),
            short_name=(r.get("trip_short_name") or "").strip() or None,
            service_id=r.get("service_id") or None,
        )
        trips[tid] = st
        if st.route_id and st.short_name:
            groups.setdefault((st.route_id, st.short_name), []).append(st)
    by_short: dict[tuple[str, str], StaticTrip | None] = {}
    for key, members in groups.items():
        distinct = {(m.headsign, m.direction_id) for m in members}
        by_short[key] = members[0] if len(distinct) == 1 else None
    if not stops:
        raise FeedUnavailable(
            feed,
            f"static GTFS stops.txt has no usable rows ({len(stop_rows)} rows)",
            kind=ErrorKind.UPSTREAM_PARSE,
            url=url,
        )
    return StaticGtfs(
        stops=stops,
        routes=routes,
        trips=trips,
        by_short_name=by_short,
        calendar=calendar,
        calendar_dates=calendar_dates,
        trip_spans=spans,
    )


_STATIC_PARSED: dict[tuple[str, bool], tuple[datetime, StaticGtfs]] = {}


def reset_static_cache() -> None:
    """Forget parsed static bundles. Tests only (pair with transit.reset_raw_cache)."""
    _STATIC_PARSED.clear()


async def load_static(
    client: httpx.AsyncClient,
    settings: Settings,
    url: str,
    *,
    feed: FeedName,
    with_schedule: bool = False,
) -> StaticGtfs:
    """Fetch (24 h cache, shared raw-bytes cache) and parse a static GTFS bundle, or raise."""
    try:
        raw = await raw_cache().get(
            client, url, feed=feed, ttl=STATIC_GTFS_TTL, retries=settings.http_retries
        )
    except FeedUnavailable as exc:
        raise FeedUnavailable(
            feed,
            f"static GTFS needed for stop names/coords is unavailable: {exc.message}",
            kind=exc.kind,
            url=url,
            upstream_status=exc.upstream_status,
            retry_after_s=exc.retry_after_s,
        ) from exc
    key = (url, with_schedule)
    cached = _STATIC_PARSED.get(key)
    if cached is not None and cached[0] == raw.fetched_at:
        return cached[1]
    parsed = await asyncio.to_thread(
        parse_static_bundle, raw.body, feed=feed, url=url, with_schedule=with_schedule
    )
    _STATIC_PARSED[key] = (raw.fetched_at, parsed)
    return parsed


# ---------------------------------------------------------------------------
# GTFS-realtime -> TransitTrip (shared with ferry.py)
# ---------------------------------------------------------------------------


def epoch(seconds: int) -> datetime | None:
    return datetime.fromtimestamp(seconds, UTC) if seconds > 0 else None


def header_time(msg: gtfs_realtime_pb2.FeedMessage) -> datetime | None:
    return epoch(msg.header.timestamp) if msg.header.HasField("timestamp") else None


@dataclass
class TripPair:
    trip_id: str
    tu: gtfs_realtime_pb2.TripUpdate | None = None
    vp: gtfs_realtime_pb2.VehiclePosition | None = None


def pair_entities(
    msgs: Iterable[gtfs_realtime_pb2.FeedMessage],
) -> tuple[list[TripPair], int, int]:
    """Pair trip updates with vehicle positions. Returns (pairs, dropped_no_trip_id, entities).

    An entity carrying both (Metro-North) is paired as-is, keyed by the trip update's
    trip_id. Otherwise trip updates and vehicles are joined on trip_id, across messages
    (NYC Ferry publishes them as two feeds). Entities with no trip_id are dropped.
    """
    order: list[str] = []
    pairs: dict[str, TripPair] = {}
    dropped = 0
    seen = 0

    def slot(tid: str) -> TripPair:
        if tid not in pairs:
            pairs[tid] = TripPair(tid)
            order.append(tid)
        return pairs[tid]

    for msg in msgs:
        for ent in msg.entity:
            has_tu, has_vp = ent.HasField("trip_update"), ent.HasField("vehicle")
            if not has_tu and not has_vp:
                continue
            seen += 1
            if has_tu:
                tid = ent.trip_update.trip.trip_id
                if not tid:
                    dropped += 1
                    continue
                p = slot(tid)
                p.tu = ent.trip_update
                if has_vp:
                    p.vp = ent.vehicle
                continue
            tid = ent.vehicle.trip.trip_id
            if not tid:
                dropped += 1
                continue
            slot(tid).vp = ent.vehicle
    return [pairs[t] for t in order], dropped, seen


def _delay(stu: gtfs_realtime_pb2.TripUpdate.StopTimeUpdate) -> int | None:
    if stu.HasField("arrival") and stu.arrival.HasField("delay"):
        return stu.arrival.delay
    if stu.HasField("departure") and stu.departure.HasField("delay"):
        return stu.departure.delay
    return None


def stop_times(
    tu: gtfs_realtime_pb2.TripUpdate | None, static: StaticGtfs
) -> list[TransitStopTime]:
    if tu is None:
        return []
    out: list[TransitStopTime] = []
    for stu in tu.stop_time_update:
        if not stu.stop_id:
            continue
        st = static.stop(stu.stop_id)
        out.append(
            TransitStopTime(
                stop_id=stu.stop_id,
                stop_name=st.name if st else None,
                lat=st.lat if st else None,
                lon=st.lon if st else None,
                arrival=epoch(stu.arrival.time) if stu.HasField("arrival") else None,
                departure=epoch(stu.departure.time) if stu.HasField("departure") else None,
                delay_s=_delay(stu),
                track=None,
            )
        )
    return out


def vehicle_status(vp: gtfs_realtime_pb2.VehiclePosition | None) -> VehicleStatus | None:
    if vp is None or not vp.HasField("current_status"):
        return None
    return VehicleStatus(
        gtfs_realtime_pb2.VehiclePosition.VehicleStopStatus.Name(vp.current_status)
    )


def reported_position(vp: gtfs_realtime_pb2.VehiclePosition | None) -> tuple[float, float] | None:
    """The vehicle's position when actually published. (0, 0) counts as absent."""
    if vp is None or not vp.HasField("position"):
        return None
    lat, lon = vp.position.latitude, vp.position.longitude
    if lat == 0.0 and lon == 0.0:
        return None
    return lat, lon


def _position_at(
    vp: gtfs_realtime_pb2.VehiclePosition | None, pos: tuple[float, float] | None
) -> datetime | None:
    """The vehicle entity's timestamp, only when it reports something about the vehicle.

    Metro-North stamps every vehicle entity with the feed time even when it carries no
    position, status or stop (268 of 304 on 2026-12-17); a time with nothing measured
    would read as a fix that never happened.
    """
    if vp is None or not vp.HasField("timestamp"):
        return None
    if pos is None and not vp.HasField("current_status") and not vp.stop_id:
        return None
    return epoch(vp.timestamp)


def build_trip(pair: TripPair, *, agency: TransitAgency, static: StaticGtfs) -> TransitTrip:
    """Map one paired trip to a TransitTrip with the reported position as-is (unfiltered)."""
    tu, vp = pair.tu, pair.vp
    descriptors = [d for d in ((tu.trip if tu else None), (vp.trip if vp else None)) if d]
    st_trip = static.trips.get(pair.trip_id)
    route_id = next((d.route_id for d in descriptors if d.route_id), None) or (
        st_trip.route_id if st_trip else None
    )
    vehicle_id = (vp.vehicle.id if vp and vp.vehicle.id else None) or (
        tu.vehicle.id if tu and tu.vehicle.id else None
    )
    if st_trip is None and route_id and vehicle_id:
        # Metro-North: realtime trip_ids are not static trip_ids; the vehicle id is the
        # train number, which is static trip_short_name. Unambiguous matches only.
        st_trip = static.by_short_name.get((route_id, vehicle_id))
    direction_id = next(
        (d.direction_id for d in descriptors if d.HasField("direction_id")),
        st_trip.direction_id if st_trip else None,
    )
    pos = reported_position(vp)
    return TransitTrip(
        agency=agency,
        trip_id=pair.trip_id,
        route_id=route_id,
        route_name=static.routes.get(route_id) if route_id else None,
        headsign=st_trip.headsign if st_trip else None,
        direction_id=direction_id,
        start_date=next((d.start_date for d in descriptors if d.start_date), None),
        vehicle_id=vehicle_id,
        vehicle_status=vehicle_status(vp),
        current_stop_id=(vp.stop_id or None) if vp else None,
        position_at=_position_at(vp, pos),
        lat=pos[0] if pos else None,
        lon=pos[1] if pos else None,
        stop_times=stop_times(tu, static),
    )


def serves_nyc(trip: TransitTrip) -> bool:
    return any(
        s.lat is not None and s.lon is not None and in_nyc_bbox(s.lat, s.lon)
        for s in trip.stop_times
    )


@dataclass
class RailFilterStats:
    dropped_no_nyc_stop: int = 0
    position_discarded: int = 0
    position_outside_nyc_kept: int = 0


def apply_commuter_rail_bbox(
    trips: Sequence[TransitTrip],
) -> tuple[list[TransitTrip], RailFilterStats]:
    """The commuter-rail NYC rule: see the module docstring."""
    stats = RailFilterStats()
    kept: list[TransitTrip] = []
    for trip in trips:
        lat, lon = trip.lat, trip.lon
        pos = (lat, lon) if lat is not None and lon is not None else None
        in_nyc_pos = pos is not None and in_nyc_bbox(*pos)
        if trip.stop_times:
            if not serves_nyc(trip):
                stats.dropped_no_nyc_stop += 1
                continue
        elif not in_nyc_pos:
            stats.dropped_no_nyc_stop += 1
            continue
        if pos is not None and not in_nyc_pos:
            if in_metro_sanity_box(*pos):
                stats.position_outside_nyc_kept += 1
            else:
                stats.position_discarded += 1
                kept.append(trip.model_copy(update={"lat": None, "lon": None}))
                continue
        kept.append(trip)
    return kept, stats


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


def _translated(ts: gtfs_realtime_pb2.TranslatedString) -> str | None:
    """Plain-text English first; MTA also publishes an 'en-html' copy of every string."""
    for lang in ("en", "en-US", ""):
        for tr in ts.translation:
            if tr.language == lang and tr.text:
                return tr.text
    for tr in ts.translation:
        if tr.text and not tr.language.endswith("html"):
            return tr.text
    return None


def _unique(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def parse_transit_alerts(
    msg: gtfs_realtime_pb2.FeedMessage, agency: TransitAgency
) -> tuple[list[TransitAlert], int]:
    """Map alert entities to TransitAlert. Returns (alerts, dropped_without_id_or_header)."""
    alerts: list[TransitAlert] = []
    dropped = 0
    for ent in msg.entity:
        if not ent.HasField("alert"):
            continue
        al = ent.alert
        header = _translated(al.header_text)
        if not ent.id or not header:
            dropped += 1
            continue
        starts = [p.start for p in al.active_period if p.HasField("start") and p.start > 0]
        open_ended = any(not p.HasField("end") or p.end == 0 for p in al.active_period)
        ends = [p.end for p in al.active_period if p.HasField("end") and p.end > 0]
        alerts.append(
            TransitAlert(
                agency=agency,
                id=ent.id,
                header=header,
                description=_translated(al.description_text),
                active_from=epoch(min(starts)) if starts else None,
                active_until=None if open_ended or not ends else epoch(max(ends)),
                routes=_unique(ie.route_id for ie in al.informed_entity),
                stop_ids=_unique(ie.stop_id for ie in al.informed_entity),
                effect=(
                    gtfs_realtime_pb2.Alert.Effect.Name(al.effect)
                    if al.HasField("effect")
                    else None
                ),
                # MTA publishes alert update times only in its Mercury extension, which is
                # not in the compiled bindings.
                updated_at=None,
            )
        )
    return alerts, dropped


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------


class _MtaRealtimeBase:
    name: FeedName
    ttl: timedelta

    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        self.client = client
        self.settings = settings

    def is_configured(self) -> bool:
        return True

    async def _raw(self, url: str, slug: str) -> RawFetch:
        try:
            return await raw_cache().get(
                self.client, url, feed=self.name, ttl=self.ttl, retries=self.settings.http_retries
            )
        except FeedUnavailable as exc:
            if exc.kind is ErrorKind.NOT_FOUND:
                raise FeedUnavailable(
                    self.name,
                    f"slug {slug!r} returned 404 at {url}; the MTA feed path is wrong or retired",
                    kind=ErrorKind.NOT_FOUND,
                    url=url,
                    upstream_status=404,
                ) from exc
            raise FeedUnavailable(
                self.name,
                f"slug {slug!r}: {exc.message}",
                kind=exc.kind,
                url=url,
                upstream_status=exc.upstream_status,
                retry_after_s=exc.retry_after_s,
            ) from exc


class _CommuterRailTripsAdapter(_MtaRealtimeBase):
    agency: ClassVar[TransitAgency]
    slug: ClassVar[str]

    @property
    def source_url(self) -> str:
        return mta_feed_url(self.settings.mta_gtfs_base, self.slug)

    @property
    def static_url(self) -> str:
        raise NotImplementedError

    async def fetch(self) -> Snapshot[TransitTrip]:
        started = time.perf_counter()
        url = self.source_url
        raw, static = await asyncio.gather(
            self._raw(url, self.slug),
            load_static(self.client, self.settings, self.static_url, feed=self.name),
        )
        msg = parse_feed_message(raw.body, feed=self.name, url=url, slug=self.slug)
        pairs, no_tid, entities = pair_entities([msg])
        if no_tid:
            log.warning("%s: dropped %d entities without a trip_id", self.name.value, no_tid)
        if not pairs:
            raise FeedUnavailable(
                self.name,
                f"slug {self.slug!r} decoded with zero trips ({entities} trip/vehicle "
                f"entities); {self.agency.value} always has trips in progress or about to "
                "depart, so treating it as an upstream fault",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=url,
            )
        built = [build_trip(p, agency=self.agency, static=static) for p in pairs]
        records, stats = apply_commuter_rail_bbox(built)
        if stats.dropped_no_nyc_stop:
            log.info(
                "%s: dropped %d of %d trips serving no stop inside the NYC bbox",
                self.name.value,
                stats.dropped_no_nyc_stop,
                len(built),
            )
        if stats.position_discarded:
            log.warning(
                "%s: discarded %d vehicle positions outside the metro sanity box %s",
                self.name.value,
                stats.position_discarded,
                METRO_SANITY_BOX,
            )
        if not records:
            raise FeedUnavailable(
                self.name,
                f"all {len(built)} decoded trips were dropped by the NYC stop rule; the "
                "static stop join is probably broken (realtime stop_ids vs static stops.txt)",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=url,
            )
        unjoined = sum(1 for t in records for s in t.stop_times if s.stop_name is None)
        if unjoined:
            log.warning(
                "%s: %d stop updates have stop_ids missing from static stops.txt",
                self.name.value,
                unjoined,
            )
        return Snapshot[TransitTrip](
            feed=self.name,
            fetched_at=raw.fetched_at,
            stale_after=raw.fetched_at + self.ttl,
            source_url=url,
            records=records,
            upstream_generated_at=header_time(msg),
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
        )


class LirrAdapter(_CommuterRailTripsAdapter):
    """LIRR trip updates + vehicle positions, joined to the LIRR static GTFS."""

    name = FeedName.LIRR
    ttl = DEFAULT_TTL[FeedName.LIRR]
    agency = TransitAgency.LIRR
    slug = LIRR_RT_SLUG

    @property
    def static_url(self) -> str:
        return self.settings.lirr_static_gtfs_url


class MetroNorthAdapter(_CommuterRailTripsAdapter):
    """Metro-North trip updates + vehicle entities, joined to the MNR static GTFS."""

    name = FeedName.METRO_NORTH
    ttl = DEFAULT_TTL[FeedName.METRO_NORTH]
    agency = TransitAgency.METRO_NORTH
    slug = MNR_RT_SLUG

    @property
    def static_url(self) -> str:
        return self.settings.mnr_static_gtfs_url


@dataclass(frozen=True)
class _AlertSource:
    agency: TransitAgency
    slug: str


ALERT_SOURCES: tuple[_AlertSource, ...] = (
    _AlertSource(TransitAgency.LIRR, LIRR_ALERTS_SLUG),
    _AlertSource(TransitAgency.METRO_NORTH, MNR_ALERTS_SLUG),
)


class CommuterRailAlertsAdapter(_MtaRealtimeBase):
    """LIRR + Metro-North service alerts merged; one agency down degrades, both down raises."""

    name = FeedName.COMMUTER_RAIL_ALERTS
    ttl = DEFAULT_TTL[FeedName.COMMUTER_RAIL_ALERTS]

    def url_for(self, slug: str) -> str:
        return mta_feed_url(self.settings.mta_gtfs_base, slug)

    @property
    def source_url(self) -> str:
        return mta_feed_url(
            self.settings.mta_gtfs_base, "{" + ",".join(s.slug for s in ALERT_SOURCES) + "}"
        )

    async def _one(self, src: _AlertSource) -> tuple[RawFetch, list[TransitAlert], datetime | None]:
        url = self.url_for(src.slug)
        raw = await self._raw(url, src.slug)
        msg = parse_feed_message(raw.body, feed=self.name, url=url, slug=src.slug)
        alerts, dropped = parse_transit_alerts(msg, src.agency)
        if dropped:
            log.warning(
                "%s %s: dropped %d alerts without id/header text",
                self.name.value,
                src.agency.value,
                dropped,
            )
        return raw, alerts, header_time(msg)

    async def fetch(self) -> Snapshot[TransitAlert]:
        started = time.perf_counter()
        results = await asyncio.gather(
            *(self._one(s) for s in ALERT_SOURCES), return_exceptions=True
        )
        failures: list[tuple[_AlertSource, FeedUnavailable]] = []
        served: list[tuple[_AlertSource, RawFetch, list[TransitAlert], datetime | None]] = []
        for src, result in zip(ALERT_SOURCES, results, strict=True):
            if isinstance(result, FeedUnavailable):
                failures.append((src, result))
            elif isinstance(result, BaseException):
                failures.append(
                    (
                        src,
                        FeedUnavailable(
                            self.name,
                            f"slug {src.slug!r}: {type(result).__name__}: {result}",
                            kind=ErrorKind.INTERNAL,
                            url=self.url_for(src.slug),
                        ),
                    )
                )
            else:
                served.append((src, *result))
        for _src, exc in failures:
            if exc.kind is ErrorKind.NOT_FOUND:
                raise exc
        if not served:
            first = failures[0][1]
            raise FeedUnavailable(
                self.name,
                "both alert feeds failed: "
                + "; ".join(f"{s.agency.value}: {e.message}" for s, e in failures),
                kind=first.kind,
                url=self.source_url,
                upstream_status=first.upstream_status,
                retry_after_s=first.retry_after_s,
            )
        for src, exc in failures:
            log.warning(
                "%s: serving partial alerts; %s feed failed (%s): %s",
                self.name.value,
                src.agency.value,
                exc.kind.value,
                exc.message,
            )
        records = [a for _s, _r, alerts, _g in served for a in alerts]
        generated = [g for _s, _r, _a, g in served if g is not None]
        fetched_at = min(r.fetched_at for _s, r, _a, _g in served)
        source_url = self.source_url if not failures else self.url_for(served[0][0].slug)
        if not records:
            log.warning("%s: alert feeds decoded with zero alerts", self.name.value)
        return Snapshot[TransitAlert](
            feed=self.name,
            fetched_at=fetched_at,
            stale_after=fetched_at + self.ttl,
            source_url=source_url,
            records=records,
            upstream_generated_at=min(generated) if generated else None,
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
        )


__all__ = [
    "ALERT_SOURCES",
    "LIRR_ALERTS_SLUG",
    "LIRR_RT_SLUG",
    "METRO_SANITY_BOX",
    "MNR_ALERTS_SLUG",
    "MNR_RT_SLUG",
    "CommuterRailAlertsAdapter",
    "LirrAdapter",
    "MetroNorthAdapter",
    "StaticGtfs",
    "apply_commuter_rail_bbox",
    "build_trip",
    "header_time",
    "in_metro_sanity_box",
    "load_static",
    "mta_feed_url",
    "pair_entities",
    "parse_static_bundle",
    "parse_transit_alerts",
    "reset_static_cache",
]
