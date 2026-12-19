"""Raw tools for the Phase 2 feeds, plus the query_warehouse deprecation and doc rules.

Registries use `StaticAdapter` records from conftest (synthetic, hand-built inputs).
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx
from fastmcp import Client

from nyc_live.config import Settings
from nyc_live.contracts import FeedName
from nyc_live.services import places
from nyc_live.services.semantic.types import Provenance
from nyc_live.store import Store
from nyc_mcp.server import TOOL_NAMES, create_server
from tests.mcp.conftest import TIMES_SQ, phase2_services

ENVELOPE_KEYS = {
    "feed",
    "status",
    "fetched_at",
    "stale_after",
    "records",
    "error",
    "query",
    "total_before_filter",
    "truncated",
    "upstream_generated_at",
}


async def call(mcp: Client, name: str, **args: Any) -> dict[str, Any]:
    result = await mcp.call_tool(name, args)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


# (tool, args, feed value) for every raw tool that returns an envelope
RAW: list[tuple[str, dict[str, Any], str]] = [
    ("elevator_outages", {}, "mta_elevator_outages"),
    ("air_quality", {}, "air_quality"),
    ("restaurant_inspections", {}, "dohmh_inspections"),
    ("traffic_events_511", {}, "ny511_events"),
    ("rail_trips", {"agency": "lirr"}, "lirr"),
    ("rail_trips", {"agency": "metro_north"}, "metro_north"),
    ("commuter_rail_alerts", {}, "commuter_rail_alerts"),
    ("ferry_trips", {}, "nyc_ferry"),
    ("collisions", {}, "collisions"),
    ("permitted_events", {}, "permitted_events"),
    ("street_closures", {}, "street_closures"),
]


@pytest.mark.parametrize(("tool", "args", "feed"), RAW)
async def test_raw_tool_returns_envelope(
    mcp_phase2: Client, tool: str, args: dict[str, Any], feed: str
) -> None:
    out = await call(mcp_phase2, tool, **args)
    assert set(out) == ENVELOPE_KEYS
    assert out["feed"] == feed
    assert out["status"] == "fresh"
    assert out["records"] and out["error"] is None
    assert out["fetched_at"] and out["stale_after"]


@pytest.mark.parametrize(("tool", "args", "feed"), RAW)
async def test_raw_tool_down_feed_is_error_envelope(
    cam_settings: Settings,
    client: httpx.AsyncClient,
    store: Store,
    mock: respx.MockRouter,
    tool: str,
    args: dict[str, Any],
    feed: str,
) -> None:
    svc = phase2_services(cam_settings, client, store, down={FeedName(feed)})
    async with Client(create_server(svc)) as mcp:
        out = await call(mcp, tool, **args)
    assert out["status"] == "error"
    assert out["records"] == []
    assert out["error"]["kind"] == "upstream_http"
    assert out["error"]["feed"] == feed


@pytest.mark.parametrize(("tool", "args", "feed"), RAW)
async def test_raw_tool_not_configured_feed(
    cam_settings: Settings,
    client: httpx.AsyncClient,
    store: Store,
    mock: respx.MockRouter,
    tool: str,
    args: dict[str, Any],
    feed: str,
) -> None:
    svc = phase2_services(cam_settings, client, store, unconfigured={FeedName(feed)})
    async with Client(create_server(svc)) as mcp:
        out = await call(mcp, tool, **args)
    assert out["status"] == "error"
    assert out["records"] == []
    assert out["error"]["kind"] == "not_configured"


async def test_feed_missing_from_registry_is_not_configured_not_a_crash(
    mcp: Client,
) -> None:
    # the default `mcp` registry has no Phase 2 feeds registered
    out = await call(mcp, "air_quality")
    assert out["status"] == "error"
    assert out["error"]["kind"] == "not_configured"
    assert "not registered" in out["error"]["message"]
    assert out["records"] == []


async def test_elevator_station_filter(mcp_phase2: Client) -> None:
    out = await call(mcp_phase2, "elevator_outages", station="times sq")
    assert [r["equipment_id"] for r in out["records"]] == ["EL1"]
    assert out["total_before_filter"] == 2
    assert (await call(mcp_phase2, "elevator_outages", station="nowhere"))["records"] == []


async def test_restaurant_inspections_geo_filter_and_limit(mcp_phase2: Client) -> None:
    out = await call(
        mcp_phase2, "restaurant_inspections", lat=TIMES_SQ[0], lon=TIMES_SQ[1], radius_m=300
    )
    assert [r["camis"] for r in out["records"]] == ["1"]
    assert out["records"][0]["distance_m"] < 300
    assert out["total_before_filter"] == 2
    assert out["query"]["radius_m"] == 300
    capped = await call(mcp_phase2, "restaurant_inspections", limit=1)
    assert len(capped["records"]) == 1
    assert capped["truncated"] is True and capped["total_before_filter"] == 2


async def test_traffic_events_geo_filter(mcp_phase2: Client) -> None:
    out = await call(mcp_phase2, "traffic_events_511", lat=40.7033, lon=-74.0170, radius_m=500)
    assert [r["id"] for r in out["records"]] == ["e2"]


async def test_rail_trips_select_agency_and_cap(mcp_phase2: Client) -> None:
    assert (await call(mcp_phase2, "rail_trips", agency="lirr"))["records"][0]["agency"] == "lirr"
    mn = await call(mcp_phase2, "rail_trips", agency="metro_north")
    assert mn["records"][0]["agency"] == "metro_north"
    ferries = await call(mcp_phase2, "ferry_trips", limit=1)
    assert len(ferries["records"]) == 1 and ferries["truncated"] is True
    assert ferries["total_before_filter"] == 2


async def test_rail_trips_rejects_other_agencies(mcp_phase2: Client) -> None:
    result = await mcp_phase2.call_tool("rail_trips", {"agency": "nyc_ferry"}, raise_on_error=False)
    assert result.is_error
    result = await mcp_phase2.call_tool("rail_trips", {}, raise_on_error=False)
    assert result.is_error  # agency is required


async def test_collisions_borough_and_geo(mcp_phase2: Client) -> None:
    bk = await call(mcp_phase2, "collisions", borough="brooklyn")
    assert sorted(r["collision_id"] for r in bk["records"]) == ["c2", "c3"]
    assert bk["total_before_filter"] == 3
    near = await call(mcp_phase2, "collisions", lat=TIMES_SQ[0], lon=TIMES_SQ[1], radius_m=500)
    assert [r["collision_id"] for r in near["records"]] == ["c1"]  # ungeocoded c3 dropped
    both = await call(mcp_phase2, "collisions", borough="BROOKLYN", lat=40.68, lon=-73.97)
    assert [r["collision_id"] for r in both["records"]] == ["c2"]


async def test_permitted_events_borough_and_limit(mcp_phase2: Client) -> None:
    q = await call(mcp_phase2, "permitted_events", borough="QUEENS", limit=1)
    assert len(q["records"]) == 1 and q["truncated"] is True
    assert q["total_before_filter"] == 3
    m = await call(mcp_phase2, "permitted_events", borough="Manhattan")
    assert [r["event_id"] for r in m["records"]] == ["p1"]
    assert m["truncated"] is False


async def test_street_closures_geo_borough(mcp_phase2: Client) -> None:
    out = await call(mcp_phase2, "street_closures", lat=TIMES_SQ[0], lon=TIMES_SQ[1], radius_m=800)
    assert [r["id"] for r in out["records"]] == ["s1"]
    bk = await call(mcp_phase2, "street_closures", borough="BROOKLYN")
    assert [r["id"] for r in bk["records"]] == ["s2"]


async def test_lat_without_lon_is_a_tool_error(mcp_phase2: Client) -> None:
    result = await mcp_phase2.call_tool("collisions", {"lat": 40.7}, raise_on_error=False)
    assert result.is_error
    assert "lat and lon must be given together" in "".join(
        getattr(c, "text", "") for c in result.content
    )


# --------------------------------------------------------------------- places (stubs)


def match(**kw: Any) -> places.PlaceMatch:
    base: dict[str, Any] = {
        "query": "Times Square",
        "name": "Times Sq-42 St",
        "kind": "subway_station",
        "method": "exact",
        "score": 1.0,
        "lat": 40.7553,
        "lon": -73.9875,
        "borough": "MANHATTAN",
        "nta": "MN0501",
        "nta_name": "Midtown-Times Square",
        "suggested_radius_m": 400.0,
    }
    return places.PlaceMatch(**(base | kw))  # synthetic PlaceMatch for the tool wrapper test


def prov(status: str = "fresh") -> Provenance:
    return Provenance(
        feed="boundaries",
        status=status,  # type: ignore[arg-type]
        record_count=0 if status != "fresh" else 5,
        error=None if status == "fresh" else "upstream_http: down",
    )


async def test_locate_returns_place_match(
    mcp_phase2: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[float, float]] = []

    async def fake(_svc: Any, lat: float, lon: float) -> Any:
        seen.append((lat, lon))
        return match(kind="point", method="coordinates"), [prov()]

    monkeypatch.setattr(places, "locate_point", fake)
    out = await call(mcp_phase2, "locate", lat=40.7553, lon=-73.9875)
    assert seen == [(40.7553, -73.9875)]
    assert out["status"] == "ok"
    assert out["match"]["borough"] == "MANHATTAN" and out["match"]["nta"] == "MN0501"
    assert out["provenance"][0]["feed"] == "boundaries"


async def test_locate_outside_nyc_is_a_clear_error(
    mcp_phase2: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(_svc: Any, _lat: float, _lon: float) -> Any:
        return None, [prov()]

    monkeypatch.setattr(places, "locate_point", fake)
    result = await mcp_phase2.call_tool("locate", {"lat": 41.5, "lon": -75.0}, raise_on_error=False)
    assert result.is_error
    assert "not inside any NYC borough" in "".join(getattr(c, "text", "") for c in result.content)


async def test_locate_with_boundaries_down_is_not_reported_as_outside_nyc(
    mcp_phase2: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(_svc: Any, _lat: float, _lon: float) -> Any:
        return None, [prov("error")]

    monkeypatch.setattr(places, "locate_point", fake)
    out = await call(mcp_phase2, "locate", lat=40.7, lon=-74.0)
    assert out["status"] == "error" and out["match"] is None
    assert "boundaries" in out["error"] and "outside" not in out["error"]


async def test_resolve_place_statuses(mcp_phase2: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    queries: list[tuple[str, int]] = []
    result: dict[str, Any] = {"matches": [match()], "prov": [prov()]}

    async def fake(_svc: Any, query: str, *, limit: int = 5) -> Any:
        queries.append((query, limit))
        return result["matches"], result["prov"]

    monkeypatch.setattr(places, "resolve_place", fake)
    out = await call(mcp_phase2, "resolve_place", query="Times Square")
    assert queries == [("Times Square", 5)]
    assert out["status"] == "resolved"
    assert out["matches"][0]["name"] == "Times Sq-42 St"
    assert out["provenance"][0]["feed"] == "boundaries"

    result.update(matches=[], prov=[prov()])
    assert (await call(mcp_phase2, "resolve_place", query="12 Main St"))["status"] == "not_resolved"
    result.update(matches=[], prov=[prov("error")])
    assert (await call(mcp_phase2, "resolve_place", query="x"))["status"] == "error"

    bad = await mcp_phase2.call_tool("resolve_place", {"query": "  "}, raise_on_error=False)
    assert bad.is_error


# --------------------------------------------------------------------- deprecation


async def test_query_warehouse_still_runs_select_and_carries_deprecation(
    mcp: Client, store: Store
) -> None:
    out = await call(mcp, "query_warehouse", sql="SELECT 1 AS one, 'a' AS letter")
    # envelope shape unchanged ...
    assert set(out) >= ENVELOPE_KEYS
    assert out["status"] == "fresh" and out["feed"] == "warehouse"
    rec = out["records"][0]
    assert rec["columns"] == ["one", "letter"] and rec["rows"] == [[1, "a"]]
    # ... plus the deprecation notice (added to the dumped dict, not the frozen model)
    assert out["deprecation"]["replacement"] == "history_query"
    assert out["deprecation"]["removal_version"] == "0.4"
    assert "no earlier than v0.4" in out["deprecation"]["message"]


async def test_query_warehouse_errors_also_carry_deprecation(mcp: Client) -> None:
    out = await call(mcp, "query_warehouse", sql="DROP TABLE cameras")
    assert out["status"] == "error"
    assert out["deprecation"]["replacement"] == "history_query"


async def test_deprecated_tool_descriptions(mcp: Client) -> None:
    tools = {t.name: t for t in await mcp.list_tools()}
    qw = tools["query_warehouse"].description or ""
    assert qw.startswith("DEPRECATED (removed no earlier than v0.4): use history_query.")
    assert (tools["feed_health_v0"].description or "").startswith("DEPRECATED")


# --------------------------------------------------------------------- doc rules


async def test_every_tool_has_a_long_description_with_an_example(mcp: Client) -> None:
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == set(TOOL_NAMES), set(tools) ^ set(TOOL_NAMES)
    for name, tool in tools.items():
        desc = tool.description or ""
        assert len(desc) > 200, (name, len(desc))
        assert "Example:" in desc, name
        assert f"{name}(" in desc.split("Example:")[-1], name
