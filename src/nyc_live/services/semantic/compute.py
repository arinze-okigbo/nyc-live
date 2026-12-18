"""Live metric computation (lane C). Shared by is_it_unusual (now) and Phase 4 collectors.

Conventions
-----------
* Hourly samples: `ts` is the current UTC hour start. Daily samples: `ts` is the start of
  an America/New_York calendar day, as UTC.
* Daily 311 / collisions: only the newest COMPLETE published day. A day is complete when
  the snapshot provably covers all of it: the oldest record is earlier than the day's
  start (nothing before it was cut off by the row cap or window) and the newest record is
  at or after the day's end (the upstream has published past it).
* Every `Missing` this module returns has a message of the form `"<metric>: <detail>"`
  so callers can tell which metric it belongs to (see `missing_metric`).
"""

from __future__ import annotations

import asyncio
import logging
import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

from nyc_live.contracts import (
    Boundary,
    BoundaryKind,
    Collision,
    Envelope,
    FeedName,
    TransitAgency,
    TransitTrip,
    now_utc,
)
from nyc_live.feeds.boundaries import polygon_contains
from nyc_live.services.density import density_now
from nyc_live.services.registry import Services
from nyc_live.services.semantic.metrics import (
    BOROUGHS,
    METRICS,
    MetricDef,
    MetricSample,
    ScopeType,
    get_metric,
)
from nyc_live.services.semantic.types import (
    Missing,
    Provenance,
    missing_from_envelope,
    provenance_from_envelope,
)

log = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")

_RAIL_AGENCY_FEEDS: dict[str, FeedName] = {
    TransitAgency.LIRR.value: FeedName.LIRR,
    TransitAgency.METRO_NORTH.value: FeedName.METRO_NORTH,
}
_MIN_DENSITY_WINDOW = timedelta(minutes=5)


def missing_metric(m: Missing) -> str | None:
    """The metric a `Missing` produced by this module belongs to (None if unprefixed)."""
    head, sep, _ = m.message.partition(": ")
    return head if sep and head in {d.name for d in METRICS} else None


def hour_floor(t: datetime) -> datetime:
    return t.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def ny_day_start(d: date) -> datetime:
    """Start of the America/New_York calendar day `d`, as aware UTC."""
    return datetime(d.year, d.month, d.day, tzinfo=NY).astimezone(UTC)


def _borough(value: str | None) -> str | None:
    if value is None:
        return None
    up = value.strip().upper()
    return up if up in BOROUGHS else None


# ---------------------------------------------------------------------------
# borough lookup for point-located records (Citi Bike stations)
# ---------------------------------------------------------------------------

_BOROUGH_CACHE: dict[tuple[float, float], str | None] = {}
"""Point -> borough. Boundaries change on redistricting only; stations rarely move."""


def _assign_boroughs(
    points: Iterable[tuple[float, float]], boundaries: Sequence[Boundary]
) -> dict[tuple[float, float], str | None]:
    """Pure CPU work (run in a thread). Per-polygon bbox prefilter, then even-odd ray cast."""
    index: list[tuple[str, tuple[float, float, float, float], Any]] = []
    for b in boundaries:
        if b.kind is not BoundaryKind.BOROUGH:
            continue
        name = _borough(b.name)
        if name is None:
            continue
        for poly in b.polygons:
            ring = poly[0]
            lats = [p[0] for p in ring]
            lons = [p[1] for p in ring]
            index.append((name, (min(lats), min(lons), max(lats), max(lons)), poly))
    out: dict[tuple[float, float], str | None] = {}
    for lat, lon in points:
        key = (round(lat, 5), round(lon, 5))
        if key in _BOROUGH_CACHE:
            out[(lat, lon)] = _BOROUGH_CACHE[key]
            continue
        found: str | None = None
        for name, (a, b_, c, d), poly in index:
            if a <= lat <= c and b_ <= lon <= d and polygon_contains(poly, lat, lon):
                found = name
                break
        _BOROUGH_CACHE[key] = found
        out[(lat, lon)] = found
    return out


