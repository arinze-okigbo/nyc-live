"""Semantic tools: agent questions answered as `SemanticAnswer` (sections / Missing / provenance)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from nyc_live.services import semantic as sem
from nyc_live.services.semantic.history import Agg, Bucket
from nyc_live.services.semantic.metrics import METRICS_BY_NAME, ScopeType
from nyc_live.services.semantic.transit import TransitMode
from nyc_live.services.semantic.types import SemanticAnswer
from nyc_mcp._helpers import GetServices, aware, legacy_feed_health

BOROUGH_TEXT = "MANHATTAN, BROOKLYN, QUEENS, BRONX or STATEN ISLAND (case-insensitive)"

SHAPE_TEXT = (
    "Returns a SemanticAnswer: `summary` (short lines, every number also appears in "
    "`sections`), `sections` (name -> either a Section with `data`, `notes` and `provenance`, "
    'or a Missing with `kind="missing"`, `feed`, `reason`, `message`), `provenance` (every '
    "feed or warehouse table used: feed, status, fetched_at, stale_after, record_count), "
    "`counts`, `scope`, `asked_at`."
)

FRESHNESS_TEXT = (
    'Freshness is per input: a provenance `status` of "stale" means the last good snapshot '
    'was used (see its `fetched_at`); "error" or "not_configured" inputs show up as Missing '
    "sections, never as zeros. Always report Missing sections and stale inputs to the user."
)


def metric_catalog_text() -> str:
    return "; ".join(
        f"{m.name} ({m.unit}, {m.cadence}, scopes: {'/'.join(m.scopes)})"
        for m in METRICS_BY_NAME.values()
    )


def dump_answer(answer: SemanticAnswer) -> dict[str, Any]:
    return answer.model_dump(mode="json")


def register_semantic_tools(mcp: FastMCP, get: GetServices) -> None:
    @mcp.tool(
        description=(
            "Answers 'what is happening in NYC right now?' with one section per domain "
            "(transit, weather, service requests, bikes, events and so on; see "
            "`data_catalog`) for the whole city or one borough. "
            f"Input: `borough` optional, {BOROUGH_TEXT}. {SHAPE_TEXT} {FRESHNESS_TEXT} "
            "Failure modes: a down or unconfigured feed becomes a Missing section; an "
            'invalid borough is a tool error. Example: city_now(borough="BROOKLYN").'
        )
    )
    async def city_now(*, borough: str | None = None) -> dict[str, Any]:
        try:
            return dump_answer(await sem.city_now(get(), borough=borough))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        description=(
            "Answers 'what changed recently?': what appeared, started or cleared in the "
            "last `minutes` (default 60, or since an exact ISO-8601 `since` time, which "
            "overrides `minutes`; naive times are read as UTC), optionally for one "
            f"`borough` ({BOROUGH_TEXT}). {SHAPE_TEXT} {FRESHNESS_TEXT} Failure modes: "
            "sections that need unavailable inputs (a down feed, no warehouse) are Missing "
            "with the reason given; a bad window or borough is a tool error. "
            'Example: what_changed(minutes=120, borough="MANHATTAN").'
        )
    )
    async def what_changed(
        *, minutes: int = 60, since: datetime | None = None, borough: str | None = None
    ) -> dict[str, Any]:
        try:
            ans = await sem.what_changed(
                get(), since=aware(since), minutes=minutes, borough=borough
            )
            return dump_answer(ans)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        description=(
            "Answers 'what is live around this point?': live data from every feed with "
            "located records within `radius_m` metres (default 800) of `lat`/`lon`, nearest "
            "first in each section with small capped lists and totals in `counts`. "
            f"{SHAPE_TEXT} {FRESHNESS_TEXT} Failure modes: invalid coordinates or radius "
            "are tool errors; feeds that are down are Missing (never reported as zero). "
            "Example: near_me(lat=40.758, lon=-73.9855, radius_m=500)."
        )
    )
    async def near_me(*, lat: float, lon: float, radius_m: float = 800.0) -> dict[str, Any]:
        try:
            return dump_answer(await sem.near_me(get(), lat=lat, lon=lon, radius_m=radius_m))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        description=(
            "Answers 'how is transit running?': per-line subway status, LIRR / Metro-North "
            "and NYC Ferry status, and bus availability from live feeds. `mode` is one of "
            '"all" (default), "subway", "rail", "ferry", "bus"; `line` optionally narrows '
            'to one route id such as "A" or "6". Subway delay is reported as a headway '
            "(service-gap) proxy, not minutes late: read each section's `notes`. "
            f"{SHAPE_TEXT} {FRESHNESS_TEXT} Failure modes: feeds that are down "
            "or unconfigured (bus needs MTA_BUS_TIME_API_KEY) are Missing with the reason; "
            'invalid inputs are tool errors. Example: transit_status(mode="subway", line="A").'
        )
    )
    async def transit_status(
        *, mode: TransitMode = "all", line: str | None = None
    ) -> dict[str, Any]:
        try:
            return dump_answer(await sem.transit_status(get(), mode=mode, line=line))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        description=(
            "Answers 'how crowded is it here?': camera-detection density (people and "
            "vehicles per sampled frame, counts only, no imagery stored) near a named "
            "`place` (station, neighborhood, camera or Citi Bike name, resolved for you) "
            "or near `lat`/`lon`, within `radius_m` metres (default 400), compared with the "
            "usual level for this hour of the week. Detections in a camera's view are a "
            f"proxy for crowding, not a headcount (see `notes`). {SHAPE_TEXT} "
            f"{FRESHNESS_TEXT} Failure modes: Missing with the reason when the "
            "name matches nothing (`place_not_resolved`), no camera is in range "
            "(`no_coverage`), there is no baseline yet (`insufficient_history`) or there is "
            'no warehouse (`no_store`). Give either `place` or `lat`+`lon`. Example: crowd_level(place="Times Sq-42 St").'
        )
    )
    async def crowd_level(
        *,
        place: str | None = None,
        lat: float | None = None,
        lon: float | None = None,
        radius_m: float = 400.0,
    ) -> dict[str, Any]:
        try:
            ans = await sem.crowd_level(get(), place=place, lat=lat, lon=lon, radius_m=radius_m)
            return dump_answer(ans)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        description=(
            "Answers 'is this unusual?': compares current values with the same-slot "
            "baseline (hour-of-week for hourly metrics, day-of-week for daily ones, over "
            "the last 8 weeks) and flags large deviations. `metric` optionally names one "
            f"metric (default: check all); `borough` optionally narrows ({BOROUGH_TEXT}). "
            "`at` (ISO-8601, naive = UTC) switches to historical mode: the stored values "
            "for the hour or day containing `at` are judged against the 8 weeks before "
            "it, from the warehouse alone (e.g. 'was last Sunday's crash count unusual?'). "
            f"Valid metrics: {metric_catalog_text()}. {SHAPE_TEXT} {FRESHNESS_TEXT} "
            "Failure modes: metrics without enough history are Missing with "
            "`insufficient_history` (at least 6 matching samples are required), not "
            "reported as normal; `no_store` without a warehouse; an unknown metric or "
            'borough is a tool error. Example: is_it_unusual(metric="subway.alerts_active").'
        )
    )
    async def is_it_unusual(
        *, metric: str | None = None, borough: str | None = None, at: datetime | None = None
    ) -> dict[str, Any]:
        try:
            ans = await sem.is_it_unusual(get(), metric=metric, borough=borough, at=aware(at))
            return dump_answer(ans)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        description=(
            "Typed time series from the collected warehouse history; takes no SQL. "
            "Returns a bucketed series of one `metric` for one scope. `scope_type` is one "
            'of "city" (default, scope_id "nyc"), "borough" (scope_id like "BROOKLYN"), '
            '"nta" (2020 NTA code like "MN0502"), "route" (GTFS route id like "A"), '
            '"agency" ("lirr" or "metro_north"), "borough_category" ("BROOKLYN|Noise - '
            'Residential"), "camera" (camera id). `start`/`end` are ISO-8601 (naive = UTC; '
            'omitted bounds use the semantic layer default window); `bucket` is "hour" (default), "day" or "week"; `agg` '
            'is "avg" (default), "sum", "min", "max", "count" or "median"; `limit` caps '
            f"rows (default 500, server max 2000). Valid metrics: {metric_catalog_text()}. "
            f"{SHAPE_TEXT} {FRESHNESS_TEXT} Failure modes: a metric/scope combination the "
            "metric does not support, an unknown metric, a bad window or a span over 400 "
            "days is a tool error; Missing with `no_store` or `insufficient_history` when "
            "no samples are stored yet. Replaces query_warehouse. "
            'Example: history_query(metric="citibike.bikes_available", scope_type="city", '
            'bucket="hour", agg="avg", limit=48).'
        )
    )
    async def history_query(
        *,
        metric: str,
        scope_type: ScopeType = "city",
        scope_id: str = "nyc",
        start: datetime | None = None,
        end: datetime | None = None,
        bucket: Bucket = "hour",
        agg: Agg = "avg",
        limit: int = 500,
    ) -> dict[str, Any]:
        try:
            ans = sem.history_query(
                get(),
                metric=metric,
                scope_type=scope_type,
                scope_id=scope_id,
                start=aware(start),
                end=aware(end),
                bucket=bucket,
                agg=agg,
                limit=limit,
            )
            return dump_answer(ans)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        description=(
            "Answers 'what data does nyc-live have, and how good is it?': every feed, "
            "metric and warehouse table with its coverage, cadence (TTL) and current "
            "freshness. Takes no inputs; call it before choosing metrics for "
            f"`history_query` or `is_it_unusual`. {SHAPE_TEXT} {FRESHNESS_TEXT} Failure "
            "modes: warehouse coverage is Missing with `no_store` when the DuckDB file "
            "cannot be opened; feeds nobody has called yet may report `never_fetched`. Example: data_catalog()."
        )
    )
    async def data_catalog() -> dict[str, Any]:
        try:
            return dump_answer(sem.data_catalog(get()))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        description=(
            "Health of every feed and the warehouse as a SemanticAnswer, one section per "
            "feed with its status, last success, last error and consecutive failures. "
            "`refresh` (default false) fetches every feed first, respecting TTLs; false "
            "reads cached state only and fetches nothing. Call this first when another tool "
            f"returns Missing sections or an error status. {SHAPE_TEXT} {FRESHNESS_TEXT} "
            "Failure modes: unconfigured key-gated feeds report `not_configured`; a "
            "refresh can be slow when upstreams time out. Backward compatible: the pre-0.3 keys "
            "`checked_at`, `store` and `feeds` are still returned alongside the SemanticAnswer "
            "keys. Example: feed_health(refresh=true)."
        )
    )
    async def feed_health(*, refresh: bool = False) -> dict[str, Any]:
        try:
            answer = dump_answer(await sem.feed_health_report(get(), refresh=refresh))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        # Additive over the pre-0.3 shape: legacy keys {checked_at, store, feeds} keep their
        # meaning (taken after any refresh) and the SemanticAnswer keys sit beside them.
        return {**legacy_feed_health(get()), **answer}
