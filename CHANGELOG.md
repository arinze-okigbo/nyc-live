# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

Every entry below comes from `docs/upgrade-log.md`, except where a commit is named directly. Commit hashes are the ones that log cites or that `git log` shows. The Phase 8 truth pass (2026-12-17) checked the counts and commands in this release against the running code.

## [Unreleased]

### Added

- Camera density without torch: nyc-dash runs YOLO11n on ONNX Runtime in-process and spools
  counts as Parquet that every reader unions with `density_samples`. This works on the 1 GB
  production VM, where the dashboard and MCP hold DuckDB read-only. See `docs/dashboard.md`.

### Fixed

- 511NY: an empty response body is now named, with its status and content type, instead of
  surfacing as a bare JSON decode error. Every non-JSON body error now carries that summary.
- Crowd and city answers find camera locations from the live camera feed, so density works in
  a read-only reader where nyc-vision never filled the `cameras` table.
- The Docker image no longer bakes uv's download cache into a layer (298 MB). It goes from
  700 MB to 755 MB even with ONNX Runtime and the model added.

## [0.1.0] - 2026-12-17 (unreleased)

### Added

- Feed adapters beyond the original set, with a Phase 2 gate of 19 feeds OK and 3 key-gated
  skips in `just smoke`: collisions, permitted events, street closures, neighborhood
  boundaries, LIRR, Metro-North, commuter-rail alerts, NYC Ferry, and hourly weather
  (`8587068`, `8737d5a`, `1efc1b2`). Sources and caveats are in `docs/data-sources.md`.
- Contracts 0.2.0 and schema v2, additive only. `Envelope.upstream_generated_at` carries a
  feed's own as-of time, so 311 lag reaches tools (`b40509a`).
- Agent question layer in `src/nyc_live/services/semantic/`, versioned separately as
  `SEMANTIC_VERSION` 1.0 and `METRICS_VERSION` 1.0: places, now, transit, catalog, compute,
  unusual and history (`9b451a8`, `3f05633`, `ffa215f`, `c498b94`). The MCP surface is
  36 tools, 3 resources (two fixed and one template) and 4 prompts, counted again on
  2026-12-17 with `create_server()`.
- `history_query`, a typed replacement for raw SQL that takes no SQL.
- `is_it_unusual` compares a value with same-slot baselines over 8 weeks and needs at least 6
  samples; below that it answers `insufficient_history`.
- Coverage suite `tests/coverage`: 36 of 36 questions answered live at the Phase 3 gate
  (`c3e9530`, `3be165b`).
- `nyc-collect` with `run`, `once`, `retention` and `status`, the `city_events_log` observer
  and the raw history tables (`1e0e2ac`).
- `nyc-collect backfill`: Socrata backfill of 311 and collisions history in 14-day slices
  (`1f80b4f`). One live run took 125 s and stored 5,208 rows of `nyc311.requests` and 420
  each of `collisions.crashes` and `collisions.injured`, covering 72 days.
- Retention with Parquet archives; rows that arrive late for an archived day are archived as
  `<day>.<n>.parquet` (`a3ea8d1`).
- `nyc-mcp --http` guards: bearer tokens (`NYC_MCP_TOKENS` or `--token-file`), a per-token
  rate limit (`NYC_MCP_RATE_LIMIT`, default 60/min), a 1 MiB body cap, a per-tool timeout
  (`NYC_MCP_TOOL_TIMEOUT_S`, default 30 s), and an open `GET /healthz`. The server refuses to
  start on a non-loopback host with no token.
- Per-NTA density rollups with frame counts (`958306d`), and density confidence
  (low/medium/high) from frame and baseline sample counts in `crowd_level` (`6bb2fd3`).
- Dashboard upgrades:
  - sidebar tabs and a line status board;
  - sparklines and an "Anything unusual?" card from the semantic layer;
  - a legend, and a full-feed 311 grid at city zoom;
  - a bottom sheet on phones;
  - a labelled demo mode (`nyc-dash --demo`) replaying a bundled real snapshot
    (`c18daa4`, `becca77`, `1e87f94`, `4e6eb2c`, `606c283`).
