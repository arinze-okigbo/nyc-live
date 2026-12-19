"""city_now / near_me / what_changed (lane B). Frozen signatures; bodies by the lane.

Every answer is assembled with `build_answer`. One section per domain; a domain whose feed
is down, not configured or not registered is a `Missing`, never a zero. Summary lines are
generated from each section's own `data`, so they only restate numbers present there.

Borough filtering (city_now, what_changed): records carrying a borough tag are matched on
the upper-cased tag; located records without a tag (Citi Bike, elevators, 511 events, bus)
are placed with a point-in-polygon test over the BOUNDARIES borough polygons (a latitude
bucketed edge index, built once per boundaries snapshot). Subway, commuter-rail and ferry
trips and alerts carry neither, so they stay city-wide and say so in `notes`.
"""

from __future__ import annotations

import asyncio
import math
import statistics
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from nyc_live.contracts import (
    BikeStation,
    Boundary,
    BoundaryKind,
    Envelope,
    FeedName,
    GeoQuery,
    NY511Event,
    PermittedEvent,
    ServiceRequest,
    StreetClosure,
    SubwayAlert,
    SubwayStop,
    SubwayTrip,
    TransitAlert,
    TransitTrip,
    now_utc,
)
from nyc_live.geo import filter_nearby, haversine_m, in_nyc_bbox
from nyc_live.services import places  # module import: places <-> semantic import cycle
from nyc_live.services.nearby import nearby
from nyc_live.services.registry import Services
from nyc_live.services.semantic.metrics import BOROUGHS, get_metric
from nyc_live.services.semantic.types import (
    Missing,
    Provenance,
    Section,
    SemanticAnswer,
    build_answer,
    missing_from_envelope,
    provenance_from_envelope,
    provenance_from_table,
)
from nyc_live.services.subway import alerts_near, subway_arrivals

NYC_TZ = ZoneInfo("America/New_York")
MAX_WINDOW = timedelta(days=7)
MIN_RADIUS_M = 50.0
MAX_RADIUS_M = 5000.0
ITEM_CAP = 10
TOP_N = 5

_BOROUGH_ALIASES: dict[str, str] = {
    "manhattan": "MANHATTAN",
    "mn": "MANHATTAN",
    "new york": "MANHATTAN",
    "brooklyn": "BROOKLYN",
    "bk": "BROOKLYN",
    "bklyn": "BROOKLYN",
    "kings": "BROOKLYN",
    "queens": "QUEENS",
    "qn": "QUEENS",
    "qns": "QUEENS",
    "bronx": "BRONX",
    "the bronx": "BRONX",
    "bx": "BRONX",
    "staten island": "STATEN ISLAND",
    "si": "STATEN ISLAND",
    "richmond": "STATEN ISLAND",
}


def normalize_borough(raw: str | None) -> str | None:
    """Upper-case borough name from user input (`bk`, `Staten Island`, ...); None passes through."""
    if raw is None:
        return None
    key = places.normalize(raw)
    if key in _BOROUGH_ALIASES:
        return _BOROUGH_ALIASES[key]
    if key.upper() in BOROUGHS:
        return key.upper()
    raise ValueError(
        f"unknown borough {raw!r}; use one of {', '.join(BOROUGHS)} (or bk, mn, qn, bx, si)"
    )


def _boro(tag: str | None) -> str | None:
    return tag.strip().upper() if tag else None


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat() if dt is not None else None


def _fmt(x: float | int) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:.1f}"


def _plural(n: int, one: str, many: str | None = None) -> str:
    return one if n == 1 else (many or one + "s")


# ---------------------------------------------------------------------------
# Borough point-in-polygon index (fast: latitude-bucketed edges, even-odd rule)
# ---------------------------------------------------------------------------

_BUCKETS = 128
_Edge = tuple[float, float, float, float]  # lat_a, lon_a, lat_b, lon_b


class _Part:
    """One polygon (exterior + holes) with its edges bucketed by latitude."""

    def __init__(self, borough: str, polygon: Sequence[Sequence[tuple[float, float]]]) -> None:
        self.borough = borough
        pts = [p for ring in polygon for p in ring]
        self.min_lat = min(p[0] for p in pts)
        self.max_lat = max(p[0] for p in pts)
        self.min_lon = min(p[1] for p in pts)
        self.max_lon = max(p[1] for p in pts)
        self._span = (self.max_lat - self.min_lat) or 1.0
        self.buckets: list[list[_Edge]] = [[] for _ in range(_BUCKETS)]
        for ring in polygon:
            for i in range(len(ring)):
                (la, oa), (lb, ob) = ring[i - 1], ring[i]
                if la == lb:
                    continue
                for k in range(self._bucket(min(la, lb)), self._bucket(max(la, lb)) + 1):
                    self.buckets[k].append((la, oa, lb, ob))

    def _bucket(self, lat: float) -> int:
        return max(0, min(_BUCKETS - 1, int((lat - self.min_lat) / self._span * _BUCKETS)))

    def contains(self, lat: float, lon: float) -> bool:
        if not (self.min_lat <= lat <= self.max_lat and self.min_lon <= lon <= self.max_lon):
            return False
        inside = False
        for la, oa, lb, ob in self.buckets[self._bucket(lat)]:
            if (la > lat) != (lb > lat) and lon < oa + (lat - la) * (ob - oa) / (lb - la):
                inside = not inside
        return inside


class BoroughIndex:
    def __init__(self, boroughs: Iterable[Boundary]) -> None:
        self._parts = [
            _Part(b.name.upper(), poly)
            for b in boroughs
            if b.kind is BoundaryKind.BOROUGH
            for poly in b.polygons
        ]

    def borough_of(self, lat: float, lon: float) -> str | None:
        for part in self._parts:
            if part.contains(lat, lon):
                return part.borough
        return None


_INDEX_CACHE: dict[tuple[Any, ...], BoroughIndex] = {}


def _borough_index(env: Envelope[Boundary]) -> BoroughIndex:
    key = (env.fetched_at, len(env.records))
    idx = _INDEX_CACHE.get(key)
    if idx is None:
        _INDEX_CACHE.clear()
        idx = _INDEX_CACHE[key] = BoroughIndex(env.records)
    return idx


# ---------------------------------------------------------------------------
# Shared plumbing
# ---------------------------------------------------------------------------


class _NeedBoundaries(Exception):
    """A borough filter on located records needs the boundaries feed and it is unusable."""


class _Empty(Exception):
    """The feed answered with no records where at least one is required to compute anything."""


@dataclass
class _Ctx:
    now: datetime
    borough: str | None = None
    index: BoroughIndex | None = None
    boundaries_env: Envelope[Boundary] | None = None
    today: date = field(init=False)

    def __post_init__(self) -> None:
        self.today = self.now.astimezone(NYC_TZ).date()

    def by_tag[T](self, records: Iterable[T], tag: Callable[[T], str | None]) -> list[T]:
        if self.borough is None:
            return list(records)
        return [r for r in records if _boro(tag(r)) == self.borough]

    def by_point[T](self, records: Iterable[T]) -> tuple[list[T], int]:
        """(records inside the borough, records with no coordinates that cannot be placed)."""
        if self.borough is None:
            return list(records), 0
        if self.index is None:
            raise _NeedBoundaries
        kept: list[T] = []
        unplaced = 0
        for r in records:
            lat, lon = getattr(r, "lat", None), getattr(r, "lon", None)
            if lat is None or lon is None:
                unplaced += 1
            elif self.index.borough_of(lat, lon) == self.borough:
                kept.append(r)
        return kept, unplaced


def _usable(env: Envelope[Any] | None) -> bool:
    return env is not None and env.status != "error"


def _missing(feed: FeedName, env: Envelope[Any] | None, message: str | None = None) -> Missing:
    if env is None:
        return Missing(
            feed=feed.value,
            reason="not_configured",
            message=message or f"{feed.value} is not registered in this deployment",
        )
    return missing_from_envelope(env, message=message)


