"""Run every question in `questions.py` through the MCP server.

Offline (default): fixture-backed services; asserts each call returns a well-formed answer and
that every required section is present (as a Section or a Missing). Live (`-m live`): real
feeds; a required section must be a Section, or a Missing whose reason the question allows,
and a failure names the exact feed and reason.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx
from fastmcp import Client

from nyc_live.config import Settings
from nyc_live.services import build_services
from nyc_live.services.semantic.types import SemanticAnswer
from nyc_live.store import Store
from nyc_mcp.server import create_server
from tests.coverage.questions import OFFLINE_PLACES, QUESTIONS, Call, Question
from tests.mcp.conftest import phase2_services

PLACE = re.compile(r"^\{place:(.+)\}$")
ENVELOPE_KEYS = {"status"}


def _payload(result: Any) -> dict[str, Any]:
    sc = getattr(result, "structured_content", None)
    if isinstance(sc, dict):
        inner = sc.get("result")
        return inner if set(sc) == {"result"} and isinstance(inner, dict) else sc
    text = result.content[0].text
    return json.loads(text)


async def _resolve(client: Client, query: str, live: bool) -> tuple[float, float]:
    if not live:
        return OFFLINE_PLACES[query]
    out = _payload(await client.call_tool("resolve_place", {"query": query}))
    assert out.get("matches"), f"place {query!r} did not resolve: {out}"
    m = out["matches"][0]
    return m["lat"], m["lon"]


async def _args(client: Client, call: Call, live: bool) -> dict[str, Any]:
    args = dict(call.args)
    for val in list(args.values()):
        if isinstance(val, str) and (m := PLACE.match(val)):
            lat, lon = await _resolve(client, m.group(1), live)
            args["lat"], args["lon"] = lat, lon
    return args


def _check_semantic(q: Question, call: Call, out: dict[str, Any], live: bool) -> list[str]:
    if call.tool == "feed_health":  # additive legacy keys beside the SemanticAnswer
        out = {k: v for k, v in out.items() if k not in {"checked_at", "store", "feeds"}}
    ans = SemanticAnswer.model_validate(out)  # shape, provenance and Missing typing
    problems: list[str] = []
    assert ans.provenance, f"{q.id}/{call.tool}: answer has no provenance"
    for want in call.sections:
        keys = [k for k in ans.sections if k == want or k.startswith(want)]
        if not keys:
            problems.append(f"{call.tool}: section {want!r} absent (have {sorted(ans.sections)})")
            continue
        for k in keys:
            sec = ans.sections[k]
            if sec.kind == "missing" and live and sec.reason not in call.allow_missing:
                problems.append(f"{call.tool}: {k} missing: feed={sec.feed} reason={sec.reason}")
    if live:
        for k, sec in ans.sections.items():
            if sec.kind == "missing" and sec.reason in {"internal"}:
                problems.append(f"{call.tool}: {k} internal error: {sec.message}")
    return problems


def _check_envelope(q: Question, call: Call, out: dict[str, Any], live: bool) -> list[str]:
    assert set(out) >= ENVELOPE_KEYS, f"{q.id}/{call.tool}: no status in {sorted(out)}"
    if live and out["status"] == "error":
        kind = (out.get("error") or {}).get("kind")
        if kind not in call.allow_missing:
            return [f"{call.tool}: status=error kind={kind} {out.get('error')}"]
    return []


async def _run(client: Client, q: Question, live: bool) -> None:
    problems: list[str] = []
    for call in q.calls:
        args = await _args(client, call, live)
        result = await client.call_tool(call.tool, args, raise_on_error=False)
        assert not result.is_error, f"{q.id}/{call.tool}({args}) tool error: {result.content}"
        out = _payload(result)
        check = _check_envelope if call.envelope else _check_semantic
        problems += check(q, call, out, live)
    assert not problems, f"{q.id} ({q.text}):\n  " + "\n  ".join(problems)


@pytest.fixture
async def offline_client(settings: Settings, store: Store) -> AsyncIterator[Client]:
    with respx.mock(assert_all_called=False):
        async with (
            httpx.AsyncClient() as http,
            Client(create_server(phase2_services(settings, http, store))) as c,
        ):
            yield c


@pytest.mark.parametrize("q", QUESTIONS, ids=[q.id for q in QUESTIONS])
async def test_question_offline(offline_client: Client, q: Question) -> None:
    await _run(offline_client, q, live=False)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def live_client(tmp_path_factory: pytest.TempPathFactory) -> AsyncIterator[Client]:
    db = tmp_path_factory.mktemp("coverage") / "nyc_live.duckdb"
    settings = Settings(NYC_LIVE_DUCKDB_PATH=str(db))  # type: ignore[call-arg]
    services = build_services(settings)
    try:
        async with Client(create_server(services)) as c:
            yield c
    finally:
        await services.aclose()


@pytest.mark.live
@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("q", QUESTIONS, ids=[q.id for q in QUESTIONS])
async def test_question_live(live_client: Client, q: Question) -> None:
    await _run(live_client, q, live=True)