_NTA_CACHE: dict[tuple[float, float], tuple[str, str | None] | None] = {}
"""Point -> (NTA 2020 code, borough). Cameras do not move."""


def _assign_ntas(
    points: Iterable[tuple[float, float]], boundaries: Sequence[Boundary]
) -> dict[tuple[float, float], tuple[str, str | None] | None]:
    """Like `_assign_boroughs`, for NTA polygons: point -> (NTA code, borough) or None."""
    index: list[tuple[tuple[str, str | None], tuple[float, float, float, float], Any]] = []
    for b in boundaries:
        if b.kind is not BoundaryKind.NTA:
            continue
        tag = (b.id, _borough(b.borough) if b.borough else None)
        for poly in b.polygons:
            ring = poly[0]
            lats = [p[0] for p in ring]
            lons = [p[1] for p in ring]
            index.append((tag, (min(lats), min(lons), max(lats), max(lons)), poly))
    out: dict[tuple[float, float], tuple[str, str | None] | None] = {}
    for lat, lon in points:
        key = (round(lat, 5), round(lon, 5))
        if key in _NTA_CACHE:
            out[(lat, lon)] = _NTA_CACHE[key]
            continue
        found: tuple[str, str | None] | None = None
        for tag, (a, b_, c, d), poly in index:
            if a <= lat <= c and b_ <= lon <= d and polygon_contains(poly, lat, lon):
                found = tag
                break
        _NTA_CACHE[key] = found
        out[(lat, lon)] = found
    return out


# ---------------------------------------------------------------------------
# context
# ---------------------------------------------------------------------------


@dataclass
class _Ctx:
    services: Services
    now: datetime
    collector: str
    envs: dict[FeedName, Envelope[Any]] = field(default_factory=dict)
    absent: set[FeedName] = field(default_factory=set)
    samples: list[MetricSample] = field(default_factory=list)
    missing: list[Missing] = field(default_factory=list)

    @property
    def hour(self) -> datetime:
        return hour_floor(self.now)

    @property
    def today(self) -> datetime:
        return ny_day_start(self.now.astimezone(NY).date())

    def env(self, feed: FeedName, metric: str) -> Envelope[Any] | None:
        """The feed's envelope, or None after recording why this metric cannot be computed."""
        if feed in self.absent:
            self.missing.append(
                Missing(
                    feed=feed.value,
                    reason="not_configured",
                    message=f"{metric}: feed {feed.value} is not registered in this process",
                )
            )
            return None
        env = self.envs[feed]
        if env.status == "error":
            assert env.error is not None
            self.missing.append(
                missing_from_envelope(env, message=f"{metric}: {env.error.message}")
            )
            return None
        return env

    def add(  # noqa: PLR0917
        self,
        d: MetricDef,
        scope_type: ScopeType,
        scope_id: str,
        ts: datetime,
        value: float,
        n: int,
        *,
        source_feed: FeedName | None = None,
        borough: str | None = None,
        nta: str | None = None,
    ) -> None:
        self.samples.append(
            MetricSample(
                metric=d.name,
                scope_type=scope_type,
                scope_id=scope_id,
                ts=ts,
                value=float(value),
                n=int(n),
                borough=borough,
                nta=nta,
                source_feed=(source_feed or d.source_feed).value,
                collector=self.collector,
            )
        )

    def add_city(
        self, d: MetricDef, ts: datetime, value: float, n: int, feed: FeedName | None = None
    ) -> None:
        self.add(d, "city", "nyc", ts, value, n, source_feed=feed)


def _active(start: datetime | None, end: datetime | None, now: datetime) -> bool:
    return (start is None or start <= now) and (end is None or now <= end)


# ---------------------------------------------------------------------------
# per-metric computations
# ---------------------------------------------------------------------------


