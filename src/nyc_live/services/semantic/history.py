"""Typed history_query (lane C). Replaces raw-SQL query_warehouse; takes no SQL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from nyc_live.contracts import now_utc
from nyc_live.services.registry import Services
from nyc_live.services.semantic.metrics import METRICS_BY_NAME, ScopeType
from nyc_live.services.semantic.types import (
    Missing,
    Section,
    SemanticAnswer,
    build_answer,
    provenance_from_table,
)

Bucket = Literal["hour", "day", "week"]
Agg = Literal["avg", "sum", "min", "max", "count", "median"]

MAX_ROWS = 2000
MAX_SPAN_DAYS = 400
DEFAULT_SPAN = timedelta(days=7)
MAX_SCOPE_ID_LEN = 200

_WARE = "metric_samples"
_TZ_NY = "'America/New_York'"

# Closed vocabularies. The caller's string selects a key; the SQL text comes from here.
# Each fragment yields the bucket start as epoch milliseconds (UTC). Hours are UTC-aligned;
# days and weeks (Monday start) are America/New_York calendar buckets.
_BUCKET_SQL: dict[str, str] = {
    "hour": "CAST(floor(epoch(ts) / 3600) * 3600000 AS BIGINT)",
    "day": f"epoch_ms(timezone({_TZ_NY}, date_trunc('day', timezone({_TZ_NY}, ts))))",
    "week": f"epoch_ms(timezone({_TZ_NY}, date_trunc('week', timezone({_TZ_NY}, ts))))",
}
_AGG_SQL: dict[str, str] = {
    "avg": "avg(value)",
    "sum": "sum(value)",
    "min": "min(value)",
    "max": "max(value)",
    "count": "count(*)",
    "median": "median(value)",
}


def _query(bucket_sql: str, agg_sql: str, relation: str = _WARE) -> str:
    # bucket_sql / agg_sql come only from the dicts above, `relation` from
    # `Store.metric_relation()` (table or table + spool); everything else is a parameter.
    return (
        f"SELECT {bucket_sql} AS b, {agg_sql} AS v, count(*) AS n "
        f"FROM {relation} "
        "WHERE metric = ? AND scope_type = ? AND scope_id = ? AND ts >= ? AND ts < ? "
        "GROUP BY b ORDER BY b LIMIT ?"
    )


def history_query(
    services: Services,
    *,
    metric: str,
    scope_type: ScopeType = "city",
    scope_id: str = "nyc",
    start: datetime | None = None,
    end: datetime | None = None,
    bucket: Bucket = "hour",
    agg: Agg = "avg",
    limit: int = 500,
) -> SemanticAnswer:
    """Bucketed series from metric_samples. Identifiers enumerated, values bound.

    `data` keys: metric, scope_type, scope_id, unit, bucket, agg, window {start, end},
    series [{ts, value, n_samples}], row_count, truncated. Raises ValueError on an unknown
    metric / scope_type / bucket / agg, a span over MAX_SPAN_DAYS, or limit over MAX_ROWS.
    """
    mdef = METRICS_BY_NAME.get(metric) if isinstance(metric, str) else None
    if mdef is None:
        raise ValueError(f"unknown metric {metric!r}; valid: {sorted(METRICS_BY_NAME)}")
    if scope_type not in mdef.scopes:
        raise ValueError(
            f"scope_type {scope_type!r} is not valid for {metric}; valid: {list(mdef.scopes)}"
        )
    if bucket not in _BUCKET_SQL:
        raise ValueError(f"unknown bucket {bucket!r}; valid: {list(_BUCKET_SQL)}")
    if agg not in _AGG_SQL:
        raise ValueError(f"unknown agg {agg!r}; valid: {list(_AGG_SQL)}")
    if not isinstance(scope_id, str) or not scope_id or len(scope_id) > MAX_SCOPE_ID_LEN:
        raise ValueError(f"scope_id must be a non-empty string up to {MAX_SCOPE_ID_LEN} chars")
    if not isinstance(limit, int) or limit < 1 or limit > MAX_ROWS:
        raise ValueError(f"limit must be between 1 and {MAX_ROWS}")
    t_end = end if end is not None else now_utc()
    t_start = start if start is not None else t_end - DEFAULT_SPAN
    if t_start.tzinfo is None or t_end.tzinfo is None:
        raise ValueError("start and end must be timezone-aware")
    t_start, t_end = t_start.astimezone(UTC), t_end.astimezone(UTC)
    if t_end <= t_start:
        raise ValueError("end must be after start")
    if t_end - t_start > timedelta(days=MAX_SPAN_DAYS):
        raise ValueError(f"span exceeds {MAX_SPAN_DAYS} days")

    scope = {
        "metric": metric,
        "scope_type": scope_type,
        "scope_id": scope_id,
        "start": t_start.isoformat(),
        "end": t_end.isoformat(),
        "bucket": bucket,
        "agg": agg,
        "limit": limit,
    }
    store = services.store
    if store is None:
        return build_answer(
            "history_query",
            {
                "history": Missing(
                    feed=f"warehouse:{_WARE}",
                    reason="no_store",
                    message="the DuckDB store is not open; no history is available",
                )
            },
            scope=scope,
            summary=["No history store is open."],
        )

    rows: list[tuple[Any, ...]] = store.execute(
        _query(_BUCKET_SQL[bucket], _AGG_SQL[agg], store.metric_relation()),
        [metric, scope_type, scope_id, t_start, t_end, limit + 1],
    )
    if not rows:
        return build_answer(
            "history_query",
            {
                "history": Missing(
                    feed=f"warehouse:{_WARE}",
                    reason="insufficient_history",
                    message=(
                        f"no {metric} samples for {scope_type}:{scope_id} between "
                        f"{t_start.isoformat()} and {t_end.isoformat()}"
                    ),
                    provenance=provenance_from_table(_WARE, rows=0, newest=None),
                )
            },
            scope=scope,
            summary=[f"No stored {metric} history for {scope_type}:{scope_id} in that window."],
            counts={"points": 0},
        )
    truncated = len(rows) > limit
    rows = rows[:limit]
    series = [
        {
            "ts": datetime.fromtimestamp(int(b) / 1000, tz=UTC).isoformat(),
            "value": round(float(v), 3),
            "n_samples": int(n),
        }
        for b, v, n in rows
    ]
    newest = datetime.fromisoformat(series[-1]["ts"])
    notes = [x for x in (mdef.proxy_note, mdef.lag_note) if x]
    if truncated:
        notes.append(f"series truncated to the first {limit} buckets; narrow the window")
    values = [p["value"] for p in series]
    section = Section(
        provenance=[
            provenance_from_table(_WARE, rows=sum(p["n_samples"] for p in series), newest=newest)
        ],
        data={
            "metric": metric,
            "scope_type": scope_type,
            "scope_id": scope_id,
            "unit": mdef.unit,
            "bucket": bucket,
            "agg": agg,
            "window": {"start": t_start.isoformat(), "end": t_end.isoformat()},
            "series": series,
            "row_count": len(series),
            "truncated": truncated,
        },
        notes=notes,
    )
    summary = [
        f"{metric} {scope_type}:{scope_id}, {agg} per {bucket}: {len(series)} point(s) from "
        f"{series[0]['ts']} to {series[-1]['ts']}; latest {series[-1]['value']:g} {mdef.unit}, "
        f"min {min(values):g}, max {max(values):g}."
    ]
    return build_answer(
        "history_query",
        {"history": section},
        scope=scope,
        summary=summary,
        counts={"points": len(series)},
    )
