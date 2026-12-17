# nyc-dash

FastAPI + MapLibre GL / deck.gl dashboard over the `nyc-live` service layer.

```bash
just dash                       # or: uv run nyc-dash
uv run nyc-dash --host 0.0.0.0 --port 9000 --reload --log-level debug
uv run nyc-dash --demo          # replay the bundled recording
```

Without a clone: `uvx --from 'git+https://github.com/arinze-okigbo/nyc-live@claude/confident-tesla-krwwhc#subdirectory=packages/nyc-dash' nyc-dash` (add `--demo` for the replay). Tested; add `--system-certs` to `uvx` behind a TLS-intercepting proxy.

Then open <http://127.0.0.1:8080>. API docs are at `/docs`.

This process reads `nyc_live.services` only. It never fetches an upstream itself, never
imports `nyc_live.feeds`, and never fabricates a record: a feed that is down comes back
empty with the error attached, and the corresponding map layer is hidden.

## API

| Endpoint | Returns |
|---|---|
| `GET /api` | the route table (key, label, feed, geo support, description) |
| `GET /api/<feed>` | that feed's `contracts.Envelope`, serialised unchanged |
| `GET /api/health` | `FeedRegistry.health()` plus the DuckDB store state |
| `GET /api/stream` | Server-Sent Events, one envelope per feed per cycle |
| `GET /api/semantic/*`, `GET /api/nyc_311/grid` | question answers and the 311 grid (below) |
| `GET /` | the single-page dashboard (`static/index.html`, 13 scripts in `static/js/`, 9 stylesheets in `static/css/`) |

Feed keys (aliases in brackets): `dot_cameras` (`cameras`), `density`, `subway_arrivals`
(`subway`), `mta_subway` (`subway_trips`), `mta_subway_stops` (`subway_stops`, `stops`),
`mta_subway_alerts` (`subway_alerts`, `alerts`), `citibike` (`bikes`), `nyc_311` (`311`),
`dohmh_inspections` (`inspections`), `weather`, `mta_bus` (`bus`), `ny511_cameras`
(`ny511`), `ny511_events` (`incidents`), `mta_elevator_outages` (`elevators`, `ada`),
`air_quality`, `mta_subway_shapes` (`subway_shapes`) and `camera_density_history`. The full
table with defaults is in `docs/dashboard.md`.

Every feed response is the whole envelope:

```json
{"feed": "citibike", "status": "fresh", "fetched_at": "...", "stale_after": "...",
 "records": [...], "error": null, "query": null, "total_before_filter": 2189,
 "truncated": false}
```

* `fresh` — younger than the feed's TTL.
* `stale` — the TTL expired and the refresh failed; `records` is the last good snapshot
  taken at `fetched_at` and `error` says why it could not be refreshed.
* `error` — no usable data; `records` is `[]` and `error` says why.

A down feed is **HTTP 200 with `status="error"`**, because the browser needs the envelope
to render that layer's status pill. HTTP 4xx is reserved for bad requests: an unknown feed
key (404), `lat` without `lon` (400), a geo filter on a feed whose records have no
coordinates such as `mta_subway` (400), out-of-range arguments (422).

Query arguments, where the service layer supports them: `lat`, `lon`, `radius_m` (default
per feed), `limit`; plus `stop_id` and `horizon_s` (`subway_arrivals`), `complaint_type`
(`nyc_311`), `camera_id` and `window_s` (`density`). Filtered responses set `query`,
`total_before_filter`, `truncated`, and `distance_m` on each record.

## Live updates

`GET /api/stream` (`text/event-stream`) pushes one event per feed per cycle, then a
`health` event, then waits `interval_s` (default 15, keepalive comments every ~15 s):

```
event: ready
data: {"feeds": ["subway_arrivals", ...], "interval_s": 15.0, "server_time": "..."}

event: citibike
data: {"feed": "citibike", "status": "fresh", ...}

event: health
data: {"checked_at": "...", "store": {...}, "feeds": [...]}
```

Arguments: `feeds` (comma-separated keys; defaults to the map layers), `interval_s`
(0.5–300), `cycles` (stop after N cycles; 0 = until the client disconnects), and the same
`lat`/`lon`/`radius_m`/`limit` as the feed endpoints. A feed that fails is pushed as its
own `status="error"` envelope, so one dead feed never stops the others from updating. The
stream does not bypass the cache: `CachedFeed` still enforces each feed's TTL.

**Polling fallback.** Every event name is also a `GET /api/<feed>` endpoint returning the
identical envelope, so a client that cannot hold an SSE connection open (no `EventSource`,
a buffering proxy, a stream error) polls those endpoints on the same cadence instead.
`static/js/data-sync.js` switches to `setInterval` polling on the first `EventSource` error and
shows "polling every 15s" in the connection pill.

## Frontend

One `index.html` plus plain scripts and stylesheets; no build step (file list in
`docs/dashboard.md`). MapLibre GL and deck.gl are loaded from pinned CDN URLs
(`unpkg.com/maplibre-gl@4.7.1`, `unpkg.com/deck.gl@9.0.0`) and the basemap is OpenFreeMap's
keyless `liberty` style, so the map needs `unpkg.com` and `tiles.openfreemap.org`. No API key
anywhere.

