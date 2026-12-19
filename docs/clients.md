# Connecting MCP clients

**Test status (2026-12-17).** Claude Code over stdio and over HTTP was run in a throwaway `HOME`,
and `claude mcp list` reported `√ Connected` for each:
- the stdio form;
- the HTTP form, against a local `nyc-mcp --http` with a token. With a wrong token,
  `claude mcp list` reported `Failed to connect ... (HTTP 401)`.

Every JSON snippet on this page was tested with `scripts/test_client_snippets.py` on 2026-12-18. The script fills in the
placeholders and connects to each snippet with a real MCP client: it spawns the command of
each stdio snippet and connects to each URL snippet with its headers, against a local
`nyc-mcp --http` with a token. All 4 completed `initialize` and `tools/list` (36 tools):

- Desktop stdio
- Desktop remote via `mcp-remote`
- Cursor stdio
- Cursor URL with headers

The Claude Desktop and Cursor apps themselves are GUI apps and were not driven.

Two ways to reach the server:

* **stdio** (default). The client starts `nyc-mcp` itself. Nothing listens on a port. Use
  this on your own machine. Server flags are in `packages/nyc-mcp/src/nyc_mcp/__main__.py`.
* **Streamable HTTP**, `nyc-mcp --http --host H --port P --path /mcp`. Use this for a
  deployed server (`docs/deploy.md`). Requests carry `Authorization: Bearer <token>`, where
  the token is one of those in the server's `NYC_MCP_TOKENS` (`docs/security.md`).

Replace `/path/to/nyc-live` with the absolute path of your checkout, and `uv` with the output
of `which uv` where a client does not inherit your shell PATH. Optional keys
(`MTA_BUS_TIME_API_KEY`, `NY511_API_KEY`) are read from the environment or from `.env` in the
checkout; the server is started with `--directory`, so `.env` there is found. With the `uvx` form there is no checkout, so pass a key with another `-e NAME=value` on `claude mcp add`.

## Claude Code

stdio, no clone needed. Installed with `uvx` from GitHub in a clean `HOME` and uv cache and
answered a real question through a Claude Code agent on 2026-12-17
(`docs/evidence/stranger-answer-2026-12-17.md`). Run `nyc-collect backfill` first if you want
"is it unusual?" to work (see the README); `NYC_LIVE_DATA_DIR` must be the same directory for
both. Behind a TLS-intercepting proxy `uvx` needs `--system-certs`.

```sh
claude mcp add nyc-live -e NYC_LIVE_DATA_DIR=$HOME/.nyc-live -- \
  uvx --from 'git+https://github.com/arinze-okigbo/nyc-live@claude/confident-tesla-krwwhc#subdirectory=packages/nyc-mcp' nyc-mcp
```

stdio from a checkout. Tested here: `claude mcp list` → `nyc-live: uv run --directory ... nyc-mcp - √ Connected`.

```sh
claude mcp add nyc-live -- uv run --directory /path/to/nyc-live nyc-mcp
claude mcp list
```

HTTP. Tested here against a local server (`http://127.0.0.1:8792/mcp`): `√ Connected`; with a wrong token, `HTTP 401`.

```sh
export TOKEN='<one of NYC_MCP_TOKENS>'
claude mcp add --transport http nyc-live https://nyc-mcp.example.com/mcp \
  --header "Authorization: Bearer $TOKEN"
```

The shell expands `$TOKEN` before Claude Code sees it, so the token is stored in Claude
Code's own config in plain text. Keep that file private.

## Claude Desktop

stdio, in `claude_desktop_config.json`. Snippet tested by the script above, not inside the Desktop app. Use the
absolute path of `uv`, because Desktop does not inherit your shell PATH.

```json
{
  "mcpServers": {
    "nyc-live": {
      "command": "/absolute/path/to/uv",
      "args": ["run", "--directory", "/path/to/nyc-live", "nyc-mcp"]
    }
  }
}
```

Restart Claude Desktop after editing. For a remote HTTP server, Desktop's config file takes
stdio entries only. Add it through Settings, Connectors, or bridge it with `mcp-remote`
(requires Node). Tested by the script above with the `mcp-remote` that `npx -y` fetched on
2026-12-18; header handling can differ in other `mcp-remote` versions:

```json
{
  "mcpServers": {
    "nyc-live-remote": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://nyc-mcp.example.com/mcp",
        "--header",
        "Authorization: Bearer ${NYC_TOKEN}"
      ],
      "env": { "NYC_TOKEN": "<token>" }
    }
  }
}
```

## Cursor

Project file `.cursor/mcp.json`, or `~/.cursor/mcp.json` for all projects. Both snippets were tested by the script above,
not inside the Cursor app.

stdio:

```json
{
  "mcpServers": {
    "nyc-live": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/nyc-live", "nyc-mcp"]
    }
  }
}
```

HTTP:

```json
{
  "mcpServers": {
    "nyc-live": {
      "url": "https://nyc-mcp.example.com/mcp",
      "headers": { "Authorization": "Bearer ${env:NYC_TOKEN}" }
    }
  }
}
```

Cursor documents `${env:NAME}` interpolation in `headers`; confirm it in your version, and
never commit a literal token to `.cursor/mcp.json`.

## Any other MCP client

stdio: run `uv run --directory /path/to/nyc-live nyc-mcp` as the server command. Logs go to
stderr; stdout is the protocol.

HTTP: POST MCP messages to `https://<host>/mcp` with `Authorization: Bearer <token>`. Check
liveness with `GET https://<host>/healthz`. Both untested here.

To try the server without a client at all, `uv run nyc-mcp --help` prints the flags, and the
integration tests in `tests/integration/test_phase2_mcp_stdio.py` drive it over stdio
with the FastMCP client.
