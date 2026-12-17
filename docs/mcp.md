# nyc-mcp: install and tool reference

`nyc-mcp` (`packages/nyc-mcp/src/nyc_mcp/server.py`) is a FastMCP server over the service layer in `src/nyc_live/services/`. It exposes 36 tools, 4 prompts and 3 resources (counted on 2026-12-17 with `create_server()` and `list_tools()`, `list_prompts()`, `list_resources()` plus `list_resource_templates()`). This page covers installation, the response shapes, each tool's parameters and failure behaviour, the DuckDB store policy, and the HTTP transport. The tool docstrings (`server.py`, `raw_tools.py`, `semantic_tools.py`) are the source of truth; this page restates them. For the one-paragraph version, see `packages/nyc-mcp/README.md`.

The 36 tools come in two families:

* **Raw feed tools** return an `Envelope[T]` (below): `list_cameras`, `nearby_cameras`, `get_camera_frame`, `subway_arrivals`, `subway_alerts`, `subway_route_shapes`, `bus_positions`, `citibike_status`, `nearby_311`, `weather_now`, `air_quality`, `collisions`, `permitted_events`, `street_closures`, `restaurant_inspections`, `elevator_outages`, `traffic_events_511`, `rail_trips`, `commuter_rail_alerts`, `ferry_trips`, `density_now`, `density_history`, `camera_density_history`, `query_warehouse`.
* **Question tools** return a `SemanticAnswer` (below), or a small status object for the place tools: `city_now`, `near_me`, `transit_status`, `is_it_unusual`, `what_changed`, `crowd_level`, `history_query`, `data_catalog`, `feed_health`, `locate`, `resolve_place`, plus the legacy `feed_health_v0`.

## Install

From a checkout with `uv` installed:

```sh
uv sync --all-packages --group dev          # or: just sync
uv run nyc-mcp --help
```

Settings come from the environment or `.env` (`src/nyc_live/config.py`; see `.env.example`). Nothing is required for the public feeds. `MTA_BUS_TIME_API_KEY` and `NY511_API_KEY` unlock the key-gated feeds (`mta_bus`, `ny511_cameras`, `ny511_events`); without them those feeds report `not_configured`. The DuckDB file is `$NYC_LIVE_DATA_DIR/nyc_live.duckdb` unless `NYC_LIVE_DUCKDB_PATH` is set; you do not need to set both.

### Claude Code

Without a clone, straight from GitHub (needs `uv`; add `--system-certs` to `uvx` behind a TLS-intercepting proxy). `NYC_LIVE_DATA_DIR` should point at the directory `nyc-collect backfill` filled, so the server finds the history. This form was run from a clean `HOME` on 2026-12-17 (`docs/evidence/stranger-answer-2026-12-17.md`):

```sh
claude mcp add nyc-live -e NYC_LIVE_DATA_DIR=$HOME/.nyc-live -- \
  uvx --from 'git+https://github.com/arinze-okigbo/nyc-live@claude/confident-tesla-krwwhc#subdirectory=packages/nyc-mcp' nyc-mcp
```

From a checkout, stdio transport, the default:

```sh
claude mcp add nyc-live -- uv run --directory /path/to/nyc-live nyc-mcp
claude mcp list        # should show: nyc-live: uv run --directory ... nyc-mcp - ✓ Connected
claude mcp get nyc-live
```

`/path/to/nyc-live` must be the absolute path of the checkout; `uv run --directory` resolves the workspace and virtualenv from there.

### Claude Desktop

Add this to `claude_desktop_config.json` and restart Claude Desktop:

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

If `uv` is not on the PATH that Claude Desktop inherits, use its absolute path as `command`.

### Streamable HTTP (`--http`)

`packages/nyc-mcp/src/nyc_mcp/__main__.py` accepts `--http`, `--host` (default `127.0.0.1`), `--port` (default `8765`), `--path` (default `/mcp`), `--token-file`, and `--log-level`. Logging always goes to stderr because stdout is the MCP wire on stdio.

```sh
uv run nyc-mcp --http --host 127.0.0.1 --port 8765     # endpoint: http://127.0.0.1:8765/mcp
claude mcp add --transport http nyc-live http://127.0.0.1:8765/mcp
```

