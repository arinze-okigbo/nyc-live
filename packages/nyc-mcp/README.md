# nyc-mcp

MCP server that exposes NYC live civic data to Claude Code, Claude Desktop, and any
other MCP client. It is a thin FastMCP layer over `nyc_live.services`; the same
service functions back the `nyc-dash` dashboard.

## Install and register

From a checkout with `uv` installed:

```sh
uv sync --all-packages --group dev          # or: just sync
uv run nyc-mcp --help
```

Register with Claude Code (stdio transport, the default):

```sh
claude mcp add nyc-live -- uv run --directory /path/to/nyc-live nyc-mcp
claude mcp list        # should show: nyc-live: uv run --directory ... nyc-mcp - ✓ Connected
claude mcp get nyc-live
```

Claude Desktop (`claude_desktop_config.json`):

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

### One-command stdio (no checkout)

```sh
uvx --from 'git+https://github.com/arinze-okigbo/nyc-live#subdirectory=packages/nyc-mcp' nyc-mcp
claude mcp add nyc-live -- uvx --from 'git+https://github.com/arinze-okigbo/nyc-live#subdirectory=packages/nyc-mcp' nyc-mcp
```

Needs read access to the repo. From built wheels (`uv build --package nyc-mcp`,
`uv build --package nyc-live`): `uvx --from nyc_mcp-0.1.0-py3-none-any.whl --with
nyc_live-0.1.0-py3-none-any.whl nyc-mcp`. The DuckDB file is created under the working
directory (`./data/`) unless `NYC_LIVE_DUCKDB_PATH` is set.

## Streamable HTTP

```sh
export NYC_MCP_TOKENS="$(openssl rand -hex 32)"        # comma-separate to allow several
uv run nyc-mcp --http --host 127.0.0.1 --port 8765     # endpoint: http://127.0.0.1:8765/mcp
claude mcp add --transport http nyc-live http://127.0.0.1:8765/mcp \
  --header "Authorization: Bearer $NYC_MCP_TOKENS"
```

| Setting | Default | Effect |
|---------|---------|--------|
| `NYC_MCP_TOKENS` / `--token-file FILE` | none | Bearer tokens (env comma-separated; file one per line, `#` comments). Both are merged. |
| `NYC_MCP_RATE_LIMIT` | `60/min` | Per-token token bucket (burst 20). Units: `sec`, `min`, `hour`. Over limit: `429` + `Retry-After`. |
| `NYC_MCP_TOOL_TIMEOUT_S` | `30` | Per-tool-call limit (also applies on stdio). A timeout is a tool error: `tool 'x' timed out after 30s`. |

* A non-loopback `--host` with no token configured refuses to start (exit 2). Loopback with
  no token starts with a warning and no authentication.
* Missing or wrong token: `401` with `WWW-Authenticate: Bearer`. Tokens are compared in
  constant time and never logged.
* Request bodies over 1 MiB: `413`.
* `GET /healthz` is unauthenticated and returns only `{"status","version","tools"}`:

```sh
curl -s http://127.0.0.1:8765/healthz        # {"status": "ok", "version": "0.1.0", "tools": 36}
curl -s -X POST http://127.0.0.1:8765/mcp \
  -H "Authorization: Bearer $NYC_MCP_TOKENS" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl","version":"0"}}}'
```

TLS is not terminated here; put a reverse proxy in front for anything off-host.

Settings come from the environment or `.env` (see `.env.example` at the repo root).
Nothing is required for the public feeds; `MTA_BUS_TIME_API_KEY` and `NY511_API_KEY`
unlock the key-gated ones. Without a key those feeds report `configured: false` in
`feed_health`, with `status: "never_fetched"` until something tries to read them (no
tool does today); a read attempt turns that into `status: "error"` with
`last_error.kind = "not_configured"`. Note that `feed_health` returns `FeedHealth`
rows rather than an Envelope, so the field is `last_error`, not `error`.

### DuckDB store

`query_warehouse`, `density_now`, and `density_history` read the DuckDB file at
`NYC_LIVE_DUCKDB_PATH` (default `./data/nyc_live.duckdb`). The server is a reader:

* If the file exists it is opened **read-only**, so it can coexist with other readers.
  Feed telemetry (`feed_fetches`, `camera_frame_fetches`) is then not recorded by this
  process.
