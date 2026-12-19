"""Test every JSON config snippet in docs/clients.md with a real MCP client.

Usage (needs a running `nyc-mcp --http` started with NYC_MCP_TOKENS=<token>):

    NYC_MCP_TOKENS=tok uv run nyc-mcp --http --port 8794 &
    uv run python scripts/test_client_snippets.py "$PWD" http://127.0.0.1:8794/mcp tok

Placeholders in the snippets (uv path, repo path, URL, token) are filled in, then each
stdio snippet's command is spawned and each URL snippet is connected to with its headers.
Each must complete `initialize` and `tools/list`. This checks what the Claude Desktop and
Cursor configs contain; it does not drive those GUI apps.
"""

import asyncio
import json
import os
import re
import shutil
import sys
from pathlib import Path

import httpx2
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from mcp import ClientSession

REPO, URL, TOKEN = sys.argv[1], sys.argv[2], sys.argv[3]
blocks = re.findall(r"```json\n(.*?)```", Path(REPO, "docs/clients.md").read_text(), re.S)


def fill(v: str) -> str:
    return (
        v.replace("/absolute/path/to/uv", shutil.which("uv") or "uv")
        .replace("/path/to/nyc-live", REPO)
        .replace("https://nyc-mcp.example.com/mcp", URL)
        .replace("<token>", TOKEN)
    )


async def stdio(cfg):
    env = {**os.environ, **{k: fill(v) for k, v in cfg.get("env", {}).items()}}
    args = [fill(a) for a in cfg["args"]]
    # mcp-remote expands ${VAR} itself from its env
    p = StdioServerParameters(command=fill(cfg["command"]), args=args, env=env)
    async with stdio_client(p) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        return len((await s.list_tools()).tools)


async def http(cfg):
    headers = {
        k: fill(v).replace("${env:NYC_TOKEN}", TOKEN) for k, v in cfg.get("headers", {}).items()
    }
    async with (
        httpx2.AsyncClient(headers=headers) as hc,
        streamable_http_client(fill(cfg["url"]), http_client=hc) as streams,
        ClientSession(streams[0], streams[1]) as s,
    ):
        await s.initialize()
        return len((await s.list_tools()).tools)


async def main():
    for i, b in enumerate(blocks):
        name, cfg = next(iter(json.loads(b)["mcpServers"].items()))
        kind = "http" if "url" in cfg else "stdio"
        try:
            n = await asyncio.wait_for((http if kind == "http" else stdio)(cfg), 180)
            print(
                f"snippet {i} ({name}, {kind}{', via ' + cfg['args'][1] if cfg.get('command') == 'npx' else ''}): OK, {n} tools"
            )
        except Exception as e:
            print(f"snippet {i} ({name}, {kind}): FAIL {type(e).__name__}: {str(e)[:200]}")


asyncio.run(main())
