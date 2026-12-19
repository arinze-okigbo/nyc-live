"""Resources (nyc://...) and prompts. Semantic bodies are monkeypatched (see
test_semantic_tools.py); these tests check wiring, URIs, JSON and prompt content."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastmcp import Client

from nyc_live.services import Services
from nyc_live.services import semantic as sem
from nyc_live.services.semantic.types import SemanticAnswer
from tests.mcp.test_semantic_tools import fake_answer


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    log: list[tuple[str, dict[str, Any]]] = []

    async def city_now(svc: Services, *, borough: str | None = None) -> SemanticAnswer:
        assert isinstance(svc, Services)
        log.append(("city_now", {"borough": borough}))
        return fake_answer("city_now")

    def data_catalog(svc: Services) -> SemanticAnswer:
        assert isinstance(svc, Services)
        log.append(("data_catalog", {}))
        return fake_answer("data_catalog")

    monkeypatch.setattr(sem, "city_now", city_now)
    monkeypatch.setattr(sem, "data_catalog", data_catalog)
    return log


async def read_json(mcp: Client, uri: str) -> dict[str, Any]:
    contents = await mcp.read_resource(uri)
    assert len(contents) == 1
    text = getattr(contents[0], "text", None)
    assert isinstance(text, str)
    return json.loads(text)


async def test_resources_are_listed(mcp: Client) -> None:
    fixed = {str(r.uri) for r in await mcp.list_resources()}
    assert {"nyc://now", "nyc://catalog"} <= fixed
    templates = {t.uri_template for t in await mcp.list_resource_templates()}
    assert "nyc://borough/{name}/brief" in templates


async def test_now_resource_is_city_now_json(
    mcp: Client, calls: list[tuple[str, dict[str, Any]]]
) -> None:
    out = await read_json(mcp, "nyc://now")
    assert out == fake_answer("city_now").model_dump(mode="json")
    assert calls == [("city_now", {"borough": None})]


async def test_borough_brief_resource_passes_the_name(
    mcp: Client, calls: list[tuple[str, dict[str, Any]]]
) -> None:
    out = await read_json(mcp, "nyc://borough/BROOKLYN/brief")
    assert out["tool"] == "city_now" and out["sections"]["air"]["kind"] == "missing"
    await read_json(mcp, "nyc://borough/STATEN%20ISLAND/brief")
    assert [c[1]["borough"] for c in calls] == ["BROOKLYN", "STATEN ISLAND"]


async def test_catalog_resource_is_data_catalog_json(
    mcp: Client, calls: list[tuple[str, dict[str, Any]]]
) -> None:
    out = await read_json(mcp, "nyc://catalog")
    assert out == fake_answer("data_catalog").model_dump(mode="json")
    assert calls == [("data_catalog", {})]


async def test_resource_surfaces_value_error_as_error(
    mcp: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def bad(_svc: Services, *, borough: str | None = None) -> SemanticAnswer:
        raise ValueError(f"unknown borough {borough!r}")

    monkeypatch.setattr(sem, "city_now", bad)
    with pytest.raises(Exception, match="unknown borough 'ATLANTIS'"):
        await mcp.read_resource("nyc://borough/ATLANTIS/brief")


async def prompt_text(mcp: Client, name: str, **args: str) -> str:
    result = await mcp.get_prompt(name, args)
    assert len(result.messages) == 1
    content = result.messages[0].content
    text = getattr(content, "text", None)
    assert isinstance(text, str)
    return text


async def test_prompts_are_listed_with_arguments(mcp: Client) -> None:
    prompts = {p.name: p for p in await mcp.list_prompts()}
    assert set(prompts) == {"morning_brief", "commute_check", "event_scout", "whats_happening"}
    args = {n: {a.name: a.required for a in p.arguments or []} for n, p in prompts.items()}
    assert args["morning_brief"] == {"borough": False}
    assert args["commute_check"] == {"origin": True, "destination": True}
    assert args["event_scout"] == {"borough": False, "hours": False}
    assert args["whats_happening"] == {}


async def test_morning_brief_prompt(mcp: Client) -> None:
    text = await prompt_text(mcp, "morning_brief")
    for tool in ("city_now", "transit_status", "is_it_unusual"):
        assert tool in text
    assert "freshness" in text and "Missing" in text
    scoped = await prompt_text(mcp, "morning_brief", borough="QUEENS")
    assert 'city_now(borough="QUEENS")' in scoped
    assert 'is_it_unusual(borough="QUEENS")' in scoped


async def test_commute_check_prompt(mcp: Client) -> None:
    text = await prompt_text(mcp, "commute_check", origin="Astoria", destination="Wall St")
    assert 'resolve_place(query="Astoria")' in text
    assert 'resolve_place(query="Wall St")' in text
    assert "transit_status" in text and "what_changed" in text
    assert text.index("resolve_place") < text.index("transit_status") < text.index("what_changed")


async def test_event_scout_prompt(mcp: Client) -> None:
    text = await prompt_text(mcp, "event_scout", borough="BRONX", hours="12")
    for tool in ("permitted_events", "street_closures", "what_changed"):
        assert tool in text
    assert "12 hours" in text and "BRONX" in text and "minutes=720" in text
    default = await prompt_text(mcp, "event_scout")
    assert "24 hours" in default and "across NYC" in default


async def test_whats_happening_prompt(mcp: Client) -> None:
    text = await prompt_text(mcp, "whats_happening")
    assert "what is happening in nyc right now, and is any of it unusual" in text.lower()
    assert "city_now" in text and "is_it_unusual" in text
    for word in ("provenance", "feed", "fetched_at", "status", "Missing"):
        assert word in text
    assert "plainly" in text