Guards on the HTTP transport (`packages/nyc-mcp/src/nyc_mcp/http_guard.py`; `docs/security.md`):

* Bearer tokens come from `NYC_MCP_TOKENS` (comma-separated) and/or `--token-file` (one per line, `#` comments). With tokens configured, a request without a valid `Authorization: Bearer <token>` gets 401. The server refuses to start on a non-loopback `--host` with no token.
* `NYC_MCP_RATE_LIMIT` is per token, for example `120/min`; the default is 60/min with a burst of 20. Over the limit is 429 with `Retry-After`.
* Request bodies over 1 MiB get 413.
* `NYC_MCP_TOOL_TIMEOUT_S` (default 30) bounds each tool call, on stdio too; a hung tool becomes an error naming the tool.
* `GET /healthz` needs no token.

The Claude Code HTTP form was tested with a token (`Connected`) and with a wrong one (HTTP 401); see `docs/clients.md`.

`just mcp` forwards its arguments to `uv run nyc-mcp`.

## The Envelope every tool returns

Every raw feed tool returns `nyc_live.contracts.Envelope` serialised with `model_dump(mode="json")`:

```json
{
  "feed": "citibike",
  "status": "fresh",
  "fetched_at": "2026-09-08T14:02:11.412Z",
  "stale_after": "2026-09-08T14:03:11.412Z",
  "records": [],
  "error": null,
  "query": {"lat": 40.7484, "lon": -73.9857, "radius_m": 500.0},
  "total_before_filter": 2103,
  "truncated": false,
  "upstream_generated_at": null
}
```

| Field | Meaning |
|-------|---------|
| `feed` | `FeedName` the records came from. |
| `status` | `fresh`: snapshot younger than the feed's TTL. `stale`: TTL expired and the refresh failed; `records` is the last good snapshot and `error` explains why it could not be refreshed. `error`: no usable data; `records` is empty and `error` says why. |
| `fetched_at` | When the served snapshot was fetched. `null` on `error`. |
| `stale_after` | `fetched_at` plus the feed's TTL (`contracts.DEFAULT_TTL`), or the upstream's larger published TTL for GBFS. `null` on `error`. |
| `records` | The typed records. Always `[]` when `status` is `error`. |
| `error` | `FeedError`: `kind` (`not_configured`, `upstream_http`, `upstream_timeout`, `upstream_parse`, `rate_limited`, `not_found`, `internal`), `message`, `feed`, `url`, `upstream_status`, `occurred_at`, `retry_after_s`. `null` when `fresh`. |
| `query` | The `GeoQuery` that was applied (`lat`, `lon`, `radius_m`), or `null` if none was. |
| `total_before_filter` | Size of the whole snapshot before geo and limit filtering. |
| `truncated` | `true` when `limit` cut the result. |
| `upstream_generated_at` | The data's own as-of time when the upstream publishes one (for example 311, which runs a day or more behind a fresh fetch). `null` means the upstream gives none, not "now". |

How a client should read it, in order:

1. Check `status`. Do not assume success because the call did not fail.
2. On `stale`, use `records` but show `fetched_at` as the data's age and surface `error.message`. A snapshot stays servable as stale for TTL plus 30 minutes (`DEFAULT_MAX_STALE` in `src/nyc_live/cache.py`), after which the feed reports `error`.
3. On `error`, there is nothing to render. `error.kind` tells you whether to retry (`upstream_timeout`, `rate_limited` with `retry_after_s`), refresh an id (`not_found`), or stop (`not_configured`).
4. When `query` is set, every record carries `distance_m` and results are nearest first (`src/nyc_live/geo.py::filter_nearby`).

Feed failures are never MCP `isError` results. `isError` is reserved for invalid arguments, for example `lat` given without `lon`, or `get_camera_frame` called with neither `camera_id` nor a point.

## Tools

### `list_cameras`

Parameters: `lat`, `lon` (optional, together), `radius_m` (default 1000), `limit` (default 200), `online_only` (default false).

