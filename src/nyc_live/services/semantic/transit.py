"""transit_status (lane D): per-line / per-agency service status from live feeds.

Sections (all optional, depending on `mode` / `line`): subway, rail, ferry, bus, elevators.
A feed that is down becomes a `Missing`, never a zero.
"""

from __future__ import annotations

import asyncio
import math
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any, Literal

from nyc_live.contracts import (
    ElevatorOutage,
    Envelope,
    FeedName,
    SubwayAlert,
    SubwayTrip,
    TransitAgency,
    TransitAlert,
    TransitTrip,
    now_utc,
)
from nyc_live.services.registry import Services
from nyc_live.services.semantic.metrics import get_metric
from nyc_live.services.semantic.types import (
    Missing,
    Provenance,
    Section,
    SemanticAnswer,
    build_answer,
    missing_from_envelope,
    provenance_from_envelope,
)

TransitMode = Literal["all", "subway", "rail", "ferry", "bus"]

MAX_ALERTS_PER_ROUTE = 3
MAX_ROUTES = 30  # NYCT has ~26 route ids; the cap only bounds a pathological feed
MAX_STATIONS = 5
MAX_BUS_ROUTES = 10
LATE_TRIP_THRESHOLD_S = 300
MTA_LAG_THRESHOLD = timedelta(seconds=60)
BUS_KEY_ENV = "MTA_BUS_TIME_API_KEY"

_RAIL_LINES: dict[str, TransitAgency] = {
    "lirr": TransitAgency.LIRR,
    "metro-north": TransitAgency.METRO_NORTH,
    "metro_north": TransitAgency.METRO_NORTH,
    "metronorth": TransitAgency.METRO_NORTH,
    "mnr": TransitAgency.METRO_NORTH,
}
_RAIL_FEEDS: dict[TransitAgency, FeedName] = {
    TransitAgency.LIRR: FeedName.LIRR,
    TransitAgency.METRO_NORTH: FeedName.METRO_NORTH,
}
_RAIL_LABEL: dict[TransitAgency, str] = {
    TransitAgency.LIRR: "LIRR",
    TransitAgency.METRO_NORTH: "Metro-North",
}
_FIXED_LINES = ["ferry", "lirr", "metro-north"]


async def _fetch(services: Services, feed: FeedName) -> Envelope[Any] | None:
    """None when the feed is not in the registry at all."""
    if feed not in services.registry:
        return None
    return await services.registry[feed].get()


def _absent(feed: FeedName) -> Missing:
    return Missing(
        feed=feed.value,
        reason="not_configured",
        message=f"{feed.value} is not registered in this process",
    )


def _route_key(route: str) -> tuple[bool, int, str]:
    digits = "".join(ch for ch in route if ch.isdigit())
    return (not route[:1].isdigit(), int(digits) if digits else 0, route)


def _median(values: list[float]) -> float:
    return round(float(statistics.median(values)), 1)