The sidebar has Now, Alerts and Layers tabs (Shift+1/2/3). Layers (`FEEDS` in
`map-layers.js`): subway trains at their next stop's coordinates (stop coordinates come from the
static stops feed; nothing is interpolated between stations), air quality, Citi Bike stations
coloured by how full they are, 311 requests (city-zoom clusters, then points), crowd density
(HeatmapLayer over nyc-vision aggregates), DOT camera locations, elevator outages, buses, 511NY
incidents and restaurant grades, plus a weather badge. Only subway trains and air quality are on
by default.

Degradation is per layer, driven only by `envelope.status`: `fresh` shows the record count
and fetch time, `stale` keeps the last good records on the map and shows "last good
HH:MM:SS" plus the refresh error, `error` hides that layer and shows
`envelope.error.message`. Nothing is ever drawn from placeholder data, and one dead feed
changes nothing about the others. If the CDN itself is unreachable, a banner says so and
the status pills keep working without a map.

## Semantic answers, the 311 grid and demo mode

### `/api/semantic/*`

The agent-question layer (`nyc_live.services.semantic`) over HTTP. Every endpoint returns
the `SemanticAnswer` JSON exactly as the MCP tools do (`semantic_version`, `tool`,
`asked_at`, `scope`, `summary`, `sections`, `provenance`, `counts`). A section is either
`{kind:"section", ...}` or `{kind:"missing", reason, message}`; a missing one is shown as
missing, never filled in.

| Endpoint | Query |
|---|---|
| `/api/semantic/city_now` | `borough` |
| `/api/semantic/transit_status` | `line`, `mode` (all/subway/rail/ferry/bus) |
| `/api/semantic/is_it_unusual` | `metric`, `borough`, `at` |
| `/api/semantic/history` | `metric` (required), `scope_type=city`, `scope_id=nyc`, `bucket=hour`, `agg=avg`, `start`, `end`, `limit=500` |

A `ValueError` from the service layer is HTTP 422 `{"detail": "..."}`. With no DuckDB store
the answer is still 200, with Missing sections (`no_store`). Naive `at`/`start`/`end` mean
UTC. Each distinct query is cached in-process for 30 s; errors are not cached.

### `/api/nyc_311/grid?zoom=8..16&borough=`

The whole cached 311 snapshot (not a page) binned into the same screen-space grid the page
draws as city clusters: 80 px cells in deck.gl's 512 px-tile Web Mercator space at an integer
zoom, each cell at its members' centroid. Response: the envelope's `feed`, `status`,
`fetched_at`, `stale_after`, `upstream_generated_at`, `error`, then `zoom`, `total_records`,
`located_records` and `cells: [{lon, lat, count, top_type}]`. `total_records` is the snapshot
size after the borough filter, `located_records` those with coordinates, and the cell counts
sum to `located_records`. A feed in error gives `status: "error"` and `cells: []`.

### Demo mode

    nyc-dash record-demo --out DIR     # record the live state now
    nyc-dash --demo [DIR]              # serve a recording; no network, no Services built

`record-demo` asks for every registered route with the arguments the page sends, plus the
semantic answers (`city_now`, `transit_status`, `is_it_unusual`, and one `history` per metric
with a city scope) and `/api/health`, and writes gzipped JSON: `manifest.json`,
`feeds/<key>.json.gz`, `health.json.gz`, `semantic.json.gz`. Each feed is capped at 600
records (`truncated: true` when cut). The default directory is
`src/nyc_dash/demo_snapshot/`, committed. Feeds that were down at recording time are
recorded as `status: "error"`, as they were.

In demo mode `GET /api` carries `demo: {enabled, recorded_at, source, note}` (`null` live),
and `/api/<feed>`, `/api/stream`, `/api/health` and `/api/semantic/*` replay the recording
byte for byte. Envelopes keep their original `fetched_at`, `stale_after` and `status`, so an
old recording reads as stale and is never re-stamped as fresh. Query arguments (`limit`,
`lat`, ...) are ignored for feeds: you get the recorded page. A semantic query that was not
recorded is 404; a `history` query for a recorded metric and scope returns that recording,
whose `data` states its own bucket, aggregate and window. `--demo` cannot be combined with
`--reload`.

## Tests

`tests/dash/` drives the app through `TestClient` / `httpx.ASGITransport` with fake
adapters behind the real `CachedFeed`, so no network and no on-disk DuckDB is touched.
`tests/dash/test_first_paint.py` is the browser half of the Phase 4 gate (first paint under
2 s on a warm cache). It needs the `playwright` package (in the `dev` group) plus reachable
`unpkg.com` / `tiles.openfreemap.org`, and skips with a reason naming whichever is missing. On
2026-12-17 it ran here with 2 passed and 3 skipped because `unpkg.com` was unreachable.
`docs/upgrade-log.md` (Phase 7) records a warm first paint of 160 to 276 ms in the lane runs.