def _subway_trains(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.MTA_SUBWAY, d.name)
    if env is None:
        return
    by_route: dict[str, set[str]] = defaultdict(set)
    allt: set[str] = set()
    for t in env.records:
        if not t.stop_times:
            continue
        by_route[t.route_id].add(t.trip_id)
        allt.add(t.trip_id)
    c.add_city(d, c.hour, len(allt), len(allt))
    for route, ids in sorted(by_route.items()):
        c.add(d, "route", route, c.hour, len(ids), len(ids))


def _subway_alerts(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.MTA_SUBWAY_ALERTS, d.name)
    if env is None:
        return
    active = [a for a in env.records if _active(a.active_from, a.active_until, c.now)]
    c.add_city(d, c.hour, len(active), len(active))
    by_route: dict[str, set[str]] = defaultdict(set)
    for a in active:
        for r in a.routes:
            by_route[r].add(a.id)
    for route, ids in sorted(by_route.items()):
        c.add(d, "route", route, c.hour, len(ids), len(ids))


def route_gaps(trips: Iterable[Any]) -> dict[str, list[float]]:
    """Per route, gaps (s) between consecutive predicted arrivals at one stop and direction.

    One prediction per (trip, stop) (the earliest). Stops with fewer than 2 predicted
    arrivals contribute nothing.
    """
    arrivals: dict[tuple[str, str, str | None], dict[str, datetime]] = defaultdict(dict)
    for t in trips:
        for st in t.stop_times:
            when = st.arrival or st.departure
            if when is None:
                continue
            slot = arrivals[(t.route_id, st.stop_id, t.direction)]
            prev = slot.get(t.trip_id)
            if prev is None or when < prev:
                slot[t.trip_id] = when
    gaps: dict[str, list[float]] = defaultdict(list)
    for (route, _stop, _dir), by_trip in arrivals.items():
        times = sorted(by_trip.values())
        if len(times) < 2:
            continue
        gaps[route].extend((b - a).total_seconds() for a, b in pairwise(times))
    return gaps


def _subway_headway(which: str) -> Callable[[_Ctx, MetricDef], None]:
    def run(c: _Ctx, d: MetricDef) -> None:
        env = c.env(FeedName.MTA_SUBWAY, d.name)
        if env is None:
            return
        for route, gaps in sorted(route_gaps(env.records).items()):
            v = statistics.median(gaps) if which == "median" else max(gaps)
            c.add(d, "route", route, c.hour, v, len(gaps))

    return run


def _rail_trips(c: _Ctx, d: MetricDef) -> None:
    for agency, feed in _RAIL_AGENCY_FEEDS.items():
        env = c.env(feed, d.name)
        if env is None:
            continue
        trips = [t for t in env.records if isinstance(t, TransitTrip) and t.agency.value == agency]
        c.add(d, "agency", agency, c.hour, len(trips), len(trips), source_feed=feed)


def _rail_delay(c: _Ctx, d: MetricDef) -> None:
    for agency, feed in _RAIL_AGENCY_FEEDS.items():
        env = c.env(feed, d.name)
        if env is None:
            continue
        delays: list[float] = []
        for t in env.records:
            if t.agency.value != agency:
                continue
            # one published delay per trip: its first stop update that carries one
            first = next((s.delay_s for s in t.stop_times if s.delay_s is not None), None)
            if first is not None:
                delays.append(float(first))
        if delays:
            c.add(
                d,
                "agency",
                agency,
                c.hour,
                statistics.median(delays),
                len(delays),
                source_feed=feed,
            )


def _rail_alerts(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.COMMUTER_RAIL_ALERTS, d.name)
    if env is None:
        return
    for agency in _RAIL_AGENCY_FEEDS:
        ids = {
            a.id
            for a in env.records
            if a.agency.value == agency and _active(a.active_from, a.active_until, c.now)
        }
        c.add(d, "agency", agency, c.hour, len(ids), len(ids))


def _ferry(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.NYC_FERRY, d.name)
    if env is None:
        return
    c.add_city(d, c.hour, len(env.records), len(env.records))