def _nearest_rank(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return round(float(ordered[max(math.ceil(pct * len(ordered)) - 1, 0)]), 1)


def _alert_active(a: SubwayAlert | TransitAlert, now: datetime) -> bool:
    if a.active_from is not None and a.active_from > now:
        return False
    return a.active_until is None or a.active_until > now


# ---------------------------------------------------------------------------
# subway
# ---------------------------------------------------------------------------


def _headways(trips: list[SubwayTrip], ref: datetime) -> dict[str, list[float]]:
    """Per route, gaps (s) between consecutive predicted arrivals at the same platform."""
    by_route_stop: dict[str, dict[str, dict[str, datetime]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    for trip in trips:
        route = trip.route_id.upper()
        for stu in trip.stop_times:
            when = stu.arrival or stu.departure
            if when is not None and when >= ref:
                by_route_stop[route][stu.stop_id][trip.trip_id] = when
    gaps: dict[str, list[float]] = {}
    for route, stops in by_route_stop.items():
        out: list[float] = []
        for times in stops.values():
            ordered = sorted(times.values())
            out.extend((b - a).total_seconds() for a, b in pairwise(ordered))
        gaps[route] = out
    return gaps


def _subway_section(  # noqa: PLR0912
    trips_env: Envelope[SubwayTrip],
    alerts_env: Envelope[SubwayAlert] | None,
    line: str | None,
    now: datetime,
) -> Section | Missing:
    if trips_env.status == "error":
        return missing_from_envelope(trips_env)
    ref = trips_env.fetched_at or now
    trains: dict[str, set[str]] = defaultdict(set)
    seen = {t.route_id.upper() for t in trips_env.records}
    for t in trips_env.records:
        if t.stop_times:
            trains[t.route_id.upper()].add(t.trip_id)
    gaps = _headways(trips_env.records, ref)

    alerts_ok = alerts_env is not None and alerts_env.status != "error"
    alerts_by_route: dict[str, list[SubwayAlert]] = defaultdict(list)
    unrouted = 0
    if alerts_env is not None and alerts_ok:
        for a in alerts_env.records:
            if not _alert_active(a, now):
                continue
            if not a.routes:
                unrouted += 1
            for r in {x.upper() for x in a.routes}:
                alerts_by_route[r].append(a)

    routes = seen | set(alerts_by_route)
    if line is not None:
        routes &= {line}
    rows: list[dict[str, Any]] = []
    for r in routes:
        g = gaps.get(r, [])
        n_trains = len(trains.get(r, ()))
        alerts = alerts_by_route.get(r, [])
        if alerts:
            status = "alerts"
        elif n_trains == 0:
            status = "no_trains_seen"
        else:
            status = "running"
        rows.append(
            {
                "route_id": r,
                "status": status,
                "trains_active": n_trains,
                "alerts_total": len(alerts) if alerts_ok else None,
                "active_alerts": [a.header for a in alerts[:MAX_ALERTS_PER_ROUTE]]
                if alerts_ok
                else None,
                "headway_s_median": _median(g) if g else None,
                "headway_s_max": round(max(g), 1) if g else None,
            }
        )
    order = {"alerts": 0, "no_trains_seen": 1, "running": 2}
    rows.sort(key=lambda d: (order[d["status"]], _route_key(d["route_id"])))
    truncated = len(rows) > MAX_ROUTES

    provs = [provenance_from_envelope(trips_env)]
    notes = [get_metric("subway.headway_s_median").proxy_note or ""]
    if alerts_env is not None:
        provs.append(provenance_from_envelope(alerts_env))
    if not alerts_ok:
        why = alerts_env.error.message if alerts_env and alerts_env.error else "not registered"
        notes.append(f"Subway alerts feed unavailable ({why}); alert fields are null, not zero.")
    if trips_env.status == "stale":
        notes.append("Subway trips data is stale; see provenance.")
    return Section(
        provenance=provs,
        data={
            "routes": rows[:MAX_ROUTES],
            "routes_total": len(rows),
            "routes_with_alerts": sum(1 for d in rows if d["status"] == "alerts"),
            "routes_no_trains_seen": sum(1 for d in rows if d["status"] == "no_trains_seen"),
            "trains_active_total": sum(d["trains_active"] for d in rows),
            "alerts_without_route": unrouted if alerts_ok else None,
            "truncated": truncated,
        },
        notes=[n for n in notes if n],
    )


# ---------------------------------------------------------------------------
# rail
# ---------------------------------------------------------------------------


def _rail_entry(
    agency: TransitAgency,
    env: Envelope[TransitTrip],
    alerts_env: Envelope[TransitAlert] | None,
    now: datetime,
) -> tuple[dict[str, Any], list[str]]:
    notes: list[str] = []
    delays: list[float] = []
    late = 0
    with_delay = 0
    for trip in env.records:
        published = [s.delay_s for s in trip.stop_times if s.delay_s is not None]
        if published:
            with_delay += 1
            delays.extend(float(d) for d in published)
            if max(published) >= LATE_TRIP_THRESHOLD_S:
                late += 1
    alerts_ok = alerts_env is not None and alerts_env.status != "error"
    alerts: list[TransitAlert] = []
    if alerts_env is not None and alerts_ok:
        alerts = [a for a in alerts_env.records if a.agency == agency and _alert_active(a, now)]
    lag_s: float | None = None
    if env.upstream_generated_at is not None and env.fetched_at is not None:
        lag_s = round((env.fetched_at - env.upstream_generated_at).total_seconds(), 1)
        if env.fetched_at - env.upstream_generated_at > MTA_LAG_THRESHOLD:
            notes.append(
                f"MTA terms: data may not be real time ({_RAIL_LABEL[agency]} upstream timestamp "
                f"is {lag_s:g} s older than our fetch)."
            )
    if not delays:
        notes.append(f"{_RAIL_LABEL[agency]} publishes no per-stop delay on current trips.")
    entry: dict[str, Any] = {
        "agency": agency.value,
        "available": True,
        "trips_active": len(env.records),
        "trips_with_published_delay": with_delay,
        "delay_s_median": _median(delays) if delays else None,
        "delay_s_p90": _nearest_rank(delays, 0.9) if delays else None,
        "trips_delayed_ge_300s": late,
        "alerts_total": len(alerts) if alerts_ok else None,
        "active_alerts": [a.header for a in alerts[:MAX_ALERTS_PER_ROUTE]] if alerts_ok else None,
        "upstream_lag_s": lag_s,
    }
    return entry, notes


def _rail_section(
    agencies: list[TransitAgency],
    envs: dict[TransitAgency, Envelope[Any] | None],
    alerts_env: Envelope[TransitAlert] | None,
    now: datetime,
) -> Section | Missing:
    entries: list[dict[str, Any]] = []
    provs: list[Provenance] = []
    notes: list[str] = []
    failures: list[Missing] = []
    for agency in agencies:
        env = envs[agency]
        if env is None:
            failures.append(_absent(_RAIL_FEEDS[agency]))
            entries.append({"agency": agency.value, "available": False, "error": "not registered"})
            continue
        provs.append(provenance_from_envelope(env))
        if env.status == "error":
            failures.append(missing_from_envelope(env))
            err = env.error
            entries.append(
                {
                    "agency": agency.value,
                    "available": False,
                    "error": f"{err.kind.value}: {err.message}" if err else "error",
                }
            )
            continue
        entry, n = _rail_entry(agency, env, alerts_env, now)
        entries.append(entry)
        notes.extend(n)
        if env.status == "stale":
            notes.append(f"{_RAIL_LABEL[agency]} data is stale; see provenance.")
    if len(failures) == len(agencies):
        first = failures[0]
        if len(failures) == 1:
            return first
        return first.model_copy(
            update={"message": "; ".join(f"{m.feed}: {m.message}" for m in failures)}
        )
    if alerts_env is not None:
        provs.append(provenance_from_envelope(alerts_env))
        if alerts_env.status == "error":
            why = alerts_env.error.message if alerts_env.error else "error"
            notes.append(f"Rail alerts feed unavailable ({why}); alert fields are null, not zero.")
    return Section(
        provenance=provs,
        data={"agencies": entries, "late_threshold_s": LATE_TRIP_THRESHOLD_S},
        notes=[
            *notes,
            "delay_s is the upstream-published per-stop delay; trips_delayed_ge_300s counts "
            "trips whose largest published stop delay is at least 300 s; percentiles are "
            "nearest-rank over every stop that publishes a delay.",
        ],
    )


# ---------------------------------------------------------------------------
# ferry, bus, elevators
# ---------------------------------------------------------------------------


def _ferry_section(env: Envelope[TransitTrip] | None) -> Section | Missing:
    if env is None:
        return _absent(FeedName.NYC_FERRY)
    if env.status == "error":
        return missing_from_envelope(env)
    names = {t.route_name or t.route_id for t in env.records}
    routes = sorted(n for n in names if n)
    notes = ["NYC Ferry publishes no per-stop delay, so none is reported."]
    if env.status == "stale":
        notes.append("Ferry data is stale; see provenance.")
    return Section(
        provenance=[provenance_from_envelope(env)],
        data={"trips_active": len(env.records), "routes_seen": routes, "routes_total": len(routes)},
        notes=notes,
    )


def _bus_section(env: Envelope[Any] | None) -> Section | Missing:
    if env is None:
        return Missing(
            feed=FeedName.MTA_BUS.value,
            reason="not_configured",
            message=f"MTA bus is not registered; a key is needed ({BUS_KEY_ENV}).",
        )
    if env.status == "error":
        m = missing_from_envelope(env)
        if m.reason == "not_configured":
            return m.model_copy(
                update={"message": f"MTA bus needs an API key: set {BUS_KEY_ENV} to enable it."}
            )
        return m
    per_route = Counter(v.route_id for v in env.records if v.route_id)
    top = [{"route_id": r, "vehicles": n} for r, n in per_route.most_common(MAX_BUS_ROUTES)]
    return Section(
        provenance=[provenance_from_envelope(env)],
        data={
            "vehicles_active": len(env.records),
            "routes_seen": len(per_route),
            "top_routes": top,
        },
        notes=["Vehicle counts only; no bus delay or headway is computed."],
    )


def _elevator_section(env: Envelope[ElevatorOutage] | None, line: str | None) -> Section | Missing:
    if env is None:
        return _absent(FeedName.MTA_ELEVATOR_OUTAGES)
    if env.status == "error":
        return missing_from_envelope(env)
    current = [o for o in env.records if not o.is_upcoming]
    upcoming = sum(1 for o in env.records if o.is_upcoming)
    if line is not None:
        current = [o for o in current if line in {r.upper() for r in o.routes}]
    by_station = Counter(o.station for o in current)
    top = [{"station": s, "outages": n} for s, n in by_station.most_common(MAX_STATIONS)]
    notes = ["Outages in effect now; scheduled (upcoming) outages are counted separately."]
    if line is not None:
        notes.append(f"Filtered to stations serving route {line}.")
    if env.status == "stale":
        notes.append("Elevator data is stale; see provenance.")
    return Section(
        provenance=[provenance_from_envelope(env)],
        data={
            "outages_active": len(current),
            "outages_ada": sum(1 for o in current if o.is_ada),
            "stations_affected": len(by_station),
            "top_stations": top,
            "upcoming_outages": None if line is not None else upcoming,
        },
        notes=notes,
    )


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


NYCT_ROUTE_IDS: tuple[str, ...] = (
    "1", "2", "3", "4", "5", "6", "6X", "7", "7X", "A", "B", "C", "D", "E", "F", "FX",
    "G", "J", "L", "M", "N", "Q", "R", "W", "Z", "GS", "FS", "H", "SI",
)  # fmt: skip
"""NYCT subway route_ids in the MTA static GTFS routes.txt (GS/FS/H are the shuttles)."""


async def transit_status(  # noqa: PLR0912
    services: Services, *, mode: TransitMode = "all", line: str | None = None
) -> SemanticAnswer:
    """Per-line / per-agency service status from live feeds.

    Raises ValueError for an unknown `line` (the message lists valid lines) or a `line`
    that does not belong to the requested `mode`.
    """
    asked_at = now_utc()
    norm = line.strip().lower() if line and line.strip() else None
    rail_agency = _RAIL_LINES.get(norm) if norm else None
    is_ferry = norm == "ferry"
    sub_route = norm.upper() if norm and rail_agency is None and not is_ferry else None

    line_mode: TransitMode | None = (
        "rail" if rail_agency else "ferry" if is_ferry else "subway" if sub_route else None
    )
    if line_mode is not None and mode not in ("all", line_mode):
        raise ValueError(f"line {line!r} is a {line_mode} line but mode={mode!r}")

    want = {
        "subway": mode in ("all", "subway") and (line_mode in (None, "subway")),
        "rail": mode in ("all", "rail") and (line_mode in (None, "rail")),
        "ferry": mode in ("all", "ferry") and (line_mode in (None, "ferry")),
        "bus": mode in ("all", "bus") and line_mode is None,
        "elevators": mode in ("all", "subway") and (line_mode in (None, "subway")),
    }
    agencies = [rail_agency] if rail_agency else list(_RAIL_FEEDS)

    jobs: dict[str, Any] = {}
    if want["subway"]:
        jobs["trips"] = _fetch(services, FeedName.MTA_SUBWAY)
        jobs["salerts"] = _fetch(services, FeedName.MTA_SUBWAY_ALERTS)
    if want["rail"]:
        for a in agencies:
            jobs[f"rail:{a.value}"] = _fetch(services, _RAIL_FEEDS[a])
        jobs["ralerts"] = _fetch(services, FeedName.COMMUTER_RAIL_ALERTS)
    if want["ferry"]:
        jobs["ferry"] = _fetch(services, FeedName.NYC_FERRY)
    if want["bus"]:
        jobs["bus"] = _fetch(services, FeedName.MTA_BUS)
    if want["elevators"]:
        jobs["elev"] = _fetch(services, FeedName.MTA_ELEVATOR_OUTAGES)
    results = dict(zip(jobs, await asyncio.gather(*jobs.values()), strict=True))

    sections: dict[str, Section | Missing] = {}
    if want["subway"]:
        trips_env: Envelope[SubwayTrip] | None = results["trips"]
        salerts: Envelope[SubwayAlert] | None = results["salerts"]
        if sub_route is not None and trips_env is not None and trips_env.status != "error":
            # Every published NYCT route id is valid even with no trains or alerts right now
            # (e.g. late night); live data can add ids not yet in this list.
            known = set(NYCT_ROUTE_IDS) | {t.route_id.upper() for t in trips_env.records}
            if salerts is not None and salerts.status != "error":
                known |= {r.upper() for a in salerts.records for r in a.routes}
            if sub_route not in known:
                valid = sorted(known, key=_route_key) + _FIXED_LINES
                raise ValueError(f"unknown line {line!r}; valid lines: {', '.join(valid)}")
        sections["subway"] = (
            _absent(FeedName.MTA_SUBWAY)
            if trips_env is None
            else _subway_section(trips_env, salerts, sub_route, asked_at)
        )
    if want["rail"]:
        envs = {a: results[f"rail:{a.value}"] for a in agencies}
        sections["rail"] = _rail_section(agencies, envs, results["ralerts"], asked_at)
    if want["ferry"]:
        sections["ferry"] = _ferry_section(results["ferry"])
    if want["bus"]:
        sections["bus"] = _bus_section(results["bus"])
    if want["elevators"]:
        sections["elevators"] = _elevator_section(results["elev"], sub_route)

    return build_answer(
        "transit_status",
        sections,
        scope={"mode": mode, "line": norm},
        summary=_summary(sections),
        counts=_counts(sections),
        asked_at=asked_at,
    )


def _summary(sections: dict[str, Section | Missing]) -> list[str]:
    out: list[str] = []
    for name, sec in sections.items():
        if isinstance(sec, Missing):
            out.append(f"{name}: unavailable ({sec.reason}).")
            continue
        d = sec.data
        if name == "subway":
            out.append(
                f"Subway: {d['routes_total']} routes listed, {d['trains_active_total']} trains "
                f"with predictions, {d['routes_with_alerts']} routes with active alerts, "
                f"{d['routes_no_trains_seen']} with no trains seen."
            )
        elif name == "rail":
            for e in d["agencies"]:
                if not e["available"]:
                    out.append(f"Rail {e['agency']}: unavailable ({e['error']}).")
                    continue
                out.append(
                    f"Rail {e['agency']}: {e['trips_active']} trips active, "
                    f"{e['trips_delayed_ge_300s']} delayed >= 300 s "
                    f"(median published delay {e['delay_s_median']} s)."
                )
        elif name == "ferry":
            out.append(f"Ferry: {d['trips_active']} trips active on {d['routes_total']} routes.")
        elif name == "bus":
            out.append(f"Bus: {d['vehicles_active']} vehicles on {d['routes_seen']} routes.")
        elif name == "elevators":
            out.append(
                f"Elevators: {d['outages_active']} outages across "
                f"{d['stations_affected']} stations."
            )
    return out


def _counts(sections: dict[str, Section | Missing]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for name, sec in sections.items():
        if isinstance(sec, Missing):
            continue
        d = sec.data
        if name == "subway":
            counts["subway_routes"] = d["routes_total"]
            counts["subway_trains"] = d["trains_active_total"]
        elif name == "rail":
            counts["rail_trips"] = sum(e.get("trips_active", 0) for e in d["agencies"])
        elif name == "ferry":
            counts["ferry_trips"] = d["trips_active"]
        elif name == "bus":
            counts["bus_vehicles"] = d["vehicles_active"]
        elif name == "elevators":
            counts["elevator_outages"] = d["outages_active"]
    return counts
