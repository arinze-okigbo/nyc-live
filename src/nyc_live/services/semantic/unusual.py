"""is_it_unusual / crowd_level / baselines (lane C). Frozen signatures."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from nyc_live.contracts import Envelope, FeedName, GeoQuery, now_utc
from nyc_live.geo import haversine_m
from nyc_live.services import places
from nyc_live.services.density import density_now
from nyc_live.services.registry import Services
from nyc_live.services.semantic.compute import (
    current_samples,
    hour_floor,
    missing_metric,
    ny_day_start,
)
from nyc_live.services.semantic.metrics import (
    BOROUGHS,
    METRICS_BY_NAME,
    MIN_BASELINE_SAMPLES,
    Baseline,
    MetricSample,
    ScopeType,
    get_metric,
)
from nyc_live.services.semantic.types import (
    Missing,
    Provenance,
    Section,
    SemanticAnswer,
    build_answer,
    provenance_from_envelope,
    provenance_from_table,
)
from nyc_live.store import Store

log = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
_TZ = "America/New_York"
_WARE = "metric_samples"
_DOW = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MAX_SECTIONS = 60
"""Cap on comparison sections in one is_it_unusual answer."""
MAX_CROWD_CAMERAS = 5
DEFAULT_WEEKS = 8

# Fixed statements: every user-influenced value is a bound parameter (`?`). `{rel}` is
# `Store.metric_relation()`: the table, or the table unioned with the lock-free metric spool.
# `timezone(?, ts)` converts the TIMESTAMPTZ to local wall time; isodow is Mon=1..Sun=7.
_BASELINE_HOURLY = """
    SELECT count(*), median(value), quantile_cont(value, 0.1), quantile_cont(value, 0.9)
    FROM {rel}
    WHERE metric = ? AND scope_type = ? AND scope_id = ?
      AND ts >= ? AND ts < ?
      AND isodow(timezone(?, ts)) = ? AND hour(timezone(?, ts)) = ?
"""
_BASELINE_DAILY = """
    SELECT count(*), median(value), quantile_cont(value, 0.1), quantile_cont(value, 0.9)
    FROM {rel}
    WHERE metric = ? AND scope_type = ? AND scope_id = ?
      AND ts >= ? AND ts < ?
      AND isodow(timezone(?, ts)) = ?