def _newest_complete_day(times: list[datetime]) -> tuple[date, datetime, datetime] | None:
    """(local day, start, end) of the newest day the span of `times` provably covers."""
    if not times:
        return None
    oldest, newest = min(times), max(times)
    day = newest.astimezone(NY).date() - timedelta(days=1)
    start = ny_day_start(day)
    end = ny_day_start(day + timedelta(days=1))
    if oldest < start and end <= newest:
        return day, start, end
    return None


def _incomplete(c: _Ctx, d: MetricDef, feed: FeedName, times: list[datetime]) -> Missing:
    span = f"{min(times).isoformat()} to {max(times).isoformat()}" if times else "no records"
    return Missing(
        feed=feed.value,
        reason="insufficient_history",
        message=(
            f"{d.name}: the snapshot ({span}) does not cover any whole America/New_York day, "
            "so no daily value is emitted rather than a partial count"
        ),
    )


def _311(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.NYC_311, d.name)
    if env is None:
        return
    times = [r.created_at for r in env.records]
    found = _newest_complete_day(times)
    if found is None:
        c.missing.append(_incomplete(c, d, FeedName.NYC_311, times))
        return
    _day, start, end = found
    rows = [r for r in env.records if start <= r.created_at < end]
    c.add_city(d, start, len(rows), len(rows))
    by_b: dict[str, int] = defaultdict(int)
    by_bc: dict[tuple[str, str], int] = defaultdict(int)
    for r in rows:
        b = _borough(r.borough)
        if b is None:
            continue
        by_b[b] += 1
        by_bc[(b, r.complaint_type)] += 1
    for b in BOROUGHS:  # a complete day with no rows for a borough is a real zero
        c.add(d, "borough", b, start, by_b.get(b, 0), by_b.get(b, 0), borough=b)
    for (b, cat), n in sorted(by_bc.items()):
        c.add(d, "borough_category", f"{b}|{cat}", start, n, n, borough=b)


def _collisions(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.COLLISIONS, d.name)
    if env is None:
        return
    records: list[Collision] = env.records
    times = [r.crashed_at for r in records]
    found = _newest_complete_day(times)
    if found is None:
        c.missing.append(_incomplete(c, d, FeedName.COLLISIONS, times))
        return
    _day, start, end = found
    rows = [r for r in records if start <= r.crashed_at < end]

    def val(rs: list[Collision]) -> float:
        return (
            float(len(rs))
            if d.name == "collisions.crashes"
            else float(sum(r.persons_injured for r in rs))
        )

    c.add_city(d, start, val(rows), len(rows))
    for b in BOROUGHS:
        rs = [r for r in rows if _borough(r.borough) == b]
        c.add(d, "borough", b, start, val(rs), len(rs), borough=b)


async def _citibike(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.CITIBIKE, d.name)
    if env is None:
        return
    stations = [s for s in env.records if s.is_installed]
    attr = "bikes_available" if d.name == "citibike.bikes_available" else "docks_available"
    c.add_city(d, c.hour, sum(getattr(s, attr) for s in stations), len(stations))
    benv = c.env(FeedName.BOUNDARIES, d.name)
    if benv is None:
        return
    pts = [(s.lat, s.lon) for s in stations]
    where = await asyncio.to_thread(_assign_boroughs, pts, benv.records)
    groups: dict[str, list[Any]] = defaultdict(list)
    for s in stations:
        b = where.get((s.lat, s.lon))
        if b is not None:
            groups[b].append(s)
    for b in BOROUGHS:
        if b in groups:
            c.add(
                d,
                "borough",
                b,
                c.hour,
                sum(getattr(s, attr) for s in groups[b]),
                len(groups[b]),
                borough=b,
            )


def _weather(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.WEATHER, d.name)
    if env is None:
        return
    for r in env.records:
        if r.observation.temperature_c is not None:
            c.add_city(d, c.hour, r.observation.temperature_c, 1)
            return
    c.missing.append(
        Missing(
            feed=FeedName.WEATHER.value,
            reason="upstream_parse",
            message=f"{d.name}: no station in the snapshot reports a temperature",
        )
    )


