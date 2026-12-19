"""data_catalog / feed_health_report (lane D): what nyc-live knows and how healthy it is."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Any

from nyc_live.contracts import WAREHOUSE_READ_ONLY_TABLES, FeedHealth, FeedName, now_utc
from nyc_live.feeds import ADAPTER_SPECS
from nyc_live.services.registry import Services
from nyc_live.services.semantic.metrics import METRICS
from nyc_live.services.semantic.types import (
    Missing,
    Provenance,
    ProvenanceStatus,
    Section,
    SemanticAnswer,
    build_answer,
    provenance_from_health,
    provenance_from_table,
)

STATUSES: tuple[ProvenanceStatus, ...] = (
    "fresh",
    "stale",
    "error",
    "not_configured",
    "never_fetched",
)

KEY_ENV: dict[FeedName, str] = {
    FeedName.MTA_BUS: "MTA_BUS_TIME_API_KEY",
    FeedName.NY511_CAMERAS: "NY511_API_KEY",
}

TOOLS: tuple[tuple[str, str], ...] = (
    ("city_now", "City-wide snapshot: weather, transit, bikes, 311, events in one answer."),
    ("what_changed", "What appeared or cleared since a time (alerts, closures, outages)."),
    ("near_me", "Everything live near a place or coordinate."),
    ("transit_status", "Per-line subway, rail, ferry, bus and elevator service status."),
    ("crowd_level", "Camera-detected crowd and traffic level for a place."),
    ("is_it_unusual", "Compare a metric now against its same-slot historical baseline."),
    ("history_query", "Stored metric history for a scope over a window."),
    ("feed_health", "Per-feed freshness, errors and failure counts."),
    ("data_catalog", "This catalog: feeds, metrics, warehouse tables and tools."),
)


def _health_by_feed(services: Services) -> dict[FeedName, FeedHealth]:
    return {h.feed: h for h in services.registry.health()}


def _from_epoch(v: Any) -> datetime | None:
    return datetime.fromtimestamp(float(v), UTC) if v is not None else None


def _ts(v: Any) -> str | None:
    return v.isoformat() if isinstance(v, datetime) else None


def _feeds_section(services: Services, asked_at: datetime) -> Section:
    health = _health_by_feed(services)
    entries: list[dict[str, Any]] = []
    provs: list[Provenance] = []
    for spec in ADAPTER_SPECS:
        h = health.get(spec.feed)
        key = KEY_ENV.get(spec.feed)
        base: dict[str, Any] = {
            "feed": spec.feed.value,
            "owner": spec.owner,
            "needs_key": key is not None,
            "key_env": key,
        }
        if h is None:
            entries.append(
                {
                    **base,
                    "registered": False,
                    "configured": False,
                    "status": "not_configured",
                    "ttl_s": None,
                    "last_ok_at": None,
                    "record_count": None,
                }
            )
            provs.append(
                Provenance(
                    feed=spec.feed.value,
                    status="not_configured",
                    record_count=0,
                    error="not registered in this process",
                )
            )
            continue
        p = provenance_from_health(h)
        provs.append(p)
        entries.append(
            {
                **base,
                "registered": True,
                "configured": h.configured,
                "status": p.status,
                "ttl_s": h.ttl_s,
                "last_ok_at": _ts(h.last_ok_at),
                "record_count": h.record_count,
            }
        )
    by_status = Counter(e["status"] for e in entries)
    return Section(
        provenance=provs,
        data={
            "feeds": entries,
            "total": len(entries),
            "by_status": {s: by_status.get(s, 0) for s in STATUSES},
        },
        notes=[
            "never_fetched means no request has been made yet in this process, not a failure.",
        ],
    )


def _metric_row(m: Any, samples: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "name": m.name,
        "unit": m.unit,
        "cadence": m.cadence,
        "scopes": list(m.scopes),
        "source_feed": m.source_feed.value,
        "description": m.description,
        "proxy_note": m.proxy_note,
        "lag_note": m.lag_note,
        "samples": samples,
    }


def _metrics_section(services: Services) -> Section | Missing:
    store = services.store
    if store is None:
        # The definitions are static and always answerable; only sample coverage is unknown.
        return Section(
            provenance=[
                provenance_from_table(
                    "metric_samples",
                    rows=0,
                    newest=None,
                    error="no_store: the DuckDB warehouse could not be opened",
                )
            ],
            data={
                "metrics": [_metric_row(m, None) for m in METRICS],
                "metrics_total": len(METRICS),
                "samples_total": None,
                "unknown_metrics_in_store": None,
            },
            notes=["Warehouse unavailable: `samples` is null (coverage unknown), not zero."],
        )
    try:
        # Fixed statement over `Store.metric_relation()` (table + lock-free spool), so it
        # goes through `execute`, not the user-SQL guard that rejects read_parquet.
        stat_rows = store.execute(
            "SELECT metric, count(*) AS n, epoch(min(ts)) AS oldest, epoch(max(ts)) AS newest "
            f"FROM {store.metric_relation()} GROUP BY metric"
        )
    except Exception as exc:
        return Missing(
            feed="warehouse:metric_samples",
            reason="internal",
            message=f"metric_samples query failed: {type(exc).__name__}: {exc}",
        )
    stats = {r[0]: (int(r[1]), _from_epoch(r[2]), _from_epoch(r[3])) for r in stat_rows}
    rows: list[dict[str, Any]] = []
    for m in METRICS:
        n, oldest, newest = stats.get(m.name, (0, None, None))
        rows.append(_metric_row(m, {"rows": n, "oldest_ts": _ts(oldest), "newest_ts": _ts(newest)}))
    total = sum(n for n, _, _ in stats.values())
    newest_all = max((v[2] for v in stats.values() if v[2] is not None), default=None)
    return Section(
        provenance=[provenance_from_table("metric_samples", rows=total, newest=newest_all)],
        data={
            "metrics": rows,
            "metrics_total": len(rows),
            "samples_total": total,
            "unknown_metrics_in_store": sorted(set(stats) - {m.name for m in METRICS}),
        },
        notes=["Samples are stored at the start of each metric's hour or day bucket (UTC)."],
    )


def _tables_section(services: Services) -> Section | Missing:
    store = services.store
    if store is None:
        return Missing(
            feed=None,
            reason="no_store",
            message="The DuckDB warehouse could not be opened; table row counts are unknown.",
        )
    entries: list[dict[str, Any]] = []
    provs: list[Provenance] = []
    for table in WAREHOUSE_READ_ONLY_TABLES:
        try:
            n = int(store.query_readonly(f"SELECT count(*) AS n FROM {table}").rows[0][0])
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            entries.append({"table": table, "rows": None, "error": err})
            provs.append(provenance_from_table(table, rows=0, newest=None, error=err))
            continue
        entries.append({"table": table, "rows": n})
        provs.append(provenance_from_table(table, rows=n, newest=None))
    return Section(
        provenance=provs,
        data={"tables": entries, "tables_total": len(entries)},
        notes=["Queryable read-only through query_warehouse."],
    )


def _tools_section(asked_at: datetime) -> Section:
    return Section(
        provenance=[
            Provenance(
                feed="static:semantic_tools",
                status="fresh",
                fetched_at=asked_at,
                record_count=len(TOOLS),
            )
        ],
        data={
            "tools": [{"tool": n, "purpose": p} for n, p in TOOLS],
            "tools_total": len(TOOLS),
        },
        notes=["Static list; not derived from a feed."],
    )


def data_catalog(services: Services) -> SemanticAnswer:
    """Every feed, metric and warehouse table nyc-live knows, with coverage and freshness."""
    asked_at = now_utc()
    feeds = _feeds_section(services, asked_at)
    sections: dict[str, Section | Missing] = {
        "feeds": feeds,
        "metrics": _metrics_section(services),
        "tables": _tables_section(services),
        "tools": _tools_section(asked_at),
    }
    by = feeds.data["by_status"]
    summary = [
        f"{feeds.data['total']} feeds known: " + ", ".join(f"{by[s]} {s}" for s in STATUSES) + "."
    ]
    counts = {"feeds": feeds.data["total"], "tools": len(TOOLS)}
    m = sections["metrics"]
    if isinstance(m, Section) and m.data["samples_total"] is None:
        summary.append(f"{m.data['metrics_total']} metrics defined; sample coverage unknown.")
        counts["metrics"] = m.data["metrics_total"]
    elif isinstance(m, Section):
        summary.append(
            f"{m.data['metrics_total']} metrics defined, {m.data['samples_total']} samples stored."
        )
        counts["metrics"] = m.data["metrics_total"]
    else:
        summary.append("Metrics and samples: unavailable (no_store).")
    t = sections["tables"]
    if isinstance(t, Section):
        counts["tables"] = t.data["tables_total"]
        summary.append(f"{t.data['tables_total']} warehouse tables queryable.")
    else:
        summary.append("Warehouse tables: unavailable (no_store).")
    summary.append(f"{len(TOOLS)} semantic tools available.")
    return build_answer("data_catalog", sections, summary=summary, counts=counts, asked_at=asked_at)


async def feed_health_report(services: Services, *, refresh: bool = False) -> SemanticAnswer:
    """Per-feed status; `refresh=True` fetches every feed first (respecting TTLs)."""
    if refresh:
        await services.registry.refresh_all()
    asked_at = now_utc()
    health = _health_by_feed(services)
    entries: list[dict[str, Any]] = []
    provs: list[Provenance] = []
    error_lines: list[str] = []
    for spec in ADAPTER_SPECS:
        h = health.get(spec.feed)
        if h is None:
            p = Provenance(
                feed=spec.feed.value,
                status="not_configured",
                record_count=0,
                error="not registered in this process",
            )
            provs.append(p)
            entries.append(
                {
                    "feed": spec.feed.value,
                    "status": "not_configured",
                    "registered": False,
                    "consecutive_failures": 0,
                    "error_kind": None,
                    "error": p.error,
                    "record_count": None,
                    "last_ok_at": None,
                }
            )
            continue
        p = provenance_from_health(h)
        provs.append(p)
        kind = h.last_error.kind.value if h.last_error else None
        entries.append(
            {
                "feed": h.feed.value,
                "status": p.status,
                "registered": True,
                "consecutive_failures": h.consecutive_failures,
                "error_kind": kind,
                "error": p.error,
                "record_count": h.record_count,
                "last_ok_at": _ts(h.last_ok_at),
            }
        )
        if p.status == "error":
            error_lines.append(f"{h.feed.value} is in error ({kind}).")
    by = Counter(p.status for p in provs)
    by_status = {s: by.get(s, 0) for s in STATUSES}
    section = Section(
        provenance=provs,
        data={"feeds": entries, "by_status": by_status, "total": len(entries)},
        notes=[
            "never_fetched means no request has been made yet in this process, not a failure.",
            "Feeds not registered in this process are reported as not_configured.",
        ],
    )
    summary = [
        f"{len(entries)} feeds: " + ", ".join(f"{by_status[s]} {s}" for s in STATUSES) + ".",
        *error_lines,
    ]
    return build_answer(
        "feed_health",
        {"feeds": section},
        scope={"refresh": refresh},
        summary=summary,
        counts={"feeds": len(entries), **by_status},
        asked_at=asked_at,
    )