Returns `Envelope[Camera]` from `FeedName.DOT_CAMERAS` (10 minute TTL): `id`, `source`, `name`, `lat`, `lon`, `is_online`, `image_url`, `area`, `roadway`, `direction`. DOT camera ids are UUIDs that rotate, so do not cache them across days. With a point, only cameras within `radius_m`, nearest first; otherwise the first `limit` cameras. `online_only` filters after the geo filter and keeps `total_before_filter` at the snapshot size.

When the feed is down: `stale` serves the last known list; `error` means no list is available and `error.message` says why (implemented by `CameraListAdapter` in `src/nyc_live/feeds/cameras.py`).

### `nearby_cameras`

Parameters: `lat`, `lon` (required), `radius_m` (default 1000), `limit` (default 20).

Same data and freshness as `list_cameras`; `distance_m` is set on every record. Same failure behaviour.

### `get_camera_frame`

Parameters: `camera_id`, or `lat` and `lon` with `radius_m` (default 1000) to pick the nearest online camera. One of the two is required.

Returns an MCP image content block (JPEG) followed by a text block holding an `Envelope[CameraFrame]` from `FeedName.DOT_CAMERA_FRAMES`: `camera_id`, `fetched_at`, `stale_after` (about 2 s later; `CAMERA_FRAME_MIN_INTERVAL`), `content_type`, `byte_size`, `width`, `height`. The bytes are excluded from the JSON. `CameraFrameSource` in `src/nyc_live/feeds/cameras.py` serves a buffered frame if it is younger than 2 s, otherwise waits on the per-camera rate limiter and fetches. Frames live in memory only; see `docs/privacy.md`.

When something is down, no image block is returned and the envelope explains:

* `error.kind="not_found"`: the id is unknown or has rotated (upstream 404); re-run `list_cameras`. Also used when no online camera is within `radius_m` of the point.
* Other kinds (`upstream_http`, `upstream_timeout`, `upstream_parse` for a non-JPEG body): the frame fetch failed.
* If a point was given and the camera list itself is in `error`, the camera list's error envelope is returned as-is, so `feed` will read `dot_cameras` rather than `dot_camera_frames`.

### `subway_arrivals`

Parameters: `stop_id` (a GTFS stop such as `127` or a platform such as `127N`), `lat`, `lon`, `radius_m` (default 500), `horizon_s` (default 1800), `limit` (default 50). `stop_id` and the point may be combined.

Returns `Envelope[SubwayArrival]` under `FeedName.MTA_SUBWAY`, soonest first: `stop_id`, `stop_name`, `route_id`, `trip_id`, `direction` (`N`/`S`), `arrival` (UTC), `eta_s`, and the platform's `lat`/`lon`/`distance_m`. Built by `src/nyc_live/services/subway.py::subway_arrivals` from the realtime trips feed (30 s TTL) joined to the static stop list (24 h TTL). Parent station ids match every platform beneath them. Only arrivals inside `horizon_s` are returned.

When a feed is down: if either the trips or the stops envelope is `error`, the result is an `error` envelope carrying that feed's error. If either is `stale`, the result is `stale` with the error attached and ETAs come from the older snapshot; treat them as approximate. `fetched_at` and `stale_after` are those of the trips feed.

### `subway_alerts`

Parameters: `lat`, `lon`, `radius_m` (default 800), `route_id` (for example `A` or `7`, case-insensitive), `limit` (default 100).

Returns `Envelope[SubwayAlert]` from `FeedName.MTA_SUBWAY_ALERTS` (60 s TTL): `id`, `header`, `description`, `active_from`, `active_until`, `routes`, `stop_ids`, `effect`. `updated_at` is always `null` (the MTA publishes it only in a protobuf extension the project does not compile; see the `src/nyc_live/feeds/transit.py` docstring). With a point, an alert is kept when it names a route or stop served within `radius_m`; the join goes through the static stop list (`services/subway.py::alerts_near`).

When a feed is down: `stale` serves the last alerts; `error` means the alerts feed is unavailable. If the stop list is in `error` while a point was given, the alerts come back unfiltered and `query` is left `null` to signal that no geo filter was applied.

### `subway_route_shapes`

Parameters: `route_id` (for example `1` or `A`; case-sensitive, exactly as GTFS publishes it), `limit` (default 500).