"""

DETECTION_NOTE = (
    "These are object detections in camera views (YOLO on public DOT camera frames), not "
    "headcounts of the area. Counts only; nobody is identified."
)


# Confidence of a density reading, from how many frames are behind it. One frame is a
# snapshot of a camera view; a minute-cadence sampler gives about 15 per camera in a
# 15-minute window. Thresholds are deliberately coarse.
CONFIDENCE_FRAMES_MEDIUM = 5
CONFIDENCE_FRAMES_HIGH = 30
CONFIDENCE_BASELINE_HIGH = 8  # same-slot samples (DEFAULT_WEEKS) for a full baseline


def density_confidence(frames: int, baseline_n: int | None = None) -> dict[str, Any]:
    """`{"level": "low"|"medium"|"high", "frames": n, "baseline_samples": n, "why": ...}`.

    The level is the weaker of the reading (frames in the window) and, when a comparison
    was made, its baseline (same-slot samples). Missing baselines are reported, not graded.
    """
    if frames >= CONFIDENCE_FRAMES_HIGH:
        level, why = "high", f"{frames} frames in the window"
    elif frames >= CONFIDENCE_FRAMES_MEDIUM:
        level, why = "medium", f"only {frames} frames in the window"
    else:
        level, why = "low", f"only {frames} frame(s) in the window"
    if baseline_n is not None and level != "low":
        if baseline_n < MIN_BASELINE_SAMPLES:
            level, why = "low", f"{why}; baseline has {baseline_n} samples"
        elif baseline_n < CONFIDENCE_BASELINE_HIGH and level == "high":
            level, why = "medium", f"{why}; baseline has only {baseline_n} samples"
    return {"level": level, "frames": frames, "baseline_samples": baseline_n, "why": why}


def _bucket_start(cadence: str, at: datetime) -> datetime:
    return hour_floor(at) if cadence == "hour" else ny_day_start(at.astimezone(NY).date())


def baseline(
    store: Store,
    metric: str,
    scope_type: ScopeType,
    scope_id: str,
    at: datetime,
    *,
    weeks: int = 8,
) -> Baseline | None:
    """Same-slot baseline from metric_samples; None when no rows at all.

    Slot = hour-of-week (hourly metrics) or day-of-week (daily metrics) in
    America/New_York. Window = the `weeks` weeks before `at`'s bucket, excluding `at`'s own bucket
    (and anything later). `n_samples` may be below MIN_BASELINE_SAMPLES; callers decide.
    """
    if at.tzinfo is None:
        raise ValueError("`at` must be timezone-aware")
    if weeks < 1:
        raise ValueError("weeks must be >= 1")
    try:
        mdef = get_metric(metric)
    except KeyError as exc:
        raise ValueError(str(exc.args[0])) from None
    end = _bucket_start(mdef.cadence, at)
    # Floor to a bucket start so the oldest same-slot bucket of the window is included.
    start = _bucket_start(mdef.cadence, end - timedelta(weeks=weeks))
    local = at.astimezone(NY)
    dow = local.isoweekday()
    common: list[Any] = [metric, scope_type, scope_id, start, end, _TZ, dow]
    if mdef.cadence == "hour":
        rows = store.execute(
            _BASELINE_HOURLY.format(rel=store.metric_relation()), [*common, _TZ, local.hour]
        )
        slot = f"{_DOW[dow - 1]} {local.hour:02d}:00 {_TZ}"
    else:
        rows = store.execute(_BASELINE_DAILY.format(rel=store.metric_relation()), common)
        slot = f"{_DOW[dow - 1]} {_TZ}"
    n, med, p10, p90 = rows[0]
    if not n:
        return None
    return Baseline(
        metric=metric,
        scope_type=scope_type,
        scope_id=scope_id,
        slot=slot,
        median=float(med),
        p10=float(p10),
        p90=float(p90),
        n_samples=int(n),
        window_start=start,
        window_end=end,
    )


# ---------------------------------------------------------------------------
# comparison
# ---------------------------------------------------------------------------


def _r(x: float) -> float:
    return round(x, 3)


def _g(x: float) -> str:
    return f"{_r(x):g}"


def _verdict(value: float, b: Baseline) -> str:
    if value > b.p90:
        return "above usual"
    if value < b.p10:
        return "below usual"
    return "usual"


def _comparison_data(  # noqa: PLR0917
    metric: str,
    scope_type: str,
    scope_id: str,
    value: float,
    n_obs: int,
    ts: datetime,
    b: Baseline,
) -> dict[str, Any]:
    mdef = METRICS_BY_NAME[metric]
    ratio = _r(value / b.median) if b.median else None
    return {
        "metric": metric,
        "scope_type": scope_type,
        "scope_id": scope_id,
        "unit": mdef.unit,
        "ts": ts.isoformat(),
        "value": _r(value),
        "n_observations": n_obs,
        "verdict": _verdict(value, b),
        "ratio_to_median": ratio,
        "baseline": {
            "slot": b.slot,
            "median": _r(b.median),
            "p10": _r(b.p10),
            "p90": _r(b.p90),
            "n_samples": b.n_samples,
            "window_start": b.window_start.isoformat(),
            "window_end": b.window_end.isoformat(),
        },
    }


def _summary_line(d: dict[str, Any], label: str | None = None) -> str:
    bl = d["baseline"]
    ratio = d["ratio_to_median"]
    rtxt = f", {_g(ratio)}x the median" if ratio is not None else ""
    name = label or f"{d['metric']} @ {d['scope_type']}:{d['scope_id']}"
    return (
        f"{name}: {_g(d['value'])} {d['unit']}, {d['verdict']} "
        f"(usual {_g(bl['p10'])} to {_g(bl['p90'])}, median {_g(bl['median'])}{rtxt}; "
        f"{bl['n_samples']} same-slot samples)"
    )


def _insufficient(n: int) -> Missing:
    return Missing(
        feed=f"warehouse:{_WARE}",
        reason="insufficient_history",
        message=(
            f"only {n} same-slot sample(s) in metric_samples; "
            f"need at least {MIN_BASELINE_SAMPLES} for a baseline"
        ),
        provenance=provenance_from_table(_WARE, rows=n, newest=None),
    )


def _notes_for(metric: str) -> list[str]:
    d = METRICS_BY_NAME[metric]
    return [x for x in (d.proxy_note, d.lag_note) if x]


_STORED_SQL = """
SELECT metric, scope_type, scope_id, ts, value, n, borough, nta, source_feed, collector
FROM {rel} WHERE metric = ? AND ts = ?
"""


def _stored_samples(store: Store, metric: str | None, at: datetime) -> list[MetricSample]:
    """Stored samples for the bucket containing `at` (one bucket per metric cadence)."""
    out: list[MetricSample] = []
    sql = _STORED_SQL.format(rel=store.metric_relation())
    for name in [metric] if metric else sorted(METRICS_BY_NAME):
        ts = _bucket_start(METRICS_BY_NAME[name].cadence, at)
        for row in store.execute(sql, [name, ts]):
            m, st, sid, rts, value, n, borough, nta, feed, collector = row
            out.append(
                MetricSample(
                    metric=m, scope_type=st, scope_id=sid, ts=rts, value=float(value),
                    n=int(n), borough=borough, nta=nta, source_feed=feed, collector=collector,
                )
            )  # fmt: skip
    return out


def _provs_for(source_feed: str, provs: list[Provenance]) -> list[Provenance]:
    return [p for p in provs if p.feed == source_feed]


def _key(metric: str, scope_type: str, scope_id: str) -> str:
    return f"{metric}@{scope_type}:{scope_id}"


def _dedupe(provs: list[Provenance]) -> list[Provenance]:
    seen: dict[tuple[str, str], Provenance] = {}
    for p in provs:
        seen.setdefault((p.feed, p.status), p)
    return list(seen.values())


def _wanted(s: MetricSample, metric: str | None, borough: str | None) -> bool:
    """City and agency always; a borough if requested, or every borough when `metric` is
    named; route/camera/nta only if `metric` is named."""
    if s.scope_type in ("city", "agency"):
        return True
    if s.scope_type == "borough":
        return s.scope_id == borough if borough is not None else metric is not None
    if s.scope_type == "borough_category":
        return metric is not None and borough is not None and s.scope_id.startswith(f"{borough}|")
    return metric is not None  # route, camera, nta


async def is_it_unusual(  # noqa: PLR0912, PLR0915
    services: Services,
    *,
    metric: str | None = None,
    borough: str | None = None,
    at: datetime | None = None,
) -> SemanticAnswer:
    """Compare values to same-slot baselines; default checks every metric.

    Live mode (no `at`): current values from the feeds, each compared in its own slot.
    Historical mode (`at` given, store open): the stored samples for the bucket containing
    `at`, so "was last Sunday unusual?" is answered from the warehouse alone.

    Sections are keyed `<metric>@<scope_type>:<scope_id>`. Each carries the current value,
    the verdict ("above usual" above p90, "below usual" below p10, else "usual"), the ratio
    to the baseline median and the baseline itself. A comparison with fewer than
    MIN_BASELINE_SAMPLES same-slot samples is `Missing(insufficient_history)`.
    """
    if metric is not None and metric not in METRICS_BY_NAME:
        raise ValueError(f"unknown metric {metric!r}; valid: {sorted(METRICS_BY_NAME)}")
    if borough is not None:
        borough = borough.strip().upper()
        if borough not in BOROUGHS:
            raise ValueError(f"unknown borough {borough!r}; valid: {list(BOROUGHS)}")
    when = at if at is not None else now_utc()
    if when.tzinfo is None:
        raise ValueError("`at` must be timezone-aware")

    historical = at is not None and services.store is not None
    if historical:
        assert services.store is not None
        samples = _stored_samples(services.store, metric, when)
        provs: list[Provenance] = []
        missing: list[Missing] = []
    else:
        samples, provs, missing = await current_samples(
            services, [metric] if metric else None, collector="semantic.is_it_unusual"
        )
    chosen = [s for s in samples if _wanted(s, metric, borough)]
    chosen.sort(key=lambda s: (s.metric, s.scope_type != "city", s.scope_type, s.scope_id))
    truncated = max(0, len(chosen) - MAX_SECTIONS)
    chosen = chosen[:MAX_SECTIONS]

    sections: dict[str, Section | Missing] = {}
    for m in missing:
        name = missing_metric(m)
        sections[f"{name or 'feed'}@feed:{m.feed}"] = m

    store = services.store
    unusual: list[tuple[str, dict[str, Any]]] = []
    usual = 0
    lacking = 0
    if store is None:
        for s in chosen:
            sections[_key(s.metric, s.scope_type, s.scope_id)] = Missing(
                feed=f"warehouse:{_WARE}",
                reason="no_store",
                message="the DuckDB store is not open, so there is no history to compare against",
            )
        cur_provs = [p for s in chosen for p in _provs_for(s.source_feed, provs)] or provs
        if chosen and cur_provs:
            sections["current"] = Section(
                provenance=_dedupe(cur_provs),
                data={
                    "values": [
                        {
                            "metric": s.metric,
                            "scope_type": s.scope_type,
                            "scope_id": s.scope_id,
                            "ts": s.ts.isoformat(),
                            "value": _r(s.value),
                            "unit": METRICS_BY_NAME[s.metric].unit,
                            "n_observations": s.n,
                        }
                        for s in chosen
                    ]
                },
                notes=["no history store: values are current only, nothing was compared"],
            )
        summary = [
            f"No history store is open: reporting {len(chosen)} current value(s) "
            "without comparison."
        ]
    else:
        for s in chosen:
            # Each value is compared in its own slot: daily feeds lag (collisions, 311), so
            # the newest value can belong to a day other than today.
            b = baseline(store, s.metric, s.scope_type, s.scope_id, s.ts, weeks=DEFAULT_WEEKS)
            key = _key(s.metric, s.scope_type, s.scope_id)
            n = b.n_samples if b is not None else 0
            if b is None or n < MIN_BASELINE_SAMPLES:
                sections[key] = _insufficient(n)
                lacking += 1
                continue
            data = _comparison_data(s.metric, s.scope_type, s.scope_id, s.value, s.n, s.ts, b)
            sp = _provs_for(s.source_feed, provs)
            sp.append(provenance_from_table(_WARE, rows=n, newest=s.ts if historical else None))
            sections[key] = Section(provenance=sp, data=data, notes=_notes_for(s.metric))
            if data["verdict"] == "usual":
                usual += 1
            else:
                unusual.append((key, data))
        compared = usual + len(unusual)
        summary = [_summary_line(d) for _k, d in unusual]
        if historical and not chosen:
            summary.append(
                f"No stored values for the bucket containing {when.isoformat()}: the "
                "warehouse has nothing to compare for that time."
            )
        elif compared == 0:
            summary.append(
                f"Cannot tell yet: no metric has a baseline. {lacking} current value(s) lacked "
                f"enough history (need {MIN_BASELINE_SAMPLES} same-slot samples); collectors "
                "and backfill build it."
            )
        elif not unusual:
            summary.append(
                f"Nothing looks unusual: {compared} comparison(s) were possible and all are "
                f"within the usual range; {lacking} lacked enough history "
                f"(need {MIN_BASELINE_SAMPLES} same-slot samples)."
            )
        else:
            summary.append(
                f"{len(unusual)} of {compared} comparison(s) are unusual; "
                f"{lacking} lacked enough history."
            )
        order = [k for k, _ in unusual]
        sections = {
            **{k: sections[k] for k in order},
            **{k: v for k, v in sections.items() if k not in order},
        }
    if truncated:
        summary.append(
            f"{truncated} further comparison(s) omitted (cap {MAX_SECTIONS}); name a `metric` "
            "to see them."
        )
    counts = {
        "samples": len(chosen),
        "unusual": len(unusual),
        "usual": usual,
        "insufficient_history": lacking,
        "missing_feeds": len(missing),
    }
    return build_answer(
        "is_it_unusual",
        sections,
        scope={
            "metric": metric,
            "borough": borough,
            "at": when.isoformat(),
            "mode": "historical" if historical else "live",
            "note": (
                "values are the stored samples for the bucket containing `at`"
                if historical
                else "current values are live; each is compared in its own time slot"
            ),
        },
        summary=summary,
        counts=counts,
    )


# ---------------------------------------------------------------------------
# crowd_level
# ---------------------------------------------------------------------------


async def crowd_level(  # noqa: PLR0911, PLR0912, PLR0915
    services: Services,
    *,
    place: str | None = None,
    lat: float | None = None,
    lon: float | None = None,
    radius_m: float = 400.0,
) -> SemanticAnswer:
    """Camera-detection density near a place vs its usual level for this hour of week.

    Counts are detections in DOT camera views (persons and vehicles per sampled frame),
    not headcounts. Compared with the camera's own same-hour-of-week baseline and, when
    the place resolves to an NTA, the NTA baseline.
    """
    if place is None and (lat is None or lon is None):
        raise ValueError("give a `place` name or both `lat` and `lon`")
    if radius_m <= 0 or radius_m > 50_000:
        raise ValueError("radius_m must be in (0, 50000]")
    when = now_utc()
    notes = [DETECTION_NOTE]
    scope: dict[str, Any] = {"radius_m": radius_m, "notes": notes}
    place_provs: list[Provenance] = []
    nta: str | None = None

    def done(
        sections: dict[str, Section | Missing],
        summary: list[str],
        counts: dict[str, int] | None = None,
    ) -> SemanticAnswer:
        return build_answer(
            "crowd_level", sections, scope=scope, summary=summary, counts=counts, asked_at=when
        )

    if place is not None:
        matches, place_provs = await places.resolve_place(services, place)
        if not matches:
            scope["place"] = place
            return done(
                {
                    "place": Missing(
                        feed=None,
                        reason="place_not_resolved",
                        message=f"could not resolve {place!r} to a known place. {DETECTION_NOTE}",
                    )
                },
                [f"Could not resolve {place!r} to a known place."],
            )
        m = matches[0]
        lat, lon, nta = m.lat, m.lon, m.nta
        scope["place"] = {
            "query": place,
            "name": m.name,
            "kind": m.kind,
            "method": m.method,
            "lat": m.lat,
            "lon": m.lon,
            "borough": m.borough,
            "nta": m.nta,
        }
    assert lat is not None and lon is not None
    scope.setdefault("lat", lat)
    scope.setdefault("lon", lon)
    label = place or f"({lat:.4f}, {lon:.4f})"
    GeoQuery(lat=lat, lon=lon, radius_m=radius_m)  # validates ranges

    store = services.store
    if store is None:
        return done(
            {
                "crowd": Missing(
                    feed=FeedName.DENSITY.value,
                    reason="no_store",
                    message=f"the DuckDB store is not open; no camera density. {DETECTION_NOTE}",
                )
            },
            ["No history store is open, so camera density is unavailable."],
        )

    cams_env: Envelope[Any] | None = None
    if FeedName.DOT_CAMERAS in services.registry:
        cams_env = await services.registry[FeedName.DOT_CAMERAS].get()
    cams = list(cams_env.records) if cams_env is not None and cams_env.status != "error" else []
    dens = density_now(store, limit=None, cameras=cams, now=when)
    provs = [provenance_from_envelope(dens)]
    if cams_env is not None:
        provs.append(provenance_from_envelope(cams_env))
    provs.extend(place_provs)

    def nearest(items: list[Any]) -> tuple[Any, float] | None:
        return min(
            ((c, haversine_m(lat, lon, c.lat, c.lon)) for c in items),
            key=lambda t: t[1],
            default=None,
        )

    if cams and not any(haversine_m(lat, lon, c.lat, c.lon) <= radius_m for c in cams):
        best = nearest(cams)
        assert best is not None and cams_env is not None
        msg = (
            f"no DOT camera within {radius_m:g} m of {label}; nearest is "
            f"{best[0].name} at {best[1]:.0f} m. {DETECTION_NOTE}"
        )
        return done(
            {
                "crowd": Missing(
                    feed=FeedName.DOT_CAMERAS.value,
                    reason="no_coverage",
                    message=msg,
                    provenance=provenance_from_envelope(cams_env),
                )
            },
            [
                f"No camera within {radius_m:g} m of {label}; nearest is {best[0].name} at "
                f"{best[1]:.0f} m."
            ],
        )
    if dens.status == "error":
        return done(
            {
                "crowd": Missing(
                    feed=FeedName.DENSITY.value,
                    reason="insufficient_history",
                    message=(
                        "no camera density samples yet: "
                        f"{dens.error.message if dens.error else 'unknown'}. {DETECTION_NOTE}"
                    ),
                    provenance=provs[0],
                )
            },
            ["No camera density samples are available yet."],
        )
    inside = [r for r in dens.records if haversine_m(lat, lon, r.lat, r.lon) <= radius_m]
    if not inside:
        best = nearest(list(dens.records))
        if not cams and best is not None:
            msg = (
                f"no camera with density samples within {radius_m:g} m of {label}; nearest is "
                f"{best[0].name or best[0].camera_id} at {best[1]:.0f} m. {DETECTION_NOTE}"
            )
            return done(
                {
                    "crowd": Missing(
                        feed=FeedName.DENSITY.value,
                        reason="no_coverage",
                        message=msg,
                        provenance=provs[0],
                    )
                },
                [f"No camera within {radius_m:g} m of {label}."],
            )
        return done(
            {
                "crowd": Missing(
                    feed=FeedName.DENSITY.value,
                    reason="insufficient_history",
                    message=(
                        f"cameras exist within {radius_m:g} m of {label} but none has density "
                        f"samples in the last few minutes. {DETECTION_NOTE}"
                    ),
                    provenance=provs[0],
                )
            },
            [f"Cameras near {label} have no recent density samples."],
        )

    inside.sort(key=lambda r: haversine_m(lat, lon, r.lat, r.lon))
    top = inside[:MAX_CROWD_CAMERAS]
    cam_rows = [
        {
            "camera_id": r.camera_id,
            "name": r.name,
            "distance_m": round(haversine_m(lat, lon, r.lat, r.lon)),
            "persons_per_frame": _r(r.person_mean),
            "vehicles_per_frame": _r(r.vehicle_mean),
            "frames": r.sample_count,
            "confidence": density_confidence(r.sample_count)["level"],
            "window_start": r.window_start.isoformat(),
            "window_end": r.window_end.isoformat(),
        }
        for r in top
    ]
    sections: dict[str, Section | Missing] = {
        "detections": Section(
            provenance=_dedupe(provs),
            data={
                "cameras_with_samples_in_radius": len(inside),
                "cameras_shown": len(top),
                "radius_m": radius_m,
                "frames": sum(r.sample_count for r in inside),
                "confidence": density_confidence(sum(r.sample_count for r in inside)),
                "cameras": cam_rows,
            },
            notes=[DETECTION_NOTE],
        )
    }
    summary: list[str] = []
    n_cmp = 0
    n_lack = 0
    ts = hour_floor(when)

    def compare(  # noqa: PLR0917
        key: str, metric: str, scope_type: ScopeType, scope_id: str, value: float, n: int, who: str
    ) -> None:
        nonlocal n_cmp, n_lack
        b = baseline(store, metric, scope_type, scope_id, when, weeks=DEFAULT_WEEKS)
        count = b.n_samples if b is not None else 0
        if b is None or count < MIN_BASELINE_SAMPLES:
            sections[key] = _insufficient(count)
            n_lack += 1
            return
        data = _comparison_data(metric, scope_type, scope_id, value, n, ts, b)
        data["confidence"] = density_confidence(n, count)
        sections[key] = Section(
            provenance=[provs[0], provenance_from_table(_WARE, rows=count, newest=None)],
            data=data,
            notes=[DETECTION_NOTE, *_notes_for(metric)],
        )
        n_cmp += 1
        if len(summary) < 4:
            summary.append(_summary_line(data, f"{who} {metric.split('.')[1]}"))

    if nta is not None:
        total = sum(r.sample_count for r in inside)
        for metric, attr in (
            ("density.persons", "person_mean"),
            ("density.vehicles", "vehicle_mean"),
        ):
            mean = sum(getattr(r, attr) * r.sample_count for r in inside) / total
            compare(_key(metric, "nta", nta), metric, "nta", nta, mean, total, f"NTA {nta}")
    for r in top:
        who = r.name or r.camera_id
        for metric, v in (("density.persons", r.person_mean), ("density.vehicles", r.vehicle_mean)):
            compare(
                _key(metric, "camera", r.camera_id),
                metric,
                "camera",
                r.camera_id,
                v,
                r.sample_count,
                who,
            )
    if n_cmp == 0:
        summary.append(
            f"{len(inside)} camera(s) within {radius_m:g} m of {label} have recent detections, "
            f"but none has enough history for a baseline (need {MIN_BASELINE_SAMPLES} samples)."
        )
    return done(
        sections,
        summary,
        {"cameras_in_radius": len(inside), "comparisons": n_cmp, "insufficient_history": n_lack},
    )