- `LICENSE` (MIT, as already declared in `pyproject.toml`).
- A stranger test (2026-12-17): `nyc-collect backfill` and `nyc-mcp` installed with `uvx` from
  GitHub in a clean `HOME` and uv cache took about 3 minutes in total; the backfill took 160 s;
  a Claude Code agent with only this server answered "what is happening in NYC right now, and
  is any of it unusual?" correctly, with sources and freshness, in 50 s
  (`docs/evidence/stranger-answer-2026-12-17.md`, `f380047`). The dashboard also starts with
  `uvx ... nyc-dash` and `--demo`.
- Packaging and distribution files for this release: `deploy/Dockerfile`,
  `deploy/compose.yaml`, `.dockerignore`, `server.json`, `docs/deploy.md`, `docs/clients.md`,
  `docs/security.md`. `server.json` validates against the registry schema 2025-09-29.
  The Docker image and compose stack were built and run on 2026-12-18.

### Changed

- Dependencies upgraded in the lock to clear every `pip-audit` advisory, including fastmcp
  4.2, pyjwt 2.15, urllib3 2.8 and pillow 13. A re-run on 2026-12-17 reported no known
  vulnerabilities; torch and torchvision cannot be audited from the PyTorch CPU index.
- The DuckDB path follows `NYC_LIVE_DATA_DIR` unless `NYC_LIVE_DUCKDB_PATH` is set, so one
  variable is enough (`012c784`). Before this, setting only the data dir left the warehouse at
  `./data`.
- `nyc-vision` now declares `ultralytics`, `torch` and `torchvision` with the PyTorch CPU index
  on Linux; the docs no longer ask for manual `pyproject.toml` edits.

- 511NY feeds are key-gated. 511NY replatformed on 2026-12-09 and its keyless JSON events
  API is gone; access is now an approved NYSDOT Data Feed Request (`44575a7`).
- `feed_health` is additive over its legacy keys (`25d68a4`).
- `query_warehouse` is deprecated in favour of `history_query` and carries a top-level
  `deprecation` key; its Envelope keys are unchanged.
- Weather picks the nearest in-bbox station and retries a transient empty station list.
  The 311 cap is by design, and its lag is measured on `upstream_generated_at` (`3b62695`).
- `Store.upsert_metric_samples` uses multi-row INSERTs of 500 rows instead of per-row
  `executemany`, which cost about 6 ms a row (`87fc2e0`).

### Fixed

- Smoke run: an unexpected adapter exception is now one FAIL line instead of a crashed run
  (`efe2f00`).
- Dashboard: SSE per-feed params, reconnect and truncation-aware counts (`21c188f`); honest
  detail-panel missing states, disarmed search, clearable bus highlight, refreshing subway
  trip cache (`d869e13`); server-side trip refresh pinned (`7ecfb44`).
- Elevator outages with empty `trainno` are kept; they are real (New Dorp, SIR) (`b6a0925`).
- Integration harness runs the app, requests and `aclose` on one event loop (`34518e0`).
- `transit_status` rejected valid lines that had no live trains; it now validates against
  all 29 NYCT route_ids.
- `is_it_unusual` judged values in today's slot, dropped the oldest same-slot sample, said
  "nothing unusual" when zero comparisons were possible, and ignored `at` for the stored
  samples (`c4600df`).
- The collector wrote `subway_positions` rows stamped in the future (MTA stamps scheduled,
  not-yet-started trips ahead of time); it now skips any vehicle stamped more than 1 minute
  after `fetched_at` (`d157769`).
- A flaky dashboard SSE outage browser test that sampled mid-reconnect (`76fd764`).

### Removed

- DOT traffic speeds (`i4gi-tjb9`) and film permits (`tg4x-b46p`) were dropped as stale
  upstreams that cannot answer a "right now" question. Re-probed 2026-12-17: both are still
  stale (newest rows 2026-12-11 and 2026-09-17), so they stay dropped.

### Not done

- The Phase 5 vision gate (24 h over 50 or more cameras) was not run. A 1.82 h run over
  60 cameras measured a 0.045 % fetch failure rate (`docs/vision.md`). The owner has no
  persistent machine, so it is documented with a runbook and never reported as passed. A
  60-camera run of under 2 h is in progress; its results go in `docs/upgrade-log.md`.
- No street-address geocoding. Places resolve from station, NTA, borough, camera and Citi
  Bike names.
- MTA extension 1005 (track and status text) is not decoded.
- With `MTA_BUS_TIME_API_KEY` and `NY511_API_KEY` unset, `mta_bus`, `ny511_cameras` and
  `ny511_events` report `not_configured` and are skipped by `just smoke`.
