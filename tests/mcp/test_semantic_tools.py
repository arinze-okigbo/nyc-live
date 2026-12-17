"""Semantic tools: registration, argument passing, ValueError mapping, JSON shape.

The semantic bodies are implemented in other lanes, so these tests monkeypatch the
`nyc_live.services.semantic` functions with fakes that return a small `SemanticAnswer`
built with `build_answer` (hand-built, labelled synthetic) and record the arguments.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from fastmcp import Client

from nyc_live.services import Services
from nyc_live.services import semantic as sem
from nyc_live.services.semantic.metrics import METRICS_BY_NAME
from nyc_live.services.semantic.types import (
    Missing,
    Provenance,
    Section,
    SemanticAnswer,
    build_answer,
)

FIXED = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def fake_answer(tool: str) -> SemanticAnswer:
    """Synthetic answer: one Section plus one Missing, enough to check the JSON shape."""
    prov = Provenance(
        feed="citibike", status="fresh", fetched_at=FIXED, stale_after=FIXED, record_count=2
    )
    return build_answer(
        tool,
        {
            "bikes": Section(provenance=[prov], data={"bikes_available": 5}),
            "air": Missing(feed="air_quality", reason="not_configured", message="no key"),
        },
        scope={"borough": None},
        summary=["5 bikes available"],
        counts={"bikes": 2},
        asked_at=FIXED,
    )


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None

    def make(self, name: str, *, is_async: bool) -> Any:
        def record(services: Services, **kwargs: Any) -> SemanticAnswer:
            assert isinstance(services, Services)
            self.calls.append((name, kwargs))
            if self.error is not None:
                raise self.error
            return fake_answer(name)

        async def arecord(services: Services, **kwargs: Any) -> SemanticAnswer:
            return record(services, **kwargs)

        return arecord if is_async else record


ASYNC_FNS = (
    "city_now",
    "what_changed",
    "near_me",
    "transit_status",
    "crowd_level",
    "is_it_unusual",
    "feed_health_report",
)
SYNC_FNS = ("history_query", "data_catalog")


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    r = Recorder()
    for name in ASYNC_FNS:
        monkeypatch.setattr(sem, name, r.make(name, is_async=True))
    for name in SYNC_FNS:
        monkeypatch.setattr(sem, name, r.make(name, is_async=False))
    return r


CASES: list[tuple[str, dict[str, Any], str, dict[str, Any]]] = [
    ("city_now", {}, "city_now", {"borough": None}),
    ("city_now", {"borough": "BROOKLYN"}, "city_now", {"borough": "BROOKLYN"}),
    (
        "what_changed",
        {},
        "what_changed",
        {"since": None, "minutes": 60, "borough": None},
    ),
    (
        "what_changed",
        {"minutes": 15, "since": "2026-09-08T10:00:00Z", "borough": "QUEENS"},
        "what_changed",
        {"since": datetime(2026, 9, 8, 10, 0, tzinfo=UTC), "minutes": 15, "borough": "QUEENS"},
    ),
    (
        "what_changed",
        {"since": "2026-09-08T10:00:00"},  # naive -> UTC
        "what_changed",
        {"since": datetime(2026, 9, 8, 10, 0, tzinfo=UTC), "minutes": 60, "borough": None},
    ),
    (
        "near_me",
        {"lat": 40.758, "lon": -73.9855},
        "near_me",
        {"lat": 40.758, "lon": -73.9855, "radius_m": 800.0},
    ),
    (
        "near_me",
        {"lat": 40.7, "lon": -74.0, "radius_m": 250},
        "near_me",
        {"lat": 40.7, "lon": -74.0, "radius_m": 250.0},
    ),
    ("transit_status", {}, "transit_status", {"mode": "all", "line": None}),
    (
        "transit_status",
        {"mode": "subway", "line": "A"},
        "transit_status",
        {"mode": "subway", "line": "A"},
    ),
    (
        "crowd_level",
        {"place": "Times Sq-42 St"},
        "crowd_level",
        {"place": "Times Sq-42 St", "lat": None, "lon": None, "radius_m": 400.0},
    ),
    (
        "crowd_level",
        {"lat": 40.7, "lon": -74.0, "radius_m": 100},
        "crowd_level",
        {"place": None, "lat": 40.7, "lon": -74.0, "radius_m": 100.0},
    ),
    ("is_it_unusual", {}, "is_it_unusual", {"metric": None, "borough": None, "at": None}),
    (
        "is_it_unusual",
        {"metric": "air.us_aqi", "borough": "BRONX"},
        "is_it_unusual",
        {"metric": "air.us_aqi", "borough": "BRONX", "at": None},
    ),
    (
        "is_it_unusual",
        {"metric": "collisions.crashes", "at": "2026-12-13T12:00:00"},
        "is_it_unusual",
        {
            "metric": "collisions.crashes",
            "borough": None,
            "at": datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
        },
    ),
    (
        "history_query",
        {"metric": "citibike.bikes_available"},
        "history_query",
        {
            "metric": "citibike.bikes_available",
            "scope_type": "city",
            "scope_id": "nyc",
            "start": None,
            "end": None,
            "bucket": "hour",
            "agg": "avg",
            "limit": 500,
        },
    ),
    (
        "history_query",
        {
            "metric": "subway.alerts_active",
            "scope_type": "route",
            "scope_id": "A",
            "start": "2026-09-01T00:00:00Z",
            "end": "2026-09-08T00:00:00Z",
            "bucket": "day",
            "agg": "max",
            "limit": 10,
        },
        "history_query",
        {
            "metric": "subway.alerts_active",
            "scope_type": "route",
            "scope_id": "A",
            "start": datetime(2026, 9, 1, tzinfo=UTC),
            "end": datetime(2026, 9, 8, tzinfo=UTC),
            "bucket": "day",
            "agg": "max",
            "limit": 10,
        },
    ),
    ("data_catalog", {}, "data_catalog", {}),
    ("feed_health", {}, "feed_health_report", {"refresh": False}),
    ("feed_health", {"refresh": True}, "feed_health_report", {"refresh": True}),
]


@pytest.mark.parametrize(("tool", "args", "fn", "expected"), CASES)
async def test_semantic_tool_passes_arguments_and_returns_answer_json(
    mcp: Client, rec: Recorder, tool: str, args: dict[str, Any], fn: str, expected: dict[str, Any]
) -> None:
    result = await mcp.call_tool(tool, args)
    assert not result.is_error
    assert rec.calls == [(fn, expected)]
    out = result.structured_content
    assert out is not None
    # exactly SemanticAnswer.model_dump(mode="json")
    answer = fake_answer(fn).model_dump(mode="json")
    if tool == "feed_health":  # additive over the legacy {checked_at, store, feeds} shape
        assert {"checked_at", "store", "feeds"} <= set(out)
        out = {k: v for k, v in out.items() if k not in {"checked_at", "store", "feeds"}}
    assert out == answer
    assert out["semantic_version"] == "1.0"
    assert out["asked_at"].startswith("2026-09-08T12:00:00")
    assert out["sections"]["bikes"]["kind"] == "section"
    assert out["sections"]["bikes"]["provenance"][0]["feed"] == "citibike"
    assert out["sections"]["air"]["kind"] == "missing"
    assert out["sections"]["air"]["reason"] == "not_configured"
    # a bare Missing still contributes provenance (synthesized from its feed and reason)
    assert [(p["feed"], p["status"]) for p in out["provenance"]] == [
        ("citibike", "fresh"),
        ("air_quality", "not_configured"),
    ]


async def test_semantic_functions_receive_the_server_services(
    mcp: Client, rec: Recorder, monkeypatch: pytest.MonkeyPatch, services: Services
) -> None:
    seen: list[Services] = []

    async def spy(svc: Services, **_kw: Any) -> SemanticAnswer:
        seen.append(svc)
        return fake_answer("city_now")

    monkeypatch.setattr(sem, "city_now", spy)
    await mcp.call_tool("city_now", {})
    assert seen == [services]


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("city_now", {"borough": "ATLANTIS"}),
        ("what_changed", {"minutes": -5}),
        ("near_me", {"lat": 0.0, "lon": 0.0}),
        ("transit_status", {"line": "ZZ"}),
        ("crowd_level", {}),
        ("is_it_unusual", {"metric": "nope"}),
        ("history_query", {"metric": "nope"}),
        ("data_catalog", {}),
        ("feed_health", {}),
    ],
)
async def test_value_error_becomes_clean_tool_error(
    mcp: Client, rec: Recorder, tool: str, args: dict[str, Any]
) -> None:
    rec.error = ValueError("unknown thing 'X'; valid: [A, B]")
    result = await mcp.call_tool(tool, args, raise_on_error=False)
    assert result.is_error
    text = "".join(getattr(c, "text", "") for c in result.content)
    assert "unknown thing 'X'; valid: [A, B]" in text
    assert "Traceback" not in text


async def test_non_value_errors_are_not_swallowed_as_answers(mcp: Client, rec: Recorder) -> None:
    rec.error = RuntimeError("boom")
    result = await mcp.call_tool("city_now", {}, raise_on_error=False)
    assert result.is_error  # surfaced as an error, never as an empty success


async def test_invalid_literal_arguments_are_rejected_before_the_semantic_layer(
    mcp: Client, rec: Recorder
) -> None:
    for tool, args in [
        ("transit_status", {"mode": "hovercraft"}),
        ("history_query", {"metric": "air.us_aqi", "bucket": "fortnight"}),
        ("history_query", {"metric": "air.us_aqi", "agg": "mode"}),
        ("history_query", {"metric": "air.us_aqi", "scope_type": "planet"}),
    ]:
        result = await mcp.call_tool(tool, args, raise_on_error=False)
        assert result.is_error, (tool, args)
    assert rec.calls == []


async def test_literal_inputs_are_enums_in_the_schema(mcp: Client) -> None:
    tools = {t.name: t for t in await mcp.list_tools()}
    mode = tools["transit_status"].input_schema["properties"]["mode"]
    assert set(mode["enum"]) == {"all", "subway", "rail", "ferry", "bus"}
    props = tools["history_query"].input_schema["properties"]
    assert set(props["bucket"]["enum"]) == {"hour", "day", "week"}
    assert set(props["agg"]["enum"]) == {"avg", "sum", "min", "max", "count", "median"}
    assert set(props["scope_type"]["enum"]) == {
        "city",
        "borough",
        "nta",
        "route",
        "agency",
        "borough_category",
        "camera",
    }
    assert tools["history_query"].input_schema["required"] == ["metric"]
    assert set(tools["near_me"].input_schema["required"]) == {"lat", "lon"}


async def test_history_query_schema_has_no_sql_like_parameter(mcp: Client) -> None:
    tools = {t.name: t for t in await mcp.list_tools()}
    props = set(tools["history_query"].input_schema["properties"])
    assert props == {
        "metric",
        "scope_type",
        "scope_id",
        "start",
        "end",
        "bucket",
        "agg",
        "limit",
    }
    banned = {"sql", "query", "statement", "where", "filter", "expression", "table", "select"}
    assert not (props & banned)
    for spec in tools["history_query"].input_schema["properties"].values():
        assert "sql" not in str(spec.get("title", "")).lower()


async def test_history_query_description_lists_every_metric(mcp: Client) -> None:
    tools = {t.name: t for t in await mcp.list_tools()}
    desc = tools["history_query"].description or ""
    for name in METRICS_BY_NAME:
        assert name in desc, name
    assert "Example: history_query(" in desc
    assert "query_warehouse" in desc  # says it replaces it
    assert "Valid metrics" in (tools["is_it_unusual"].description or "")