def _air(c: _Ctx, d: MetricDef) -> None:
    # City scope only: readings are Open-Meteo model grid cells with no borough label, and
    # assigning a cell to a borough would be a guess.
    env = c.env(FeedName.AIR_QUALITY, d.name)
    if env is None:
        return
    vals = [r.us_aqi for r in env.records if r.us_aqi is not None]
    if not vals:
        c.missing.append(
            Missing(
                feed=FeedName.AIR_QUALITY.value,
                reason="upstream_parse",
                message=f"{d.name}: no reading in the snapshot carries us_aqi",
            )
        )
        return
    c.add_city(d, c.hour, statistics.fmean(vals), len(vals))


def _elevators(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.MTA_ELEVATOR_OUTAGES, d.name)
    if env is None:
        return
    n = sum(1 for o in env.records if not o.is_upcoming)
    c.add_city(d, c.hour, n, n)


def _events(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.PERMITTED_EVENTS, d.name)
    if env is None:
        return
    seen: dict[tuple[str, datetime], str | None] = {}
    for e in env.records:
        if e.ends_at is None or not (e.starts_at <= c.now < e.ends_at):
            continue
        seen[(e.event_id, e.starts_at)] = _borough(e.borough)
    c.add_city(d, c.hour, len(seen), len(seen))
    for b in BOROUGHS:
        n = sum(1 for v in seen.values() if v == b)
        c.add(d, "borough", b, c.hour, n, n, borough=b)


def _closures(c: _Ctx, d: MetricDef) -> None:
    env = c.env(FeedName.STREET_CLOSURES, d.name)
    if env is None:
        return
    live = [
        x
        for x in env.records
        if x.work_starts is not None and _active(x.work_starts, x.work_ends, c.now)
    ]
    c.add_city(d, c.today, len(live), len(live))
    for b in BOROUGHS:
        n = sum(1 for x in live if _borough(x.borough) == b)
        c.add(d, "borough", b, c.today, n, n, borough=b)


async def _density(c: _Ctx, defs: list[MetricDef]) -> list[Provenance]:
    store = c.services.store
    if store is None:
        for d in defs:
            c.missing.append(
                Missing(
                    feed=FeedName.DENSITY.value,
                    reason="no_store",
                    message=f"{d.name}: the DuckDB store is not open; camera density is unavailable",
                )
            )
        return []
    window = max(_MIN_DENSITY_WINDOW, c.now - c.hour)
    cenv = c.envs.get(FeedName.DOT_CAMERAS)
    cams = list(cenv.records) if cenv is not None and cenv.status != "error" else []
    env = density_now(store, window=window, limit=None, cameras=cams, now=c.now)
    prov = provenance_from_envelope(env)
    if env.status == "error":
        assert env.error is not None
        for d in defs:
            c.missing.append(missing_from_envelope(env, message=f"{d.name}: {env.error.message}"))
        return [prov]
    # NTA rollup: frames from every camera inside the NTA, weighted by frame count, so
    # `n` is the number of sampled frames behind the mean (the confidence input).
    where: dict[tuple[float, float], tuple[str, str | None] | None] = {}
    benv = c.envs.get(FeedName.BOUNDARIES)
    provs = [prov]
    if env.records and benv is not None and benv.status != "error":
        where = await asyncio.to_thread(
            _assign_ntas, [(r.lat, r.lon) for r in env.records], benv.records
        )
    elif env.records:
        msg = "density NTA rollups skipped: NTA boundaries are unavailable"
        c.missing.append(
            missing_from_envelope(benv, message=msg)
            if benv is not None
            else Missing(feed=FeedName.BOUNDARIES.value, reason="no_coverage", message=msg)
        )
    for d in defs:
        groups: dict[tuple[str, str | None], list[tuple[float, int]]] = defaultdict(list)
        for rec in env.records:
            v = rec.person_mean if d.name == "density.persons" else rec.vehicle_mean
            tag = where.get((rec.lat, rec.lon))
            c.add(
                d,
                "camera",
                rec.camera_id,
                c.hour,
                v,
                rec.sample_count,
                borough=tag[1] if tag else None,
                nta=tag[0] if tag else None,
            )
            if tag is not None and rec.sample_count > 0:
                groups[tag].append((v, rec.sample_count))
        for (nta, borough), vals in sorted(groups.items()):
            frames = sum(n for _, n in vals)
            mean = sum(v * n for v, n in vals) / frames
            c.add(d, "nta", nta, c.hour, mean, frames, borough=borough, nta=nta)
    return provs