* If the file does not exist yet (fresh checkout, `nyc-vision` never ran) it is created
  **writable** once so the frozen schema exists and the warehouse has tables to describe.
  In that case telemetry is recorded.
* If the file cannot be opened at all (another process holds the write lock, corrupt file)
  the server still starts; the store-backed tools return `status="error"`,
  `error.kind="internal"` with the reason, and `feed_health.store.open` is `false`.

## Tools

Every data tool returns an `Envelope` (`nyc_live.contracts.Envelope`) serialised as JSON:
`feed`, `status` (`fresh` | `stale` | `error`), `fetched_at`, `stale_after`, `records`,
`error`, `query`, `total_before_filter`, `truncated`. `stale` means the last good snapshot
is being served and `error` explains why it could not be refreshed; `error` means no usable
data (`records == []`, `error` set). Feed failures are never MCP `isError` results; that is
reserved for invalid arguments (for example `lat` without `lon`).

| Tool | Returns | Filters | Freshness |
|------|---------|---------|-----------|
| `list_cameras` | `Envelope[Camera]` | `lat`, `lon`, `radius_m`, `limit`, `online_only` | 10 min |
| `nearby_cameras` | `Envelope[Camera]` nearest first | `lat`, `lon` (required), `radius_m`, `limit` | 10 min |
| `get_camera_frame` | MCP image block + `Envelope[CameraFrame]` | `camera_id`, or `lat`/`lon`/`radius_m` for the nearest online camera | 2 s per camera; frames are memory-only |
| `subway_arrivals` | `Envelope[SubwayArrival]` soonest first | `stop_id` (station or platform), `lat`, `lon`, `radius_m`, `horizon_s`, `limit` | 30 s |
| `subway_alerts` | `Envelope[SubwayAlert]` | `route_id`, `lat`, `lon`, `radius_m` (via stops served nearby), `limit` | 60 s |
| `citibike_status` | `Envelope[BikeStation]` | `lat`, `lon`, `radius_m`, `limit` | 60 s |
| `nearby_311` | `Envelope[ServiceRequest]` | `lat`, `lon`, `radius_m`, `complaint_type`, `limit` | 5 min |
| `weather_now` | `Envelope[WeatherReport]` | `lat`, `lon`, `radius_m` (default 50 km), `limit` | 5 min |
| `query_warehouse` | `Envelope[WarehouseResult]` | `sql` (single SELECT/WITH over the read-only tables), `max_rows` | computed per call |
| `feed_health` | per-feed `FeedHealth` list + store status | none | instant, no fetch |
| `density_now` | `Envelope[CameraDensity]` per camera | `lat`, `lon`, `radius_m`, `camera_id`, `window_s`, `limit` | 60 s |
| `density_history` | `Envelope[CameraDensity]` per camera and bucket | `camera_id`, `lat`, `lon`, `radius_m`, `hours`, `bucket_s`, `limit` | 60 s |

`density_now` / `density_history` return `status="error"`, `error.kind="not_configured"`
("nyc-vision has not produced density samples yet") until Phase 3's detector has written
`density_samples` rows. That is the honest answer, not a fault.

## Layout

```
packages/nyc-mcp/src/nyc_mcp/
  server.py     create_server(services=None) -> FastMCP; all tool definitions
  __main__.py   `nyc-mcp` console script: --http, --host, --port, --path, --token-file, --log-level
  http_guard.py bearer auth, rate limit, body cap, /healthz, tool timeout
src/nyc_live/services/
  registry.py   build_services / open_services: one httpx client, FeedRegistry, frame source, store
  nearby.py     nearby(envelope, GeoQuery, limit), geo_query(lat, lon, radius_m)
  subway.py     subway_arrivals(trips, stops, query|stop_id, horizon, limit), alerts_near(...)
  cameras.py    camera_frame(frames, camera_id, store) -> Envelope[CameraFrame], nearest_camera
  density.py    density_now(store, query, window), density_history(store, query, window, bucket)
  warehouse.py  warehouse(store, sql) -> Envelope[WarehouseResult]
```

Tests: `tests/services/` (pure functions over hand-built envelopes and an in-memory
DuckDB) and `tests/mcp/` (in-process `fastmcp.Client` against `create_server` with fake
adapters; no network).

<!-- mcp-name: io.github.arinze-okigbo/nyc-live -->
