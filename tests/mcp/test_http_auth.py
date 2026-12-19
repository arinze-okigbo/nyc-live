"""Offline tests for the `--http` guards (auth, rate limit, body cap, healthz, timeout, CLI)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP
from starlette.testclient import TestClient

from nyc_live.services import Services
from nyc_mcp import __version__
from nyc_mcp.__main__ import main
from nyc_mcp.http_guard import (
    build_http_app,
    parse_rate_limit,
    parse_timeout,
    parse_tokens,
)
from nyc_mcp.server import create_server

TOKEN = "s3cret-token-value"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "0"},
    },
}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _client(
    server: FastMCP,
    tokens: list[str],
    *,
    rate_per_s: float = 1.0,
    burst: int = 20,
    max_body: int = 1024 * 1024,
    clock: Clock | None = None,
) -> TestClient:
    app = build_http_app(
        server,
        path="/mcp",
        tokens=tokens,
        version=__version__,
        rate_per_s=rate_per_s,
        burst=burst,
        max_body=max_body,
        clock=clock or Clock(),
    )
    return TestClient(app, base_url="http://127.0.0.1")


def auth(token: str = TOKEN) -> dict[str, str]:
    return {**MCP_HEADERS, "Authorization": f"Bearer {token}"}


def test_no_token_is_401(server: FastMCP) -> None:
    with _client(server, [TOKEN]) as c:
        r = c.post("/mcp", headers=MCP_HEADERS, json=INIT)
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")


def test_bad_token_is_401(server: FastMCP) -> None:
    with _client(server, [TOKEN]) as c:
        r = c.post("/mcp", headers=auth("wrong"), json=INIT)
        r2 = c.post("/mcp", headers={**MCP_HEADERS, "Authorization": f"Basic {TOKEN}"}, json=INIT)
    assert r.status_code == 401
    assert r2.status_code == 401


def test_good_token_initializes(server: FastMCP) -> None:
    with _client(server, [TOKEN, "other"]) as c:
        r = c.post("/mcp", headers=auth(), json=INIT)
    assert r.status_code == 200
    assert "nyc" in r.text.lower()


def test_no_tokens_configured_allows_anonymous(server: FastMCP) -> None:
    with _client(server, []) as c:
        r = c.post("/mcp", headers=MCP_HEADERS, json=INIT)
    assert r.status_code == 200


def test_rate_limit_429_with_retry_after(server: FastMCP) -> None:
    clock = Clock()
    with _client(server, [TOKEN, "other"], rate_per_s=1.0, burst=3, clock=clock) as c:
        codes = [c.post("/mcp", headers=auth(), json=INIT).status_code for _ in range(3)]
        assert codes == [200, 200, 200]
        r = c.post("/mcp", headers=auth(), json=INIT)
        assert r.status_code == 429
        assert int(r.headers["retry-after"]) >= 1
        # Another token has its own bucket.
        assert c.post("/mcp", headers=auth("other"), json=INIT).status_code == 200
        # Refill after time passes.
        clock.t += 2.0
        assert c.post("/mcp", headers=auth(), json=INIT).status_code == 200


def test_unauthenticated_requests_do_not_consume_buckets(server: FastMCP) -> None:
    with _client(server, [TOKEN], burst=1) as c:
        for _ in range(5):
            assert c.post("/mcp", headers=MCP_HEADERS, json=INIT).status_code == 401
        assert c.post("/mcp", headers=auth(), json=INIT).status_code == 200


def test_healthz_open_and_clean(server: FastMCP) -> None:
    with _client(server, [TOKEN]) as c:
        r = c.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["version"] == __version__
    assert body["tools"] > 0
    assert set(body) == {"status", "version", "tools"}
    assert TOKEN not in r.text


def test_oversized_body_413(server: FastMCP) -> None:
    with _client(server, [TOKEN], max_body=1000) as c:
        declared = c.post("/mcp", headers=auth(), content=b"x" * 2000)
        assert declared.status_code == 413

        def chunks():  # no Content-Length: chunked, exercises the streaming count
            yield b"x" * 600
            yield b"x" * 600

        streamed = c.post("/mcp", headers=auth(), content=chunks())
        assert streamed.status_code == 413
        ok = c.post("/mcp", headers=auth(), content=json.dumps(INIT).encode())
        assert ok.status_code == 200


def test_non_loopback_without_tokens_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NYC_MCP_TOKENS", raising=False)
    with pytest.raises(SystemExit) as e:
        main(["--http", "--host", "0.0.0.0"])
    assert e.value.code == 2


def test_bad_rate_limit_env_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NYC_MCP_RATE_LIMIT", "fast")
    with pytest.raises(SystemExit) as e:
        main(["--http"])
    assert e.value.code == 2


def test_parsers(tmp_path: Path) -> None:
    f = tmp_path / "tokens"
    f.write_text("# comment\nb\n\n c \na\n")
    assert parse_tokens("a, b,,", f) == ["a", "b", "c"]
    assert parse_tokens(None, None) == []
    assert parse_rate_limit(None) == 1.0
    assert parse_rate_limit("120/min") == 2.0
    assert parse_rate_limit("5/sec") == 5.0
    with pytest.raises(ValueError):
        parse_rate_limit("0/min")
    assert parse_timeout(None) == 30.0
    assert parse_timeout("2.5") == 2.5
    with pytest.raises(ValueError):
        parse_timeout("0")


async def test_tool_timeout_names_tool(services: Services) -> None:
    server = create_server(services, tool_timeout_s=0.05)

    @server.tool
    async def slow_probe() -> str:
        """Test-only tool that never finishes in time."""
        await asyncio.sleep(5)
        return "late"

    async with Client(server) as c:
        r = await c.call_tool("slow_probe", {}, raise_on_error=False)
        assert r.is_error
        assert "slow_probe" in r.content[0].text  # type: ignore[union-attr]
        assert "timed out" in r.content[0].text  # type: ignore[union-attr]
        # A normal tool still works under the same server.
        ok = await c.call_tool("feed_health", {}, raise_on_error=False)
        assert not ok.is_error
