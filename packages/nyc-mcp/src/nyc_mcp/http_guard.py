"""Production guards for `nyc-mcp --http`: bearer auth, rate limit, body cap, /healthz.

`GuardMiddleware` is a plain ASGI wrapper around FastMCP's Streamable HTTP app. Order of
checks for every HTTP request: /healthz (open) -> bearer token (401) -> per-token token
bucket (429) -> body size (413). Token values are never logged; buckets are keyed by a
short SHA-256 fingerprint. `ToolTimeoutMiddleware` is a FastMCP middleware (applies to
stdio too) that turns a hung tool into an error naming the tool.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable, MutableMapping
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware

log = logging.getLogger(__name__)

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

MAX_BODY_BYTES = 1024 * 1024
DEFAULT_RATE_PER_MIN = 60
DEFAULT_BURST = 20
DEFAULT_TOOL_TIMEOUT_S = 30.0
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

_RATE_RE = re.compile(r"^\s*(\d+)\s*/\s*(sec|second|min|minute|hour)\s*$", re.IGNORECASE)
_PERIOD_S = {"sec": 1, "second": 1, "min": 60, "minute": 60, "hour": 3600}


def is_loopback(host: str) -> bool:
    return host in LOOPBACK_HOSTS or host.startswith("127.")


def parse_tokens(env_value: str | None, token_file: Path | None) -> list[str]:
    """Tokens from comma-separated env value and/or a file (one per line, `#` comments)."""
    tokens: list[str] = []
    if env_value:
        tokens.extend(t.strip() for t in env_value.split(",") if t.strip())
    if token_file is not None:
        for raw in token_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line and not line.startswith("#"):
                tokens.append(line)
    return list(dict.fromkeys(tokens))


def parse_rate_limit(value: str | None) -> float:
    """'60/min' -> 1.0 requests per second. None/empty -> default."""
    if not value:
        return DEFAULT_RATE_PER_MIN / 60.0
    m = _RATE_RE.match(value)
    if not m:
        raise ValueError(f"NYC_MCP_RATE_LIMIT must look like '60/min', got {value!r}")
    count = int(m.group(1))
    if count <= 0:
        raise ValueError("NYC_MCP_RATE_LIMIT count must be positive")
    return count / _PERIOD_S[m.group(2).lower()]


def parse_timeout(value: str | None) -> float:
    if not value:
        return DEFAULT_TOOL_TIMEOUT_S
    t = float(value)
    if t <= 0:
        raise ValueError("NYC_MCP_TOOL_TIMEOUT_S must be positive")
    return t


def tool_timeout_from_env() -> float:
    return parse_timeout(os.environ.get("NYC_MCP_TOOL_TIMEOUT_S"))


class TokenBucket:
    def __init__(self, rate_per_s: float, burst: int, clock: Callable[[], float]) -> None:
        self.rate = rate_per_s
        self.burst = float(burst)
        self._clock = clock
        self._tokens = float(burst)
        self._last = clock()

    def take(self) -> float:
        """0.0 if a token was taken, else seconds until one is available."""
        now = self._clock()
        self._tokens = min(self.burst, self._tokens + (now - self._last) * self.rate)
        self._last = now
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return 0.0
        return (1.0 - self._tokens) / self.rate


def _fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:12]


async def _respond(
    send: Send, status: int, body: dict[str, Any], headers: Iterable[tuple[str, str]] = ()
) -> None:
    payload = json.dumps(body).encode()
    raw = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    raw.extend((k.lower().encode(), v.encode()) for k, v in headers)
    await send({"type": "http.response.start", "status": status, "headers": raw})
    await send({"type": "http.response.body", "body": payload})


class GuardMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        tokens: list[str],
        version: str,
        tool_count: Callable[[], Awaitable[int]],
        rate_per_s: float = DEFAULT_RATE_PER_MIN / 60.0,
        burst: int = DEFAULT_BURST,
        max_body: int = MAX_BODY_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self.tokens = tokens
        self.version = version
        self.tool_count = tool_count
        self.rate = rate_per_s
        self.burst = burst
        self.max_body = max_body
        self.clock = clock
        self._buckets: dict[str, TokenBucket] = {}

    def _match(self, presented: str) -> str | None:
        """Constant-time check against every configured token (no early exit)."""
        found: str | None = None
        for t in self.tokens:
            if hmac.compare_digest(presented.encode(), t.encode()):
                found = t
        return found

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["path"] == "/healthz" and scope["method"] in ("GET", "HEAD"):
            body = {"status": "ok", "version": self.version, "tools": await self.tool_count()}
            await _respond(send, 200, body)
            return

        key = "anonymous"
        if self.tokens:
            headers = {k.lower(): v for k, v in scope["headers"]}
            auth = headers.get(b"authorization", b"").decode("latin-1")
            scheme, _, presented = auth.partition(" ")
            matched = self._match(presented.strip()) if scheme.lower() == "bearer" else None
            if matched is None:
                log.warning("rejected request: missing or invalid bearer token")
                await _respond(
                    send,
                    401,
                    {"error": "unauthorized"},
                    [("WWW-Authenticate", 'Bearer realm="nyc-mcp"')],
                )
                return
            key = _fingerprint(matched)

        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = TokenBucket(self.rate, self.burst, self.clock)
        wait = bucket.take()
        if wait > 0:
            retry = max(1, int(wait) + (0 if wait == int(wait) else 1))
            log.warning("rate limited client %s", key)
            await _respond(send, 429, {"error": "rate_limited"}, [("Retry-After", str(retry))])
            return

        # Body cap: reject on declared length, else buffer up to cap+1 and replay.
        declared = {k.lower(): v for k, v in scope["headers"]}.get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > self.max_body:
            await _respond(send, 413, {"error": "payload_too_large", "max_bytes": self.max_body})
            return
        chunks: list[Message] = []
        size = 0
        more = True
        while more:
            msg = await receive()
            if msg["type"] != "http.request":  # disconnect
                chunks.append(msg)
                break
            size += len(msg.get("body", b""))
            if size > self.max_body:
                await _respond(
                    send, 413, {"error": "payload_too_large", "max_bytes": self.max_body}
                )
                return
            chunks.append(msg)
            more = msg.get("more_body", False)
        replay = iter(chunks)

        async def replay_receive() -> Message:
            try:
                return next(replay)
            except StopIteration:
                return await receive()

        await self.app(scope, replay_receive, send)


class ToolTimeoutMiddleware(Middleware):
    """Bound every tool call; a timeout is a tool error naming the tool."""

    def __init__(self, timeout_s: float) -> None:
        self.timeout_s = timeout_s

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        name = getattr(context.message, "name", "?")
        try:
            return await asyncio.wait_for(call_next(context), timeout=self.timeout_s)
        except TimeoutError:
            log.error("tool %s timed out after %ss", name, self.timeout_s)
            raise ToolError(f"tool '{name}' timed out after {self.timeout_s:g}s") from None


def build_http_app(
    server: FastMCP,
    *,
    path: str,
    tokens: list[str],
    version: str,
    rate_per_s: float = DEFAULT_RATE_PER_MIN / 60.0,
    burst: int = DEFAULT_BURST,
    max_body: int = MAX_BODY_BYTES,
    clock: Callable[[], float] = time.monotonic,
) -> ASGIApp:
    inner = server.http_app(path=path)
    count: list[int] = []

    async def tool_count() -> int:
        if not count:
            count.append(len(await server.list_tools()))
        return count[0]

    return GuardMiddleware(
        inner,
        tokens=tokens,
        version=version,
        tool_count=tool_count,
        rate_per_s=rate_per_s,
        burst=burst,
        max_body=max_body,
        clock=clock,
    )