Returns `Envelope[SubwayRouteShape]` from `FeedName.MTA_SUBWAY_SHAPES` (24 hour TTL, the same static bundle and cadence as `mta_subway_stops`): one record per `shape_id` with an ordered `points` list of `(lat, lon)` pairs, plus `route_id` and `direction` (`N`/`S`). A route has many shapes -- branches, express/local segments, both directions, from 2 up to 35 in the live bundle -- never one polyline per route; group results by `route_id` to draw every shape belonging to a route, or read one `shape_id` for a single exact path. A shape has no single lat/lon of its own (it is a polyline, not a point), so `lat`/`lon`/`radius_m` geo-filtering is not offered here; filter by `route_id` instead.

When the feed is down: `stale` means these are the last-fetched shapes (rare, given the 24 h TTL) with the error attached; `error` means the static GTFS bundle could not be fetched or parsed (implemented by `SubwayShapesAdapter` in `src/nyc_live/feeds/transit.py`).

### `bus_positions`

Parameters: `lat`, `lon`, `radius_m` (default 1000), `route_id` (matched case-insensitively as a substring of the upstream's raw SIRI line ref, e.g. `M15` matches `MTA NYCT_M15`), `limit` (default 100).

Returns `Envelope[BusVehicle]` from `FeedName.MTA_BUS` (SIRI VehicleMonitoring, 30 s TTL): `vehicle_id`, `route_id`, `trip_id`, `lat`, `lon`, `bearing`, `timestamp`, and -- present on about 99.9% of active buses, `null` on the rest -- `next_stop_id`, `next_stop_name`, `next_stop_eta`, `next_stop_distance_m`, `stops_away`, and `occupancy` (a free-text string such as `manySeatsAvailable`). With `lat`/`lon`, only buses within `radius_m` are returned, nearest first with `distance_m` set; otherwise the first `limit` of all active buses system-wide (`BusPositionsAdapter` in `src/nyc_live/feeds/bus.py`).

This feed is key-gated on `MTA_BUS_TIME_API_KEY`: until that env var is set, every call returns `status="error"` with `error.kind="not_configured"` and no records; that is expected, not a bug. An upstream `ErrorCondition` (e.g. a rejected key) arrives as an HTTP 200 and is surfaced as `error.kind="upstream_http"`. `status="stale"` serves the last good positions with the error attached explaining why the refresh failed; other `error` kinds mean MTA Bus Time was unreachable or returned something unparseable.

### `citibike_status`

Parameters: `lat`, `lon`, `radius_m` (default 1000), `limit` (default 50).

Returns `Envelope[BikeStation]` from `FeedName.CITIBIKE` (60 s TTL, or the GBFS-published `ttl` if larger): `station_id`, `name`, `capacity`, `bikes_available`, `ebikes_available` (may be `null` when the feed does not publish it), `docks_available`, `is_renting`, `is_returning`, `is_installed`, `last_reported`, `lat`, `lon`. Without a point, the first `limit` of roughly 2,000 stations.

When the feed is down: `stale` serves the last counts; `error` means the GBFS root or one of its child feeds was unreachable or did not parse (`CitiBikeAdapter` in `src/nyc_live/feeds/micromobility.py`).

### `nearby_311`

Parameters: `lat`, `lon`, `radius_m` (default 1000), `limit` (default 50), `complaint_type` (case-insensitive substring, for example `noise`).

Returns `Envelope[ServiceRequest]` from `FeedName.NYC_311` (5 minute TTL): the newest 20,000 requests city-wide, newest first (`Nyc311Adapter` in `src/nyc_live/feeds/socrata.py`; a recency query, not a calendar window, because the dataset publishes in daily batches and lags the clock by a day or more). `upstream_generated_at` is the newest `created_date`, so it shows how far behind the data is, with `created_at`, `closed_at`, `agency`, `complaint_type`, `descriptor`, `status`, `borough`, `incident_zip`, `incident_address`, `location_type`, and `lat`/`lon` when the city geocoded the request. Ungeocoded requests are kept in the snapshot but dropped whenever a point is given.

When the feed is down: `stale` serves the last page set; `error` means `data.cityofnewyork.us` was unreachable or the rows did not parse.

### `weather_now`

Parameters: `lat`, `lon`, `radius_m` (default 50 000), `limit` (default 10).

Returns `Envelope[WeatherReport]` from `FeedName.WEATHER` (5 minute TTL): one record per NWS observation station resolved from the Central Park, LaGuardia, and JFK lookup points (`WeatherAdapter` in `src/nyc_live/feeds/weather.py`), each with `station_id`, `station_name`, `lat`, `lon`, an `observation` (`observed_at`, `text`, `temperature_c`, `dewpoint_c`, `humidity_pct`, `wind_speed_kmh`, `wind_gust_kmh`, `wind_direction_deg`, `pressure_pa`, `visibility_m`, `precip_last_hour_mm`; `null` when weather.gov reports null), a short `forecast` list, and `alerts`: any currently active NWS `alerts.weather.gov` entries for the station's area (heat advisories, flood warnings, and the like), each with `id`, `event`, `headline`, `severity` (`Extreme`/`Severe`/`Moderate`/`Minor`/`Unknown`), `urgency`, `area_desc`, `effective`, `expires`. An empty `alerts` list is the normal, common case, not a failure. The default 50 km radius means the nearest station is always included.

When the feed is down: a single failing lookup point is skipped and logged; the snapshot still succeeds with the others. `error` means no station could be fetched at all, and `error.message` lists the reason per lookup point.

### `query_warehouse` (deprecated)

Deprecated in favour of `history_query` and removed no earlier than v0.4. It still works and its Envelope keys are unchanged, but the response carries a top-level `deprecation` object naming the replacement and the removal version. `history_query` takes no SQL.

Parameters: `sql` (required), `max_rows` (default 500, clamped to 1 to 5000).

Returns `Envelope[WarehouseResult]` from `FeedName.WAREHOUSE` with exactly one record: `sql`, `columns`, `rows`, `row_count`, `truncated`, `elapsed_ms`. `stale_after == fetched_at`, so re-run rather than cache. Only a single `SELECT` or `WITH` statement over `cameras`, `camera_frame_fetches`, `density_samples`, `feed_fetches`, `bike_station_status`, `weather_observations`, `service_requests_311`, and `subway_positions` is accepted (`WAREHOUSE_READ_ONLY_TABLES` in `contracts.py`, enforced by `Store.query_readonly` in `src/nyc_live/store.py`). Timestamps come back as ISO-8601 UTC strings.

When it cannot answer: DML, DDL, multiple statements, or an unknown table produce `status="error"`, `error.kind="internal"`, with the reason in `error.message`. The same kind is used when the DuckDB file could not be opened. Tables may be empty on a fresh install; that is an empty `rows` list with `status="fresh"`, since an empty query result is a real answer.

### `feed_health`

Parameters: `refresh` (default false). Returns a `SemanticAnswer` with one section per feed (status, last success, last error, consecutive failures) and one for the warehouse. `refresh=false` reads cached state and fetches nothing; `refresh=true` fetches every feed first, respecting TTLs. Key-gated feeds (`mta_bus`, `ny511_cameras`, `ny511_events`) are shown as not configured. Call it first when another tool returns Missing sections or an error status, to see whether one feed or all of them are affected.

### `feed_health_v0`

Deprecated: use `feed_health`. No parameters, no fetch. This is the original plain status object, not an Envelope:

```json
{
  "checked_at": "...",
  "store": {"path": "data/nyc_live.duckdb", "open": true, "read_only": true},
  "feeds": [ {"feed": "...", "configured": true, "status": "fresh", "ttl_s": 60.0,
              "last_ok_at": "...", "last_error": null, "consecutive_failures": 0,
              "record_count": 2103}, ... ]
}
```

Each entry is a `FeedHealth` from `FeedRegistry.health()` (`src/nyc_live/cache.py`). `status` is `never_fetched` until some tool has read that feed in this process; after that it is `fresh`, `stale`, or `error`. Key-gated feeds show `configured: false`.

### `density_now`

Parameters: `lat`, `lon`, `radius_m` (default 1000), `camera_id`, `window_s` (default 300), `limit` (default 100).

Returns `Envelope[CameraDensity]` from `FeedName.DENSITY` (60 s TTL): one record per camera with samples in the trailing `window_s`, carrying `person_mean`, `vehicle_mean`, `person_max`, `vehicle_max` (counts per frame), `sample_count`, `latest_ts`, `name`, `lat`, `lon`. Computed by `src/nyc_live/services/density.py` from `density_samples` in DuckDB; aggregates only, no imagery.

When it cannot answer: while `density_samples` has no rows in the window (nyc-vision has not run against this DuckDB file), `status="error"`, `error.kind="not_configured"` with a message saying no samples exist in the window. That is expected on a fresh install, not a fault: only `nyc-vision` writes density (`docs/vision.md`); `nyc-collect` does not. `error.kind="internal"` means the DuckDB file could not be opened, the query failed, or samples exist but no camera in the window has a location in the `cameras` table.

### `density_history`

Parameters: `camera_id`, `lat`, `lon`, `radius_m` (default 1000), `hours` (default 24), `bucket_s` (default 900), `limit` (default 500).

Returns `Envelope[CameraDensity]`, one record per (camera, bucket) with `window_start`/`window_end` set to the bucket bounds, ordered by camera then time. `limit` caps the number of rows and sets `truncated`. Failure behaviour is the same as `density_now`.

### `camera_density_history`

Parameters: `camera_id` (required), `since_s` (default 3600), `bucket_s` (optional; defaults to about `since_s / 120`, minimum 30 s, so a chart gets roughly 120 points), `limit` (default 500).

Returns `Envelope[CameraDensity]`, one record per time bucket over the trailing `since_s` seconds for `camera_id`: `person_mean`, `vehicle_mean`, `person_max`, `vehicle_max`, `sample_count`, `window_start`, `window_end`, `latest_ts`. This is `density_history` narrowed to one required camera with chart-friendly bucketing; use `density_history` directly for multi-camera or geo-filtered queries. `status="error"`, `error.kind="not_configured"` until nyc-vision has written `density_samples` for this camera; `error.kind="internal"` means `camera_id` was empty or the DuckDB file could not be opened.

### `air_quality`

Parameters: `limit` (default 20). `Envelope[AirQualityReading]` from `FeedName.AIR_QUALITY` (Open-Meteo, keyless): `observed_at`, `us_aqi`, `pm2_5`, `pm10`, `ozone`, `nitrogen_dioxide`, and the lat/lon of the model grid point. This is modelled output, not an EPA monitor reading; any pollutant can be `null`.

### `collisions`

Parameters: `lat`, `lon`, `radius_m` (default 500), `borough`, `limit` (default 50). `Envelope[Collision]` from NYPD motor vehicle collisions (Socrata `h9gi-nx95`). Historical, not live: the newest crash is typically 2 to 4 days old, so check `fetched_at` and each `crashed_at`. Ungeocoded crashes are dropped under a geo filter.

### `permitted_events`

Parameters: `borough`, `limit` (default 50). `Envelope[PermittedEvent]` (Socrata `tvpp-9vvx`): parades, street fairs, sports, filming. The dataset has no coordinates, so there is no geo filter; `event_id` is not unique, and recurring permits publish one row per occurrence.

### `street_closures`

Parameters: `lat`, `lon`, `radius_m` (default 1000), `borough`, `limit` (default 50). `Envelope[StreetClosure]` (Socrata `i6b5-j7bu`): construction closures by block, with `lines` (polylines of the closed blocks) and a representative lat/lon.

### `restaurant_inspections`

Parameters: `lat`, `lon`, `radius_m` (default 500), `limit` (default 50). `Envelope[RestaurantInspection]` from DOHMH (6 hour TTL): the latest inspection per restaurant. A `null` grade is a pending or ungraded visit, not a failing grade.

### `elevator_outages`

Parameters: `station` (case-insensitive substring), `limit` (default 100). `Envelope[ElevatorOutage]` from the MTA (5 minute TTL). `is_upcoming` marks a scheduled future outage that is not out yet. `lat`/`lon` are present only when the station could be joined to the static stop list.

### `traffic_events_511`

Parameters: `lat`, `lon`, `radius_m` (default 2000), `limit` (default 100). `Envelope[NY511Event]` from 511NY (2 minute TTL). Key-gated on `NY511_API_KEY`, which NYSDOT issues on request; until it is set every call is `status="error"`, `error.kind="not_configured"`. `error` means 511NY is unavailable, not that the roads are clear.

### `rail_trips`

Parameters: `agency` (required: `lirr` or `metro_north`), `limit` (default 50). `Envelope[TransitTrip]` with realtime `stop_times` (arrival, departure, `delay_s`, `track`). `delay_s` is the upstream's published delay; `null` means not published, never "on time". Metro-North vehicle positions are mostly absent upstream.

### `commuter_rail_alerts`

Parameters: `limit` (default 100). `Envelope[TransitAlert]`, LIRR and Metro-North alerts merged. An empty list with `status="fresh"` means no active alert; with `status="error"` absence of alerts cannot be assumed.

### `ferry_trips`

Parameters: `limit` (default 50). `Envelope[TransitTrip]` for NYC Ferry. Ferry publishes no `delay_s`, so it is always `null`.

## Question tools and the `SemanticAnswer`

The question tools (`src/nyc_live/services/semantic/`, versioned as `SEMANTIC_VERSION` 1.0) return a `SemanticAnswer`, not an Envelope:

| Field | Meaning |
|-------|---------|
| `semantic_version`, `tool`, `asked_at` | Shape version, which tool answered, and when. |
| `scope` | Echo of the resolved inputs (place, borough, window). |
| `summary` | Short lines. Every number in them also appears in `sections`. |
| `sections` | Name to either a section (`kind="section"` with `data`, `notes`, `provenance`) or a `Missing` (`kind="missing"` with `feed`, `reason`, `message`). |
| `provenance` | Every feed or warehouse table used: `feed`, `status`, `fetched_at`, `stale_after`, `record_count`. |
| `counts` | Headline record counts. |

`Missing.reason` is a feed error kind (`not_configured`, `upstream_http`, ...) or a semantic one: `no_store`, `insufficient_history`, `no_coverage`, `place_not_resolved`, `out_of_scope`. A Missing section is an answer, never a zero or a guess. Report Missing sections and `stale` provenance to the user.

| Tool | Parameters | Answers |
|------|-----------|---------|
| `city_now` | `borough` (optional) | What is happening now: 13 sections in the 2026-12-17 run in `docs/evidence/stranger-tools-2026-12-17.txt` (weather, subway, rail, ferry, Citi Bike, 311, collisions, events and so on). |
| `near_me` | `lat`, `lon` (required), `radius_m` (default 800) | Live data from every feed with located records near a point, nearest first. |
| `transit_status` | `mode` (`all` default, `subway`, `rail`, `ferry`, `bus`), `line` | Per-line subway status, rail, ferry, and bus availability. Subway delay is a headway proxy, not minutes late; read each section's `notes`. `line` is validated against the 29 NYCT route ids. |
| `is_it_unusual` | `metric`, `borough`, `at` | Current values against the same-slot baseline over 8 weeks (hour-of-week for hourly metrics, day-of-week for daily). Needs at least 6 samples; fewer is `insufficient_history`, not "normal". `at` (ISO-8601, naive is UTC) judges the stored value for that hour or day against the 8 weeks before it. |
| `what_changed` | `minutes` (default 60), `since` (ISO-8601, overrides `minutes`), `borough` | What appeared, started or cleared recently. Needs the collector's event log for full coverage. |
| `crowd_level` | `place` or `lat`+`lon`, `radius_m` (default 400) | Camera detection density near a place against the usual level for this hour of the week, with a low/medium/high confidence from frame and baseline counts. A proxy for crowding, not a headcount. Empty until nyc-vision has written samples. |
| `history_query` | `metric` (required), `scope_type` (default `city`), `scope_id` (default `nyc`), `start`, `end`, `bucket` (`hour`, `day`, `week`), `agg` (`avg`, `sum`, `min`, `max`, `count`, `median`), `limit` (default 500, server max 2000) | A typed time series from the warehouse. Takes no SQL. `scope_type` is `city`, `borough`, `nta`, `route`, `agency`, `borough_category` or `camera`. A span over 400 days is a tool error. |
| `data_catalog` | none | Every feed, metric and table with coverage, cadence and current freshness. Call it before choosing a metric. |
| `feed_health` | `refresh` (default false) | See above. |

Metrics `history_query` and `is_it_unusual` accept (from the tool description; `data_catalog` is the live list): `subway.trains_active`, `subway.alerts_active`, `subway.headway_s_median`, `subway.headway_s_max`, `rail.trips_active`, `rail.delay_s_median`, `rail.alerts_active`, `ferry.trips_active`, `nyc311.requests`, `collisions.crashes`, `collisions.injured`, `citibike.bikes_available`, `citibike.docks_available`, `weather.temperature_c`, `air.us_aqi`, `elevator.outages_active`, `events.permitted_active`, `closures.active`, `density.persons`, `density.vehicles`. Each supports only some scopes; an unsupported metric and scope pair is a tool error. History for most of them comes from `nyc-collect` (`docs/warehouse.md`); `nyc-collect backfill` covers `nyc311.requests`, `collisions.crashes` and `collisions.injured`.

### Place tools

* `locate(lat, lon)` returns `{"status": "ok", "match": {...}, "provenance": [...]}` with the borough and 2020 NTA containing a point. A point outside NYC is a tool error. If the boundaries feed is down the result is `status: "error"`, which is not the same as "outside NYC".
* `resolve_place(query, limit=5)` resolves a name to coordinates, borough and NTA from subway station, neighborhood, borough, DOT camera and Citi Bike names. Status is `resolved`, `not_resolved` or `error`. Street addresses are not geocoded and the tool never guesses a coordinate.

## Prompts and resources

Prompts (`packages/nyc-mcp/src/nyc_mcp/resources_prompts.py`) that drive the tools above and tell the model to report freshness and Missing sections honestly:

* `morning_brief(borough?)`
* `commute_check(origin, destination)`
* `event_scout(borough?, hours?)`
* `whats_happening()`

Resources: `nyc://now` (`city_now()` as JSON), `nyc://catalog` (`data_catalog()` as JSON), and the template `nyc://borough/{name}/brief` (`city_now(borough=name)`; URL-encode the space in `STATEN ISLAND`).

## DuckDB store policy

`query_warehouse`, `density_now`, `density_history` and the question tools that use history (`history_query`, `is_it_unusual`, `crowd_level`, `what_changed`, `data_catalog`) read the DuckDB file at `settings.duckdb_path`: `$NYC_LIVE_DATA_DIR/nyc_live.duckdb` (default `./data/nyc_live.duckdb`) unless `NYC_LIVE_DUCKDB_PATH` is set. The server is a reader; the policy is `open_store_for_reader` in `src/nyc_live/services/registry.py`:

* If the file exists it is opened read-only, so it can coexist with other readers. Feed telemetry (`feed_fetches`, `camera_frame_fetches`) is not recorded by this process.
* If the file does not exist yet (fresh checkout, nyc-vision never ran) it is created writable once so the frozen schema (`contracts.DUCKDB_SCHEMA`) exists and the warehouse has tables to describe. In that case telemetry is recorded.
* If the file cannot be opened at all (another process holds the write lock, such as a running `nyc-collect run` or `nyc-vision run`, or a corrupt file) the server still starts with `store=None`; the store-backed raw tools return `status="error"`, `error.kind="internal"` with the reason, the question tools report `Missing` with reason `no_store`, and `feed_health_v0`'s `store.open` is `false`.

`Services` (`registry.py`) holds one shared `httpx.AsyncClient`, the `FeedRegistry`, the `CameraFrameSource`, and the store. The server's lifespan builds it on the first session and closes it on shutdown.

## Tests

`tests/mcp/` (`test_server.py`, `test_semantic_tools.py` and others) drives `create_server` in-process with `fastmcp.Client` and fake adapters; `tests/services/` covers the pure functions and the density SQL over an in-memory DuckDB. No network is used by either. `tests/integration/test_phase2_mcp_stdio.py` drives the server over stdio, and `tests/coverage/` asks 36 questions of the live server (`just test-live`).