def _reason(env: Envelope[Any]) -> str:
    return env.error.kind.value if env.error is not None else env.status


def _compose(
    parts: dict[FeedName, Envelope[Any] | None],
    build: Callable[[dict[FeedName, Envelope[Any]]], tuple[dict[str, Any], list[str]]],
    ctx: _Ctx | None = None,
    *,
    required: tuple[FeedName, ...] = (),
) -> Section | Missing:
    """Build a section from whichever inputs are usable.

    `required` inputs must be usable or the whole section is `Missing` for the first
    unusable one (a section cannot be computed without them).

    All inputs down -> `Missing` for the first one. Some down -> a section from the rest
    whose notes name each absent input (the data keys it would have produced are omitted,
    never zero-filled). Provenance lists every input that exists, including the broken ones.
    """
    usable = {f: e for f, e in parts.items() if e is not None and e.status != "error"}
    first = next(iter(parts))
    if not usable:
        return _missing(first, parts[first])
    for feed in required:
        if feed not in usable:
            return _missing(feed, parts.get(feed))
    try:
        data, notes = build(usable)
    except _NeedBoundaries:
        bf = FeedName.BOUNDARIES
        env = ctx.boundaries_env if ctx is not None else None
        return _missing(
            bf,
            env,
            "cannot apply the borough filter to located records without the boundaries feed",
        )
    except _Empty as exc:
        feed = next(iter(usable))
        return Missing(
            feed=feed.value,
            reason="upstream_parse",
            message=str(exc),
            provenance=provenance_from_envelope(usable[feed]),
        )
    for f, e in parts.items():
        if f in usable:
            continue
        notes.append(
            f"{f.value} unavailable ({_reason(e) if e is not None else 'not_configured'}); "
            "its figures are omitted, not zero"
        )
    provs = [provenance_from_envelope(e) for e in parts.values() if e is not None]
    return Section(provenance=provs, data=data, notes=notes)


async def _fetch_all(
    services: Services, feeds: Sequence[FeedName]
) -> dict[FeedName, Envelope[Any] | None]:
    async def one(feed: FeedName) -> Envelope[Any] | None:
        if feed not in services.registry:
            return None
        return await services.registry[feed].get()

    got = await asyncio.gather(*(one(f) for f in feeds))
    return dict(zip(feeds, got, strict=True))


def _is_active(a: SubwayAlert | TransitAlert, now: datetime) -> bool:
    return (a.active_from is None or a.active_from <= now) and (
        a.active_until is None or a.active_until >= now
    )


def _top(counter: Counter[str], n: int = TOP_N) -> list[tuple[str, int]]:
    return sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[:n]


def _lag_note(feed_metric: str) -> str:
    note = get_metric(feed_metric).lag_note
    return note or ""


def _borough_notes(ctx: _Ctx, what: str) -> list[str]:
    if ctx.borough is None:
        return []
    return [f"{what} are not tagged with a borough or a position; this section is city-wide."]


# ---------------------------------------------------------------------------
# city_now domains
# ---------------------------------------------------------------------------


