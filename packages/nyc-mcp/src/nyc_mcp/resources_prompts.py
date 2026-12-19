"""MCP resources (`nyc://...`) and prompts that drive the semantic tools."""

from __future__ import annotations

import json

from fastmcp import FastMCP

from nyc_live.services import semantic as sem
from nyc_mcp._helpers import GetServices

REPORT_RULES = (
    "Report each section's freshness honestly: cite its provenance (feed, fetched_at, "
    'status) and say so when a status is "stale". State every Missing section plainly '
    "with its feed and reason; never fill a gap with a guess or a zero."
)


def register_resources(mcp: FastMCP, get: GetServices) -> None:
    @mcp.resource(
        "nyc://now",
        name="city_now",
        description="city_now() as JSON: what is happening in NYC right now (SemanticAnswer).",
        mime_type="application/json",
    )
    async def now_resource() -> str:
        return json.dumps((await sem.city_now(get())).model_dump(mode="json"))

    @mcp.resource(
        "nyc://borough/{name}/brief",
        name="borough_brief",
        description=(
            "city_now(borough=name) as JSON. `name` is MANHATTAN, BROOKLYN, QUEENS, BRONX or "
            "STATEN ISLAND (URL-encode the space)."
        ),
        mime_type="application/json",
    )
    async def borough_brief(name: str) -> str:
        return json.dumps((await sem.city_now(get(), borough=name)).model_dump(mode="json"))

    @mcp.resource(
        "nyc://catalog",
        name="data_catalog",
        description="data_catalog() as JSON: every feed, metric and table with coverage.",
        mime_type="application/json",
    )
    def catalog_resource() -> str:
        return json.dumps(sem.data_catalog(get()).model_dump(mode="json"))


def register_prompts(mcp: FastMCP) -> None:
    @mcp.prompt(description="Morning brief for NYC or one borough, with honest freshness.")
    def morning_brief(borough: str | None = None) -> str:
        scope = f"for {borough}" if borough else "for the whole city"
        arg = f'borough="{borough}"' if borough else ""
        return (
            f"Give me a morning brief {scope}. Call city_now({arg}), transit_status() and "
            f"is_it_unusual({arg}). Lead with the most important changes, then transit, then "
            f"anything unusual versus normal for this hour. {REPORT_RULES} List Missing "
            "items in a final 'Not available' section."
        )

    @mcp.prompt(description="Check the commute between two places.")
    def commute_check(origin: str, destination: str) -> str:
        return (
            f"Check my commute from {origin} to {destination}. First call "
            f'resolve_place(query="{origin}") and resolve_place(query="{destination}"); if '
            "either is not_resolved, say so and ask for a clearer name. Then call "
            "transit_status() for the lines serving both places and what_changed(minutes=60) "
            f"for recent disruptions. Say which lines look affected. {REPORT_RULES}"
        )

    @mcp.prompt(description="Scout permitted events and street closures.")
    def event_scout(borough: str | None = None, hours: int = 24) -> str:
        where = f'borough="{borough}"' if borough else ""
        scope = f"in {borough}" if borough else "across NYC"
        return (
            f"Scout events {scope} over the next {hours} hours. Call permitted_events({where}), "
            f"street_closures({where}) and what_changed(minutes={hours * 60}{', ' + where if where else ''}). "
            f"Keep only events starting within {hours} hours, note which have street closures, "
            f"and flag anything that changed recently. {REPORT_RULES}"
        )

    @mcp.prompt(description="What is happening in NYC right now, and is any of it unusual?")
    def whats_happening() -> str:
        return (
            "What is happening in NYC right now, and is any of it unusual? Call city_now() "
            "and is_it_unusual(). Summarise each section of city_now, then the unusual "
            "findings. For every section you cite, give its provenance: feed, fetched_at and "
            "status. State each Missing section plainly with its reason (for example a feed "
            "that is down or not configured, or insufficient history for a baseline). "
            "Do not call a metric normal unless is_it_unusual actually compared it. " + REPORT_RULES
        )