_SYNC: dict[str, Callable[[_Ctx, MetricDef], None]] = {
    "subway.trains_active": _subway_trains,
    "subway.alerts_active": _subway_alerts,
    "rail.trips_active": _rail_trips,
    "rail.delay_s_median": _rail_delay,
    "rail.alerts_active": _rail_alerts,
    "ferry.trips_active": _ferry,
    "nyc311.requests": _311,
    "collisions.crashes": _collisions,
    "collisions.injured": _collisions,
    "weather.temperature_c": _weather,
    "air.us_aqi": _air,
    "elevator.outages_active": _elevators,
    "events.permitted_active": _events,
    "closures.active": _closures,
}


def _feeds_for(d: MetricDef) -> set[FeedName]:
    if d.name.startswith("density."):
        # NTA rollups need boundaries; camera locations come from the live camera feed
        # because a read-only reader cannot rely on nyc-vision having filled `cameras`.
        return {FeedName.BOUNDARIES, FeedName.DOT_CAMERAS}
    if d.name in ("rail.trips_active", "rail.delay_s_median"):
        return set(_RAIL_AGENCY_FEEDS.values())
    if d.name == "rail.alerts_active":
        return {FeedName.COMMUTER_RAIL_ALERTS}
    if d.name.startswith("citibike."):
        return {FeedName.CITIBIKE, FeedName.BOUNDARIES}
    return {d.source_feed}


async def current_samples(
    services: Services, metrics: Iterable[str] | None = None, *, collector: str = "semantic"
) -> tuple[list[MetricSample], list[Provenance], list[Missing]]:
    """Compute samples for `metrics` (default: all live-computable) from current feeds.

    Daily metrics derived from lagged feeds (311, collisions) are computed for the newest
    complete published day, never for a partial today. Metrics whose feed is down come
    back as `Missing`, never as zero.
    """
    if metrics is None:
        defs = list(METRICS)
    else:
        try:
            defs = [get_metric(n) for n in dict.fromkeys(metrics)]
        except KeyError as exc:
            raise ValueError(str(exc.args[0])) from None
    c = _Ctx(services=services, now=now_utc(), collector=collector)

    wanted: set[FeedName] = set()
    for d in defs:
        wanted |= _feeds_for(d)
    registry = services.registry
    c.absent = {f for f in wanted if f not in registry}
    live = sorted(wanted - c.absent, key=lambda f: f.value)
    fetched = await asyncio.gather(*(registry[f].get() for f in live))
    c.envs = dict(zip(live, fetched, strict=True))
    provs = [provenance_from_envelope(e) for e in c.envs.values()]

    headway = {
        "subway.headway_s_median": _subway_headway("median"),
        "subway.headway_s_max": _subway_headway("max"),
    }
    for d in defs:
        if d.name.startswith("density.") or d.name.startswith("citibike."):
            continue
        fn = _SYNC.get(d.name) or headway.get(d.name)
        if fn is not None:
            fn(c, d)
    for d in defs:
        if d.name.startswith("citibike."):
            await _citibike(c, d)
    dens = [d for d in defs if d.name.startswith("density.")]
    if dens:
        provs.extend(await _density(c, dens))
    return c.samples, provs, c.missing