def _weather(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        env = u[FeedName.WEATHER]
        if not env.records:
            raise _Empty("weather feed returned no station report")
        rep = env.records[0]
        alerts = [a for a in rep.alerts if a.expires is None or a.expires >= ctx.now]
        hours = [p for p in rep.hourly if p.end > ctx.now][:3]
        notes = ["Observation is from the nearest NWS station; not filtered by borough."]
        if not hours:
            notes.append("No hourly forecast periods available for this station right now.")
        temp = rep.observation.temperature_c
        return {
            "station": rep.station_name,
            "observed_at": _iso(rep.observation.observed_at),
            "temperature_c": round(temp, 1) if temp is not None else None,
            "conditions": rep.observation.text,
            "alerts_active": len(alerts),
            "alerts": [
                {
                    "event": a.event,
                    "severity": a.severity.value,
                    "headline": a.headline,
                    "expires": _iso(a.expires),
                }
                for a in alerts[:TOP_N]
            ],
            "next_hours": [
                {
                    "start": _iso(p.start),
                    "temperature_c": round(p.temperature_c, 1)
                    if p.temperature_c is not None
                    else None,
                    "short_forecast": p.short_forecast,
                    "precip_probability_pct": p.precip_probability_pct,
                }
                for p in hours
            ],
        }, notes

    return _compose({FeedName.WEATHER: envs[FeedName.WEATHER]}, build, ctx)


def _subway(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        data: dict[str, Any] = {}
        notes = _borough_notes(ctx, "Subway trips and alerts")
        if FeedName.MTA_SUBWAY in u:
            trips: list[SubwayTrip] = u[FeedName.MTA_SUBWAY].records
            active = {
                t.trip_id
                for t in trips
                if any((st.arrival or st.departure or ctx.now) >= ctx.now for st in t.stop_times)
            }
            data["trains_active"] = len(active)
        if FeedName.MTA_SUBWAY_ALERTS in u:
            alerts = [a for a in u[FeedName.MTA_SUBWAY_ALERTS].records if _is_active(a, ctx.now)]
            routes: Counter[str] = Counter(r for a in alerts for r in set(a.routes))
            data["alerts_active"] = len(alerts)
            data["top_affected_routes"] = [{"route": r, "alerts": n} for r, n in _top(routes)]
        return data, notes

    return _compose(
        {k: envs[k] for k in (FeedName.MTA_SUBWAY, FeedName.MTA_SUBWAY_ALERTS)}, build, ctx
    )


def _median_delay(trips: Iterable[TransitTrip]) -> tuple[float | None, int]:
    delays: list[int] = []
    for t in trips:
        d = next((st.delay_s for st in t.stop_times if st.delay_s is not None), None)
        if d is not None:
            delays.append(d)
    return (statistics.median(delays) if delays else None), len(delays)


def _rail(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        data: dict[str, Any] = {}
        notes = _borough_notes(ctx, "Commuter-rail trips and alerts")
        for feed, key in ((FeedName.LIRR, "lirr"), (FeedName.METRO_NORTH, "metro_north")):
            if feed in u:
                trips: list[TransitTrip] = u[feed].records
                med, n = _median_delay(trips)
                data[key] = {
                    "trips_active": len(trips),
                    "median_delay_s": round(med, 1) if med is not None else None,
                    "trips_with_published_delay": n,
                }
        if FeedName.COMMUTER_RAIL_ALERTS in u:
            data["commuter_rail_alerts"] = sum(
                1 for a in u[FeedName.COMMUTER_RAIL_ALERTS].records if _is_active(a, ctx.now)
            )
        if "lirr" in data or "metro_north" in data:
            notes.append(
                "median_delay_s is the median over trips of each trip's first published stop "
                "delay (positive = late); null means no trip publishes one, not 'on time'. "
                "Metro-North publishes few delays and NYC Ferry none."
            )
        return data, notes

    keys = (FeedName.LIRR, FeedName.METRO_NORTH, FeedName.COMMUTER_RAIL_ALERTS)
    return _compose({k: envs[k] for k in keys}, build, ctx)


def _ferry(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        return (
            {"trips_active": len(u[FeedName.NYC_FERRY].records)},
            _borough_notes(ctx, "Ferry trips"),
        )

    return _compose({FeedName.NYC_FERRY: envs[FeedName.NYC_FERRY]}, build, ctx)


def _bus(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        vehicles, unplaced = ctx.by_point(u[FeedName.MTA_BUS].records)
        notes: list[str] = []
        if unplaced:
            notes.append(
                f"{unplaced} vehicles without coordinates are excluded by the borough filter."
            )
        return {
            "vehicles_active": len(vehicles),
            "routes_active": len({v.route_id for v in vehicles if v.route_id}),
        }, notes

    return _compose({FeedName.MTA_BUS: envs[FeedName.MTA_BUS]}, build, ctx)


def _installed(stations: Iterable[BikeStation]) -> list[BikeStation]:
    return [s for s in stations if s.is_installed]


def _citibike(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        stations, _ = ctx.by_point(_installed(u[FeedName.CITIBIKE].records))
        return {
            "bikes_available": sum(s.bikes_available for s in stations),
            "docks_available": sum(s.docks_available for s in stations),
            "stations_reporting": len(stations),
            "stations_empty": sum(1 for s in stations if s.is_renting and s.bikes_available == 0),
        }, ["Installed stations only; stations_empty counts renting stations with 0 bikes."]

    return _compose({FeedName.CITIBIKE: envs[FeedName.CITIBIKE]}, build, ctx)


def _lag(
    env: Envelope[Any], newest: datetime | None, now: datetime
) -> tuple[float | None, str | None, datetime | None]:
    """(lag hours, basis, as-of) from upstream_generated_at, else the newest created time."""
    if env.upstream_generated_at is not None:
        as_of, basis = env.upstream_generated_at, "upstream_generated_at"
    elif newest is not None:
        as_of, basis = newest, "newest_created_at"
    else:
        return None, None, None
    return round(max((now - as_of).total_seconds(), 0.0) / 3600, 1), basis, as_of


def _nyc311(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        env = u[FeedName.NYC_311]
        recs: list[ServiceRequest] = env.records
        newest = max((r.created_at for r in recs), default=None)
        lag_h, basis, as_of = _lag(env, newest, ctx.now)
        notes = [_lag_note("nyc311.requests")]
        data: dict[str, Any] = {
            "records_fetched": len(recs),
            "newest_created_at": _iso(newest),
            "lag_hours": lag_h,
            "lag_basis": basis,
            "as_of": _iso(as_of),
        }
        if newest is None:
            notes.append("The feed returned no requests, so no 24 h window can be placed.")
            data |= {"requests_24h": 0, "top_complaint_types": []}
            return data, notes
        window = [r for r in recs if r.created_at > newest - timedelta(hours=24)]
        window = ctx.by_tag(window, lambda r: r.borough)
        types = Counter(r.complaint_type for r in window)
        data |= {
            "requests_24h": len(window),
            "top_complaint_types": [{"complaint_type": t, "count": n} for t, n in _top(types)],
        }
        notes.append(
            "requests_24h covers the newest 24 h of published data (not the last 24 h of the "
            "wall clock) among the records the adapter fetched."
        )
        return data, notes

    return _compose({FeedName.NYC_311: envs[FeedName.NYC_311]}, build, ctx)


def _collisions(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        env = u[FeedName.COLLISIONS]
        recs = env.records
        if not recs:
            raise _Empty("collisions feed returned no records")
        newest = max(r.crashed_at for r in recs)
        day = newest.astimezone(NYC_TZ).date()
        same_day = [r for r in recs if r.crashed_at.astimezone(NYC_TZ).date() == day]
        rows = ctx.by_tag(same_day, lambda r: r.borough)
        return {
            "newest_day": day.isoformat(),
            "lag_days": (ctx.today - day).days,
            "crashes": len(rows),
            "injured": sum(r.persons_injured for r in rows),
            "killed": sum(r.persons_killed for r in rows),
        }, [
            _lag_note("collisions.crashes"),
            "Figures are for the newest published day, which may be incomplete.",
        ]

    return _compose({FeedName.COLLISIONS: envs[FeedName.COLLISIONS]}, build, ctx)


def _occurrences(events: Iterable[PermittedEvent]) -> list[PermittedEvent]:
    """One record per (event_id, starts_at) occurrence."""
    seen: dict[tuple[str, datetime], PermittedEvent] = {}
    for e in events:
        seen.setdefault((e.event_id, e.starts_at), e)
    return list(seen.values())


def _event_item(e: PermittedEvent) -> dict[str, Any]:
    return {
        "event_id": e.event_id,
        "name": e.name,
        "borough": _boro(e.borough),
        "location": e.location,
        "starts_at": _iso(e.starts_at),
        "ends_at": _iso(e.ends_at),
    }


def _events_now(
    events: Iterable[PermittedEvent], ctx: _Ctx
) -> tuple[list[PermittedEvent], list[PermittedEvent], int]:
    """(in progress now, later today, count with no end time that started before now)."""
    in_progress: list[PermittedEvent] = []
    later: list[PermittedEvent] = []
    no_end = 0
    for e in _occurrences(events):
        if e.starts_at <= ctx.now:
            if e.ends_at is None:
                no_end += 1
            elif e.ends_at > ctx.now:
                in_progress.append(e)
        elif e.starts_at.astimezone(NYC_TZ).date() == ctx.today:
            later.append(e)
    in_progress.sort(key=lambda e: (e.ends_at or e.starts_at, e.event_id))
    later.sort(key=lambda e: (e.starts_at, e.event_id))
    return in_progress, later, no_end


def _events(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        recs = ctx.by_tag(u[FeedName.PERMITTED_EVENTS].records, lambda e: e.borough)
        in_progress, later, no_end = _events_now(recs, ctx)
        notes = ["Permitted events are keyed on (event_id, starts_at); long-running permits recur."]
        if no_end:
            notes.append(f"{no_end} started occurrences have no end time and are not counted.")
        return {
            "in_progress_count": len(in_progress),
            "later_today_count": len(later),
            "in_progress": [_event_item(e) for e in in_progress[:ITEM_CAP]],
            "later_today": [_event_item(e) for e in later[:ITEM_CAP]],
        }, notes

    return _compose({FeedName.PERMITTED_EVENTS: envs[FeedName.PERMITTED_EVENTS]}, build, ctx)


def _closure_in_effect(c: StreetClosure, today: date) -> bool | None:
    """True/False, or None when the closure carries no dates at all."""
    if c.work_starts is None and c.work_ends is None:
        return None
    if c.work_starts is not None and c.work_starts.astimezone(NYC_TZ).date() > today:
        return False
    return not (c.work_ends is not None and c.work_ends.astimezone(NYC_TZ).date() < today)


def _closures(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        recs = ctx.by_tag(u[FeedName.STREET_CLOSURES].records, lambda c: c.borough)
        states = [(c, _closure_in_effect(c, ctx.today)) for c in recs]
        active = [c for c, s in states if s]
        undated = sum(1 for _, s in states if s is None)
        purposes = Counter(c.purpose for c in active if c.purpose)
        notes = ["Closure segments are counted by calendar day (America/New_York)."]
        if undated:
            notes.append(f"{undated} closures carry no dates and are not counted.")
        return {
            "in_effect_today": len(active),
            "top_purposes": [{"purpose": p, "count": n} for p, n in _top(purposes)],
        }, notes

    return _compose({FeedName.STREET_CLOSURES: envs[FeedName.STREET_CLOSURES]}, build, ctx)


def _elevators(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        recs = u[FeedName.MTA_ELEVATOR_OUTAGES].records
        current = [o for o in recs if not o.is_upcoming]
        kept, unplaced = ctx.by_point(current)
        notes: list[str] = []
        if unplaced:
            notes.append(
                f"{unplaced} outages have no coordinates (station not matched) and are "
                "excluded by the borough filter."
            )
        data: dict[str, Any] = {"outages_active": len(kept)}
        if ctx.borough is None:
            data["upcoming_scheduled"] = sum(1 for o in recs if o.is_upcoming)
        return data, notes

    return _compose(
        {FeedName.MTA_ELEVATOR_OUTAGES: envs[FeedName.MTA_ELEVATOR_OUTAGES]}, build, ctx
    )


def _air(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        aqis = [r.us_aqi for r in u[FeedName.AIR_QUALITY].records if r.us_aqi is not None]
        if not aqis:
            raise _Empty("air-quality feed returned no US AQI values")
        return {
            "us_aqi_max": max(aqis),
            "us_aqi_min": min(aqis),
            "grid_cells": len(aqis),
        }, [
            "Modelled air quality (Open-Meteo grid cells), not an EPA monitor; not filtered by borough."
        ]

    return _compose({FeedName.AIR_QUALITY: envs[FeedName.AIR_QUALITY]}, build, ctx)


def _traffic(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        events: list[NY511Event] = u[FeedName.NY511_EVENTS].records
        kept, _ = ctx.by_point(events)
        sev = Counter(e.severity.value for e in kept)
        types = Counter(e.event_type for e in kept)
        return {
            "events_active": len(kept),
            "by_severity": dict(sorted(sev.items())),
            "top_event_types": [{"event_type": t, "count": n} for t, n in _top(types)],
        }, []

    return _compose({FeedName.NY511_EVENTS: envs[FeedName.NY511_EVENTS]}, build, ctx)


# -- summary lines (derived from section data only) ---------------------------


def _line_weather(d: dict[str, Any]) -> str:
    parts = []
    if d.get("temperature_c") is not None:
        parts.append(f"{_fmt(d['temperature_c'])} C")
    if d.get("conditions"):
        parts.append(str(d["conditions"]))
    return f"Weather: {', '.join(parts) or 'observation unavailable'}; active NWS alerts: {d['alerts_active']}."


def _line_subway(d: dict[str, Any]) -> str:
    bits = []
    if "trains_active" in d:
        bits.append(f"{d['trains_active']} trains active")
    if "alerts_active" in d:
        bits.append(f"{d['alerts_active']} active {_plural(d['alerts_active'], 'alert')}")
        top = d["top_affected_routes"]
        if top:
            bits.append("most affected routes: " + ", ".join(t["route"] for t in top[:3]))
    return "Subway: " + ", ".join(bits) + "."


def _line_rail(d: dict[str, Any]) -> str:
    bits = []
    for key, label in (("lirr", "LIRR"), ("metro_north", "Metro-North")):
        if key in d:
            part = f"{label} {d[key]['trips_active']} trips"
            if d[key]["median_delay_s"] is not None:
                part += f" (median published delay {_fmt(d[key]['median_delay_s'])} s)"
            bits.append(part)
    if "commuter_rail_alerts" in d:
        bits.append(f"{d['commuter_rail_alerts']} commuter-rail alerts")
    return "Commuter rail: " + ", ".join(bits) + "."


def _line_collisions(d: dict[str, Any]) -> str:
    return (
        f"Collisions on {d['newest_day']} (newest published day): {d['crashes']} crashes, "
        f"{d['injured']} injured, {d['killed']} killed."
    )


def _line_nyc311(d: dict[str, Any]) -> str:
    line = f"311: {d['requests_24h']} requests in the newest 24 h of published data"
    if d["top_complaint_types"]:
        top = d["top_complaint_types"][0]
        line += f" (top: {top['complaint_type']}, {top['count']})"
    if d["lag_hours"] is not None:
        line += f"; data runs {_fmt(d['lag_hours'])} h behind"
    return line + "."


_CITY_NOW_LINES: dict[str, Callable[[dict[str, Any]], str]] = {
    "weather": _line_weather,
    "subway": _line_subway,
    "rail": _line_rail,
    "ferry": lambda d: f"Ferry: {d['trips_active']} trips active.",
    "bus": lambda d: f"Bus: {d['vehicles_active']} vehicles on {d['routes_active']} routes.",
    "citibike": lambda d: (
        f"Citi Bike: {d['bikes_available']} bikes and {d['docks_available']} docks available "
        f"across {d['stations_reporting']} stations, {d['stations_empty']} empty."
    ),
    "nyc311": _line_nyc311,
    "collisions": _line_collisions,
    "events": lambda d: (
        f"Events: {d['in_progress_count']} permitted events in progress, "
        f"{d['later_today_count']} later today."
    ),
    "closures": lambda d: (
        f"Closures: {d['in_effect_today']} street closure segments in effect today."
    ),
    "elevators": lambda d: f"Elevators: {d['outages_active']} outages.",
    "air": lambda d: (
        f"Air: US AQI {d['us_aqi_min']} to {d['us_aqi_max']} across {d['grid_cells']} grid cells."
        if d["us_aqi_min"] != d["us_aqi_max"]
        else f"Air: US AQI {d['us_aqi_max']} across {d['grid_cells']} grid cells."
    ),
    "traffic_511": lambda d: f"Traffic (511NY): {d['events_active']} active events.",
}

_CITY_NOW_COUNT: dict[str, Callable[[dict[str, Any]], int]] = {
    "weather": lambda d: d["alerts_active"],
    "subway": lambda d: d.get("trains_active", 0),
    "rail": lambda d: sum(d[k]["trips_active"] for k in ("lirr", "metro_north") if k in d),
    "ferry": lambda d: d["trips_active"],
    "bus": lambda d: d["vehicles_active"],
    "citibike": lambda d: d["stations_reporting"],
    "nyc311": lambda d: d["requests_24h"],
    "collisions": lambda d: d["crashes"],
    "events": lambda d: d["in_progress_count"],
    "closures": lambda d: d["in_effect_today"],
    "elevators": lambda d: d["outages_active"],
    "air": lambda d: d["grid_cells"],
    "traffic_511": lambda d: d["events_active"],
}


def _unavailable_line(sections: dict[str, Section | Missing]) -> list[str]:
    gone = [f"{k} ({s.reason})" for k, s in sections.items() if isinstance(s, Missing)]
    return ["Not available now: " + ", ".join(gone) + "."] if gone else []


async def city_now(services: Services, *, borough: str | None = None) -> SemanticAnswer:
    """What is happening in NYC (or one borough) right now, one section per domain."""
    boro = normalize_borough(borough)
    now = now_utc()
    feeds = [
        FeedName.WEATHER,
        FeedName.MTA_SUBWAY,
        FeedName.MTA_SUBWAY_ALERTS,
        FeedName.LIRR,
        FeedName.METRO_NORTH,
        FeedName.COMMUTER_RAIL_ALERTS,
        FeedName.NYC_FERRY,
        FeedName.MTA_BUS,
        FeedName.CITIBIKE,
        FeedName.NYC_311,
        FeedName.COLLISIONS,
        FeedName.PERMITTED_EVENTS,
        FeedName.STREET_CLOSURES,
        FeedName.MTA_ELEVATOR_OUTAGES,
        FeedName.AIR_QUALITY,
        FeedName.NY511_EVENTS,
    ]
    if boro is not None:
        feeds.append(FeedName.BOUNDARIES)
    envs = await _fetch_all(services, feeds)
    ctx = _Ctx(now=now, borough=boro)
    if boro is not None:
        b_env = envs.get(FeedName.BOUNDARIES)
        ctx.boundaries_env = b_env
        if b_env is not None and b_env.status != "error":
            ctx.index = _borough_index(b_env)

    builders: dict[
        str, Callable[[_Ctx, dict[FeedName, Envelope[Any] | None]], Section | Missing]
    ] = {
        "weather": _weather,
        "subway": _subway,
        "rail": _rail,
        "ferry": _ferry,
        "bus": _bus,
        "citibike": _citibike,
        "nyc311": _nyc311,
        "collisions": _collisions,
        "events": _events,
        "closures": _closures,
        "elevators": _elevators,
        "air": _air,
        "traffic_511": _traffic,
    }
    sections = {name: fn(ctx, envs) for name, fn in builders.items()}
    summary = [_CITY_NOW_LINES[k](s.data) for k, s in sections.items() if isinstance(s, Section)]
    summary += _unavailable_line(sections)
    counts = {k: _CITY_NOW_COUNT[k](s.data) for k, s in sections.items() if isinstance(s, Section)}
    return build_answer(
        "city_now",
        sections,
        scope={"city": "nyc", "borough": boro},
        summary=summary,
        counts=counts,
        asked_at=now,
    )


# ---------------------------------------------------------------------------
# near_me
# ---------------------------------------------------------------------------


def _validate_point(lat: float, lon: float, radius_m: float) -> None:
    if not (math.isfinite(lat) and math.isfinite(lon) and math.isfinite(radius_m)):
        raise ValueError("lat, lon and radius_m must be finite numbers")
    if not in_nyc_bbox(lat, lon, pad_deg=0.0):
        raise ValueError(
            f"lat/lon ({lat}, {lon}) is outside the NYC bounding box "
            "(lat 40.4774..40.9176, lon -74.2591..-73.7004)"
        )
    if not (MIN_RADIUS_M <= radius_m <= MAX_RADIUS_M):
        raise ValueError(
            f"radius_m must be between {_fmt(MIN_RADIUS_M)} and {_fmt(MAX_RADIUS_M)} metres, "
            f"got {radius_m}"
        )


def _prov_missing(feed: str, provs: list[Provenance], where: str) -> Missing:
    """Missing for a locate_point that found nothing: boundaries down, absent, or point outside."""
    if not provs:
        return Missing(
            feed=feed,
            reason="not_configured",
            message=f"{feed} is not registered in this deployment",
        )
    p = provs[0]
    if p.status in ("error", "not_configured"):
        kind = (p.error or "internal").split(":", 1)[0]
        reason: Any = (
            kind
            if kind
            in {
                "not_configured",
                "upstream_http",
                "upstream_timeout",
                "upstream_parse",
                "rate_limited",
                "not_found",
            }
            else "internal"
        )
        return Missing(
            feed=feed, reason=reason, message=p.error or "feed unavailable", provenance=p
        )
    return Missing(
        feed=feed,
        reason="no_coverage",
        message=f"{where} is not inside any borough or NTA polygon",
        provenance=p,
    )


def _arrival_items(arrivals: list[Any], limit: int = 3) -> list[dict[str, Any]]:
    return [
        {"route": a.route_id, "direction": a.direction, "eta_s": round(a.eta_s)}
        for a in arrivals[:limit]
    ]


def _near_subway(
    ctx: _Ctx, q: GeoQuery, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        stops_env: Envelope[SubwayStop] = u[FeedName.MTA_SUBWAY_STOPS]
        stations_all = filter_nearby(places.collapse_stations(list(stops_env.records)), q)
        shown = stations_all[:TOP_N]
        notes: list[str] = []
        by_station: dict[str, list[Any]] = {}
        have_arrivals = FeedName.MTA_SUBWAY in u
        if have_arrivals:
            arr = subway_arrivals(
                u[FeedName.MTA_SUBWAY], stops_env, query=q, limit=None, now=ctx.now
            )
            platform = {s.stop_id: places.station_key(s) for s in stops_env.records}
            for a in arr.records:
                by_station.setdefault(platform.get(a.stop_id, a.stop_id), []).append(a)
            notes.append("next_arrivals are predictions within the next 30 minutes, soonest first.")
        stations: list[dict[str, Any]] = []
        for s in shown:
            item: dict[str, Any] = {
                "station_id": s.stop_id,
                "name": s.name,
                "distance_m": s.distance_m,
                "routes": s.routes,
            }
            if have_arrivals:
                item["next_arrivals"] = _arrival_items(by_station.get(s.stop_id, []))
            stations.append(item)
        return {"stations_in_radius": len(stations_all), "stations": stations}, notes

    return _compose(
        {k: envs[k] for k in (FeedName.MTA_SUBWAY_STOPS, FeedName.MTA_SUBWAY)},
        build,
        ctx,
        required=(FeedName.MTA_SUBWAY_STOPS,),
    )


def _near_alerts(
    ctx: _Ctx, q: GeoQuery, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    keys = (FeedName.MTA_SUBWAY_ALERTS, FeedName.MTA_SUBWAY_STOPS)
    parts = {k: envs[k] for k in keys}
    if not all(_usable(e) for e in parts.values()):
        # Alerts are only meaningful for this point when both inputs are usable.
        bad = next(k for k, e in parts.items() if not _usable(e))
        return _missing(bad, parts[bad])

    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        hit = alerts_near(u[FeedName.MTA_SUBWAY_ALERTS], u[FeedName.MTA_SUBWAY_STOPS], q)
        active = [a for a in hit.records if _is_active(a, ctx.now)]
        return {
            "alerts_active": len(active),
            "alerts": [
                {"id": a.id, "header": a.header, "routes": a.routes, "effect": a.effect}
                for a in active[:TOP_N]
            ],
        }, ["Alerts matched to routes or stops served by stations within the radius."]

    return _compose(parts, build, ctx)


def _near_citibike(
    ctx: _Ctx, q: GeoQuery, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    env = envs[FeedName.CITIBIKE]
    if not _usable(env):
        return _missing(FeedName.CITIBIKE, env)
    assert env is not None
    hit = nearby(env.model_copy(update={"records": _installed(env.records)}), q)
    if not hit.records:
        return Missing(
            feed=FeedName.CITIBIKE.value,
            reason="no_coverage",
            message=f"no Citi Bike station within {_fmt(q.radius_m)} m",
            provenance=provenance_from_envelope(env),
        )

    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        recs: list[BikeStation] = hit.records
        return {
            "stations_in_radius": len(recs),
            "bikes_available": sum(s.bikes_available for s in recs),
            "docks_available": sum(s.docks_available for s in recs),
            "stations": [
                {
                    "name": s.name,
                    "distance_m": s.distance_m,
                    "bikes_available": s.bikes_available,
                    "ebikes_available": s.ebikes_available,
                    "docks_available": s.docks_available,
                    "is_renting": s.is_renting,
                    "is_returning": s.is_returning,
                }
                for s in recs[:TOP_N]
            ],
        }, ["Totals cover every installed station in the radius; `stations` lists the nearest."]

    return _compose({FeedName.CITIBIKE: env}, build, ctx)


def _near_cameras(
    ctx: _Ctx, q: GeoQuery, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    env = envs[FeedName.DOT_CAMERAS]
    if not _usable(env):
        return _missing(FeedName.DOT_CAMERAS, env)
    assert env is not None
    hit = nearby(env, q)
    if not hit.records:
        return Missing(
            feed=FeedName.DOT_CAMERAS.value,
            reason="no_coverage",
            message=f"no DOT camera within {_fmt(q.radius_m)} m",
            provenance=provenance_from_envelope(env),
        )

    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        return {
            "cameras_in_radius": len(hit.records),
            "cameras_online": sum(1 for c in hit.records if c.is_online),
            "cameras": [
                {
                    "camera_id": c.id,
                    "name": c.name,
                    "distance_m": c.distance_m,
                    "is_online": c.is_online,
                }
                for c in hit.records[:TOP_N]
            ],
        }, ["Use get_camera_frame with a camera_id to look; frames are never stored."]

    return _compose({FeedName.DOT_CAMERAS: env}, build, ctx)


def _near_311(
    ctx: _Ctx, q: GeoQuery, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        env = u[FeedName.NYC_311]
        recs: list[ServiceRequest] = env.records
        newest = max((r.created_at for r in recs), default=None)
        lag_h, basis, _ = _lag(env, newest, ctx.now)
        placed = [r for r in recs if r.lat is not None and r.lon is not None]
        within = (
            filter_nearby(
                [
                    r
                    for r in placed
                    if newest is not None and r.created_at > newest - timedelta(hours=24)
                ],
                q,
            )
            if newest is not None
            else []
        )
        types = Counter(r.complaint_type for r in within)
        return {
            "requests_24h": len(within),
            "lag_hours": lag_h,
            "lag_basis": basis,
            "top_complaint_types": [{"complaint_type": t, "count": n} for t, n in _top(types)],
            "nearest": [
                {
                    "complaint_type": r.complaint_type,
                    "descriptor": r.descriptor,
                    "created_at": _iso(r.created_at),
                    "distance_m": r.distance_m,
                }
                for r in within[:TOP_N]
            ],
        }, [
            _lag_note("nyc311.requests"),
            "Window is the newest 24 h of published data; requests without coordinates "
            f"({len(recs) - len(placed)} of {len(recs)} fetched) cannot be placed.",
        ]

    return _compose({FeedName.NYC_311: envs[FeedName.NYC_311]}, build, ctx)


NEAR_COLLISION_DAYS = 7


def _near_collisions(
    ctx: _Ctx, q: GeoQuery, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        recs = u[FeedName.COLLISIONS].records
        if not recs:
            raise _Empty("collisions feed returned no records")
        newest = max(r.crashed_at for r in recs)
        cutoff = newest - timedelta(days=NEAR_COLLISION_DAYS)
        within = filter_nearby([r for r in recs if r.crashed_at > cutoff], q)
        return {
            "window_days": NEAR_COLLISION_DAYS,
            "newest_crash_at": _iso(newest),
            "crashes": len(within),
            "injured": sum(r.persons_injured for r in within),
            "killed": sum(r.persons_killed for r in within),
            "nearest": [
                {
                    "crashed_at": _iso(r.crashed_at),
                    "on_street": r.on_street,
                    "cross_street": r.cross_street,
                    "persons_injured": r.persons_injured,
                    "persons_killed": r.persons_killed,
                    "distance_m": r.distance_m,
                }
                for r in within[:TOP_N]
            ],
        }, [
            _lag_note("collisions.crashes"),
            f"Window is the {NEAR_COLLISION_DAYS} days ending at the newest published crash.",
        ]

    return _compose({FeedName.COLLISIONS: envs[FeedName.COLLISIONS]}, build, ctx)


def _near_events(
    ctx: _Ctx, q: GeoQuery, borough: str | None, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    env = envs[FeedName.PERMITTED_EVENTS]
    if _usable(env) and borough is None:
        assert env is not None
        located = [e for e in env.records if e.lat is not None and e.lon is not None]
        if not located:
            return Missing(
                feed=FeedName.PERMITTED_EVENTS.value,
                reason="place_not_resolved",
                message=(
                    "permitted events carry only a borough and a free-text location, and the "
                    "point's borough is unknown (boundaries unavailable or point outside every "
                    "polygon), so none can be matched"
                ),
                provenance=provenance_from_envelope(env),
            )

    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        kept: list[PermittedEvent] = []
        for e in _occurrences(u[FeedName.PERMITTED_EVENTS].records):
            if e.lat is not None and e.lon is not None:
                if haversine_m(q.lat, q.lon, e.lat, e.lon) <= q.radius_m:
                    kept.append(e)
            elif borough is not None and _boro(e.borough) == borough:
                kept.append(e)
        in_progress, later, _ = _events_now(kept, ctx)
        return {
            "borough": borough,
            "in_progress_count": len(in_progress),
            "later_today_count": len(later),
            "in_progress": [_event_item(e) for e in in_progress[:TOP_N]],
            "later_today": [_event_item(e) for e in later[:TOP_N]],
        }, [
            "Permitted events have no coordinates upstream: unlocated events are matched at "
            "borough level, not by distance, so some may be far from the point."
        ]

    return _compose({FeedName.PERMITTED_EVENTS: env}, build, ctx)


def _near_closures(
    ctx: _Ctx, q: GeoQuery, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        within = filter_nearby(u[FeedName.STREET_CLOSURES].records, q)
        active = [c for c in within if _closure_in_effect(c, ctx.today)]
        return {
            "in_effect_today": len(active),
            "nearest": [
                {
                    "on_street": c.on_street,
                    "from_street": c.from_street,
                    "to_street": c.to_street,
                    "purpose": c.purpose,
                    "work_ends": _iso(c.work_ends),
                    "distance_m": c.distance_m,
                }
                for c in active[:ITEM_CAP]
            ],
        }, ["Distance is to a representative point on each closed block."]

    return _compose({FeedName.STREET_CLOSURES: envs[FeedName.STREET_CLOSURES]}, build, ctx)


def _near_elevators(
    ctx: _Ctx, q: GeoQuery, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    keys = (FeedName.MTA_ELEVATOR_OUTAGES, FeedName.MTA_SUBWAY_STOPS)

    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        outages = [o for o in u[FeedName.MTA_ELEVATOR_OUTAGES].records if not o.is_upcoming]
        by_id = {o.equipment_id: o for o in filter_nearby(outages, q)}
        notes = ["Outages with coordinates are matched by distance."]
        if FeedName.MTA_SUBWAY_STOPS in u:
            names = {
                places.normalize(s.name)
                for s in filter_nearby(
                    places.collapse_stations(list(u[FeedName.MTA_SUBWAY_STOPS].records)), q
                )
            }
            for o in outages:
                if o.equipment_id not in by_id and places.normalize(o.station) in names:
                    by_id[o.equipment_id] = o
            notes.append("Outages without coordinates are matched by exact station name.")
        found = sorted(
            by_id.values(), key=lambda o: (o.distance_m is None, o.distance_m or 0, o.equipment_id)
        )
        return {
            "outages_nearby": len(found),
            "outages": [
                {
                    "station": o.station,
                    "equipment_type": o.equipment_type.value,
                    "serving": o.serving,
                    "is_ada": o.is_ada,
                    "estimated_return": _iso(o.estimated_return),
                    "distance_m": o.distance_m,
                }
                for o in found[:ITEM_CAP]
            ],
        }, notes

    return _compose(
        {k: envs[k] for k in keys}, build, ctx, required=(FeedName.MTA_ELEVATOR_OUTAGES,)
    )


def _place_section(match: Any, provs: list[Provenance]) -> Section | Missing:
    if match is None:
        return _prov_missing(FeedName.BOUNDARIES.value, provs, "the point")
    return Section(
        provenance=provs,
        data={
            "name": match.name,
            "borough": match.borough,
            "nta": match.nta,
            "nta_name": match.nta_name,
            "lat": match.lat,
            "lon": match.lon,
        },
    )


def _line_near_place(d: dict[str, Any]) -> str:
    where = d["nta_name"] or d["name"]
    boro = d["borough"]
    suffix = f", {boro.title()}" if boro and boro != where.upper() else ""
    return f"Place: {where}{suffix}."


def _line_near_subway(d: dict[str, Any]) -> str:
    line = f"Subway: {d['stations_in_radius']} stations within the radius"
    if d["stations"]:
        s0 = d["stations"][0]
        line += f"; nearest {s0['name']} ({_fmt(s0['distance_m'])} m)"
        nxt = s0.get("next_arrivals")
        if nxt:
            line += f", next: {nxt[0]['route']} in {nxt[0]['eta_s']} s"
    return line + "."


def _line_near_311(d: dict[str, Any]) -> str:
    lag = f"; data runs {_fmt(d['lag_hours'])} h behind" if d["lag_hours"] is not None else ""
    return f"311: {d['requests_24h']} requests nearby in the newest 24 h of published data{lag}."


_NEAR_LINES: dict[str, Callable[[dict[str, Any]], str]] = {
    "place": _line_near_place,
    "subway": _line_near_subway,
    "subway_alerts": lambda d: f"Subway alerts for nearby routes: {d['alerts_active']} active.",
    "citibike": lambda d: (
        f"Citi Bike: {d['bikes_available']} bikes and {d['docks_available']} docks across "
        f"{d['stations_in_radius']} stations."
    ),
    "cameras": lambda d: (
        f"Cameras: {d['cameras_in_radius']} DOT cameras in the radius, "
        f"{d['cameras_online']} online."
    ),
    "nyc311": _line_near_311,
    "collisions": lambda d: (
        f"Collisions: {d['crashes']} crashes, {d['injured']} injured, {d['killed']} killed "
        f"in the {d['window_days']} days to the newest published crash."
    ),
    "events": lambda d: (
        f"Events: {d['in_progress_count']} in progress, {d['later_today_count']} later today "
        "(borough level)."
    ),
    "closures": lambda d: (
        f"Closures: {d['in_effect_today']} street closure segments in effect nearby today."
    ),
    "elevators": lambda d: f"Elevators: {d['outages_nearby']} outages at nearby stations.",
}

_NEAR_COUNT: dict[str, Callable[[dict[str, Any]], int]] = {
    "subway": lambda d: d["stations_in_radius"],
    "subway_alerts": lambda d: d["alerts_active"],
    "citibike": lambda d: d["stations_in_radius"],
    "cameras": lambda d: d["cameras_in_radius"],
    "nyc311": lambda d: d["requests_24h"],
    "collisions": lambda d: d["crashes"],
    "events": lambda d: d["in_progress_count"],
    "closures": lambda d: d["in_effect_today"],
    "elevators": lambda d: d["outages_nearby"],
}


async def near_me(
    services: Services, *, lat: float, lon: float, radius_m: float = 800.0
) -> SemanticAnswer:
    """Everything live within radius of a point, nearest first per section."""
    _validate_point(lat, lon, radius_m)
    now = now_utc()
    q = GeoQuery(lat=lat, lon=lon, radius_m=radius_m)
    feeds = [
        FeedName.MTA_SUBWAY_STOPS,
        FeedName.MTA_SUBWAY,
        FeedName.MTA_SUBWAY_ALERTS,
        FeedName.CITIBIKE,
        FeedName.DOT_CAMERAS,
        FeedName.NYC_311,
        FeedName.COLLISIONS,
        FeedName.PERMITTED_EVENTS,
        FeedName.STREET_CLOSURES,
        FeedName.MTA_ELEVATOR_OUTAGES,
    ]
    (envs, (match, place_provs)) = await asyncio.gather(
        _fetch_all(services, feeds), places.locate_point(services, lat, lon)
    )
    ctx = _Ctx(now=now)
    borough = match.borough if match is not None else None
    sections: dict[str, Section | Missing] = {
        "place": _place_section(match, place_provs),
        "subway": _near_subway(ctx, q, envs),
        "subway_alerts": _near_alerts(ctx, q, envs),
        "citibike": _near_citibike(ctx, q, envs),
        "cameras": _near_cameras(ctx, q, envs),
        "nyc311": _near_311(ctx, q, envs),
        "collisions": _near_collisions(ctx, q, envs),
        "events": _near_events(ctx, q, borough, envs),
        "closures": _near_closures(ctx, q, envs),
        "elevators": _near_elevators(ctx, q, envs),
    }
    summary = [_NEAR_LINES[k](s.data) for k, s in sections.items() if isinstance(s, Section)]
    counts = {
        k: _NEAR_COUNT[k](s.data)
        for k, s in sections.items()
        if isinstance(s, Section) and k in _NEAR_COUNT
    }
    summary += _unavailable_line(sections)
    return build_answer(
        "near_me",
        sections,
        scope={"lat": lat, "lon": lon, "radius_m": radius_m, "borough": borough},
        summary=summary,
        counts=counts,
        asked_at=now,
    )


# ---------------------------------------------------------------------------
# what_changed
# ---------------------------------------------------------------------------


def _window(now: datetime, since: datetime | None, minutes: int) -> tuple[datetime, datetime]:
    if since is not None:
        if since.tzinfo is None:
            raise ValueError("since must be timezone-aware (include a UTC offset)")
        start = since.astimezone(UTC)
    else:
        if minutes < 1:
            raise ValueError(f"minutes must be >= 1, got {minutes}")
        start = now - timedelta(minutes=minutes)
    if start > now:
        raise ValueError("since is in the future")
    if now - start > MAX_WINDOW:
        raise ValueError("the window is capped at 7 days; use a later `since` or fewer `minutes`")
    return start, now


def _in(dt: datetime | None, start: datetime, end: datetime) -> bool:
    return dt is not None and start <= dt <= end


def _alerts_started(alerts: Iterable[Any], start: datetime, end: datetime) -> tuple[list[Any], int]:
    started = [a for a in alerts if _in(a.active_from, start, end)]
    undated = sum(1 for a in alerts if a.active_from is None)
    started.sort(key=lambda a: (a.active_from, a.id))
    return started, undated


def _alert_item(a: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": a.id,
        "header": a.header,
        "routes": a.routes,
        "effect": a.effect,
        "started_at": _iso(a.active_from),
    }
    if hasattr(a, "agency"):
        item["agency"] = a.agency.value
    return item


def _changed_alerts(
    feed: FeedName,
    label: str,
    ctx: _Ctx,
    start: datetime,
    envs: dict[FeedName, Envelope[Any] | None],
) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        recs = u[feed].records
        started, undated = _alerts_started(recs, start, ctx.now)
        notes = [f"{label} alerts have no coordinates or borough; not filtered by borough."]
        if undated:
            notes.append(
                f"{undated} active alerts have no start time and cannot be placed in the window."
            )
        return {
            "started_count": len(started),
            "started": [_alert_item(a) for a in started[-ITEM_CAP:]],
        }, notes if ctx.borough else notes[1:]

    return _compose({feed: envs[feed]}, build, ctx)


def _changed_311(
    ctx: _Ctx, start: datetime, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        env = u[FeedName.NYC_311]
        recs: list[ServiceRequest] = env.records
        newest = max((r.created_at for r in recs), default=None)
        lag_h, basis, _ = _lag(env, newest, ctx.now)
        rows = ctx.by_tag(
            [r for r in recs if _in(r.created_at, start, ctx.now)], lambda r: r.borough
        )
        types = Counter(r.complaint_type for r in rows)
        notes = [_lag_note("nyc311.requests")]
        if lag_h is not None:
            notes.append(
                f"Published data runs {_fmt(lag_h)} h behind ({basis}); a short window is often "
                "empty because of publish lag, not because nothing happened."
            )
        return {
            "created_count": len(rows),
            "lag_hours": lag_h,
            "lag_basis": basis,
            "top_complaint_types": [{"complaint_type": t, "count": n} for t, n in _top(types)],
        }, notes

    return _compose({FeedName.NYC_311: envs[FeedName.NYC_311]}, build, ctx)


def _changed_collisions(
    ctx: _Ctx, start: datetime, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        recs = u[FeedName.COLLISIONS].records
        newest = max((r.crashed_at for r in recs), default=None)
        lag_h = (
            round(max((ctx.now - newest).total_seconds(), 0.0) / 3600, 1)
            if newest is not None
            else None
        )
        rows = ctx.by_tag(
            [r for r in recs if _in(r.crashed_at, start, ctx.now)], lambda r: r.borough
        )
        notes = [_lag_note("collisions.crashes")]
        if lag_h is not None:
            notes.append(
                f"Newest published crash is {_fmt(lag_h)} h old; a short window is often empty "
                "because of publish lag, not because nothing happened."
            )
        return {
            "crashes": len(rows),
            "injured": sum(r.persons_injured for r in rows),
            "killed": sum(r.persons_killed for r in rows),
            "lag_hours": lag_h,
        }, notes

    return _compose({FeedName.COLLISIONS: envs[FeedName.COLLISIONS]}, build, ctx)


def _changed_events(
    ctx: _Ctx, start: datetime, envs: dict[FeedName, Envelope[Any] | None]
) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        recs = _occurrences(ctx.by_tag(u[FeedName.PERMITTED_EVENTS].records, lambda e: e.borough))
        starting = sorted(
            (e for e in recs if _in(e.starts_at, start, ctx.now)), key=lambda e: e.starts_at
        )
        ending = sorted(
            (e for e in recs if _in(e.ends_at, start, ctx.now)),
            key=lambda e: e.ends_at or e.starts_at,
        )
        return {
            "started_count": len(starting),
            "ended_count": len(ending),
            "started": [_event_item(e) for e in starting[-ITEM_CAP:]],
            "ended": [_event_item(e) for e in ending[-ITEM_CAP:]],
        }, ["Permitted events are keyed on (event_id, starts_at)."]

    return _compose({FeedName.PERMITTED_EVENTS: envs[FeedName.PERMITTED_EVENTS]}, build, ctx)


def _changed_closures(ctx: _Ctx, envs: dict[FeedName, Envelope[Any] | None]) -> Section | Missing:
    def build(u: dict[FeedName, Envelope[Any]]) -> tuple[dict[str, Any], list[str]]:
        recs = ctx.by_tag(u[FeedName.STREET_CLOSURES].records, lambda c: c.borough)
        today = [
            c
            for c in recs
            if c.work_starts is not None and c.work_starts.astimezone(NYC_TZ).date() == ctx.today
        ]
        return {
            "starting_today": len(today),
            "items": [
                {
                    "on_street": c.on_street,
                    "from_street": c.from_street,
                    "to_street": c.to_street,
                    "purpose": c.purpose,
                    "work_starts": _iso(c.work_starts),
                }
                for c in today[:ITEM_CAP]
            ],
        }, [
            "Closure start dates are day-granular: this is closures starting today, not in the window."
        ]

    return _compose({FeedName.STREET_CLOSURES: envs[FeedName.STREET_CLOSURES]}, build, ctx)


def _db_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return None


def _changed_log(services: Services, ctx: _Ctx, start: datetime) -> Section | Missing:
    table = "city_events_log"
    feed = f"warehouse:{table}"
    why = (
        "no appear/clear history yet: the Phase 4 collectors populate city_events_log, "
        "and until they run there is nothing to diff"
    )
    if services.store is None:
        return Missing(feed=feed, reason="no_store", message=f"warehouse unavailable; {why}")
    store = services.store
    try:
        total, newest, oldest = store.execute(
            f"SELECT count(*), max(last_seen), min(first_seen) FROM {table}"
        )[0]
        if not total:
            return Missing(
                feed=feed,
                reason="insufficient_history",
                message=why,
                provenance=provenance_from_table(table, rows=0, newest=None),
            )
        flt = " AND upper(coalesce(borough, '')) = ?" if ctx.borough else ""
        extra = [ctx.borough] if ctx.borough else []
        win = [start, ctx.now]
        appear_where = f"first_seen >= ? AND first_seen <= ?{flt}"
        clear_where = f"cleared_at >= ? AND cleared_at <= ?{flt}"
        n_appear = store.execute(
            f"SELECT count(*) FROM {table} WHERE {appear_where}", [*win, *extra]
        )[0][0]
        n_clear = store.execute(
            f"SELECT count(*) FROM {table} WHERE {clear_where}", [*win, *extra]
        )[0][0]
        cols = "source_feed, item_id, title, category, severity, borough"
        appeared = store.execute(
            f"SELECT {cols}, first_seen FROM {table} WHERE {appear_where} "
            f"ORDER BY first_seen DESC, source_feed, item_id LIMIT {ITEM_CAP}",
            [*win, *extra],
        )
        cleared = store.execute(
            f"SELECT {cols}, cleared_at FROM {table} WHERE {clear_where} "
            f"ORDER BY cleared_at DESC, source_feed, item_id LIMIT {ITEM_CAP}",
            [*win, *extra],
        )
        by_source = store.execute(
            f"SELECT source_feed, count(*) FROM {table} WHERE {appear_where} "
            "GROUP BY source_feed ORDER BY count(*) DESC, source_feed",
            [*win, *extra],
        )
    except Exception as exc:  # read-only store problems must degrade, not crash the answer
        return Missing(
            feed=feed,
            reason="internal",
            message=f"could not read {table}: {exc}",
            provenance=provenance_from_table(table, rows=0, newest=None, error=str(exc)),
        )

    def item(row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "source_feed": row[0],
            "item_id": row[1],
            "title": row[2],
            "category": row[3],
            "severity": row[4],
            "borough": row[5],
            "at": _iso(_db_dt(row[6])),
        }

    log_start = _db_dt(oldest)
    notes = ["Rows come from the collectors' city_events_log (first_seen / cleared_at)."]
    if log_start is not None and log_start > start:
        notes.append(
            f"The log only starts at {_iso(log_start)}, after the window start; earlier changes "
            "are not recorded."
        )
    return Section(
        provenance=[provenance_from_table(table, rows=int(total), newest=_db_dt(newest))],
        data={
            "log_starts_at": _iso(log_start),
            "appeared_count": int(n_appear),
            "cleared_count": int(n_clear),
            "appeared_by_source": [{"source_feed": r[0], "count": int(r[1])} for r in by_source],
            "appeared": [item(r) for r in appeared],
            "cleared": [item(r) for r in cleared],
        },
        notes=notes,
    )


def _lag_suffix(d: dict[str, Any], text: str) -> str:
    return f" ({text.format(_fmt(d['lag_hours']))})" if d["lag_hours"] is not None else ""


_CHANGED_LINES: dict[str, Callable[[dict[str, Any]], str]] = {
    "subway_alerts": lambda d: f"Subway alerts started in the window: {d['started_count']}.",
    "rail_alerts": lambda d: f"Commuter-rail alerts started in the window: {d['started_count']}.",
    "nyc311": lambda d: (
        f"311: {d['created_count']} requests created in the window"
        + _lag_suffix(d, "data runs {} h behind")
        + "."
    ),
    "collisions": lambda d: (
        f"Collisions: {d['crashes']} crashes, {d['injured']} injured, {d['killed']} killed "
        "in the window" + _lag_suffix(d, "newest crash is {} h old") + "."
    ),
    "events": lambda d: (
        f"Events: {d['started_count']} started and {d['ended_count']} ended in the window."
    ),
    "closures": lambda d: f"Closures: {d['starting_today']} street closure segments start today.",
    "history": lambda d: (
        f"Event log: {d['appeared_count']} appeared and {d['cleared_count']} cleared in the window."
    ),
}


def _changed_count(key: str, d: dict[str, Any]) -> int:
    return {
        "subway_alerts": lambda: d["started_count"],
        "rail_alerts": lambda: d["started_count"],
        "nyc311": lambda: d["created_count"],
        "collisions": lambda: d["crashes"],
        "events": lambda: d["started_count"] + d["ended_count"],
        "closures": lambda: d["starting_today"],
        "history": lambda: d["appeared_count"] + d["cleared_count"],
    }[key]()


async def what_changed(
    services: Services,
    *,
    since: datetime | None = None,
    minutes: int = 60,
    borough: str | None = None,
) -> SemanticAnswer:
    """What appeared, started or cleared since `since` (default now - minutes)."""
    boro = normalize_borough(borough)
    now = now_utc()
    start, end = _window(now, since, minutes)
    feeds = [
        FeedName.MTA_SUBWAY_ALERTS,
        FeedName.COMMUTER_RAIL_ALERTS,
        FeedName.NYC_311,
        FeedName.COLLISIONS,
        FeedName.PERMITTED_EVENTS,
        FeedName.STREET_CLOSURES,
    ]
    envs = await _fetch_all(services, feeds)
    ctx = _Ctx(now=now, borough=boro)
    sections: dict[str, Section | Missing] = {
        "subway_alerts": _changed_alerts(FeedName.MTA_SUBWAY_ALERTS, "Subway", ctx, start, envs),
        "rail_alerts": _changed_alerts(
            FeedName.COMMUTER_RAIL_ALERTS, "Commuter-rail", ctx, start, envs
        ),
        "nyc311": _changed_311(ctx, start, envs),
        "collisions": _changed_collisions(ctx, start, envs),
        "events": _changed_events(ctx, start, envs),
        "closures": _changed_closures(ctx, envs),
        "history": _changed_log(services, ctx, start),
    }
    summary: list[str] = []
    counts: dict[str, int] = {}
    for key, sec in sections.items():
        if isinstance(sec, Section):
            summary.append(_CHANGED_LINES[key](sec.data))
            counts[key] = _changed_count(key, sec.data)
    summary += _unavailable_line(sections)
    return build_answer(
        "what_changed",
        sections,
        scope={
            "since": _iso(start),
            "until": _iso(end),
            "minutes": int((end - start).total_seconds() // 60),
            "borough": boro,
        },
        summary=summary,
        counts=counts,
        asked_at=now,
    )
