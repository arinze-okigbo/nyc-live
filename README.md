# nyc-live

Live NYC civic data for AI agents and for people. An MCP server answers "what is happening in NYC right now, and is any of it unusual?" from public feeds, with a source and a freshness time on every number and an honest `Missing` where a feed is down. A dashboard draws the same data on a map. Nothing is invented: a feed that is down is reported as down.

* **nyc-mcp**: the MCP server (36 tools, 4 prompts, 3 resources). Subway, LIRR, Metro-North, NYC Ferry, Citi Bike, 311, collisions, permitted events, street closures, restaurant inspections, weather, air quality, DOT cameras, plus questions it answers itself (`city_now`, `is_it_unusual`, `what_changed`, `crowd_level`).
* **nyc-dash**: a single-page live map over the same service layer.
* **nyc-collect**: collects history into a local DuckDB file and backfills 311 and collisions, so "is it unusual?" has a baseline.
* **nyc-vision**: YOLO people and vehicle counts over DOT camera frames. Counts only; frames are never written to disk (`docs/privacy.md`).

License: MIT (`LICENSE`).

## Quick start (no clone)

Measured from a clean `HOME` and uv cache: about 3 minutes in total. Needs [uv](https://docs.astral.sh/uv/). Behind a TLS-intercepting proxy, `uvx` needs `--system-certs`; a normal machine does not.

1. Optional, for "is it unusual?". Without history the server says honestly that it cannot tell yet, because there is no baseline. The backfill took 160 s and gave 8-week baselines for 311 and collisions:

   ```bash
   NYC_LIVE_DATA_DIR=~/.nyc-live uvx --from 'git+https://github.com/arinze-okigbo/nyc-live@claude/confident-tesla-krwwhc#subdirectory=packages/nyc-collect' nyc-collect backfill
   ```

2. Register the server with Claude Code:

   ```bash
   claude mcp add nyc-live -e NYC_LIVE_DATA_DIR=$HOME/.nyc-live -- uvx --from 'git+https://github.com/arinze-okigbo/nyc-live@claude/confident-tesla-krwwhc#subdirectory=packages/nyc-mcp' nyc-mcp
   ```

3. Ask: "What is happening in NYC right now, and is any of it unusual?"

A Claude Code agent given only this server answered that question correctly, with sources and freshness, in 50 s. The transcript is `docs/evidence/stranger-answer-2026-12-17.md`. The `@claude/confident-tesla-krwwhc` part is the branch these commands were tested on; swap in the branch or tag you want.

The DuckDB file defaults to `$NYC_LIVE_DATA_DIR/nyc_live.duckdb`. Set `NYC_LIVE_DUCKDB_PATH` only to put it somewhere else.

## What works and what is blocked

State on 2026-12-17. `just smoke` printed 19 feeds OK and 3 skipped.

| Area | State | Why |
|---|---|---|
| Subway trips, alerts, stops, route shapes, elevator outages | Works | MTA, keyless |
| LIRR, Metro-North, commuter-rail alerts, NYC Ferry | Works | Keyless. Metro-North vehicle positions are mostly missing upstream; see `docs/data-sources.md` |
| Citi Bike, 311, collisions, permitted events, street closures, inspections, weather, air quality, DOT cameras, boundaries | Works | Keyless |
| `is_it_unusual` baselines | Works after a backfill or collection | Needs at least 6 same-slot samples; below that it answers "insufficient history". The backfill covers 311 and collisions only |
| `crowd_level`, `density_now`, `density_history` | Empty until nyc-vision has run | A 1.8 h live run over 60 cameras (2026-12-17) had a 0.045 % fetch failure rate and filled 45 neighborhood rollups (`docs/vision.md`). The 24 h, 50-camera gate is a runbook in `docs/vision.md` and has not been run, because there is no persistent machine |
| `bus_positions` (`mta_bus`) | Blocked | Needs `MTA_BUS_TIME_API_KEY`; reports `not_configured` without it |
| `traffic_events_511`, 511NY cameras | Blocked | Need `NY511_API_KEY`, issued by NYSDOT on request (https://511ny.org/help/24); report `not_configured` without it |
| Street-address lookup | Not built | Places resolve from station, neighborhood, borough, camera and Citi Bike names only |
| Docker image and compose file | Works | Built and run here on 2026-12-18: mcp healthy with token auth, dash live, collect wrote rows; see `docs/deploy.md` |
| Dashboard browser first-paint | Measured in lane runs only | 160 to 276 ms warm, per `docs/upgrade-log.md` (Phase 7) |

Two offline replay tests skip because their fixtures were never recorded: the DOT camera list (`cameras.json`) and a camera frame (`frame.jpg`); see `tests/fixtures/cameras/RECORD.md` and the frame decision in `docs/privacy.md`. Terms for NYC Open Data are not verified; see `docs/data-sources.md`.

## Clients

Claude Code over stdio and over authenticated HTTP was tested and showed `Connected` (a wrong token gave HTTP 401). The Claude Desktop and Cursor config snippets were each tested with a real MCP client (`scripts/test_client_snippets.py`: 4 of 4 connected); the GUI apps themselves were not driven. Every form, including the clone-based one, is in `docs/clients.md`. Tool reference: `docs/mcp.md`.

## Dashboard

Without cloning:

```bash
uvx --from 'git+https://github.com/arinze-okigbo/nyc-live@claude/confident-tesla-krwwhc#subdirectory=packages/nyc-dash' nyc-dash          # live
uvx --from 'git+https://github.com/arinze-okigbo/nyc-live@claude/confident-tesla-krwwhc#subdirectory=packages/nyc-dash' nyc-dash --demo   # replay a bundled recording
```

Then open <http://127.0.0.1:8080>. `--demo` needs no network for data and labels itself "Replay". The page loads MapLibre GL and deck.gl from `unpkg.com` and the basemap from `tiles.openfreemap.org`, so the map needs those hosts. Endpoints, SSE, per-layer degradation and demo mode: `docs/dashboard.md` and `packages/nyc-dash/README.md`.

## Developer setup

Requires Python 3.12, [uv](https://docs.astral.sh/uv/) and [just](https://just.systems/).

```bash
git clone https://github.com/arinze-okigbo/nyc-live && cd nyc-live
uv sync --all-packages --group dev   # or: just sync
cp .env.example .env                 # optional keys; nothing is required
just check                           # ruff format --check, ruff check, pyright, pytest
just smoke                           # one line per feed against the real upstreams
just --list                          # all recipes: mcp, dash, collect, vision, test-live, ...
```

Live tests (`just test-live`) hit the real upstreams. Offline tests are the default. Contract and ownership rules for contributors and agents are in `CLAUDE.md`.

## Docs

* `docs/mcp.md`: install, the Envelope, every tool, HTTP transport.
* `docs/clients.md`: Claude Code, Claude Desktop, Cursor, other clients.
* `docs/architecture.md`: module map and data flow.
* `docs/data-sources.md`: every upstream, its key, terms and measured cadence.
* `docs/warehouse.md`: collection, backfill, retention, locking.
* `docs/dashboard.md`: endpoints, live updates, degradation, demo mode.
* `docs/vision.md`: the detection pipeline and the 24 h gate runbook.
* `docs/privacy.md`: what is stored and what is not.
* `docs/security.md`, `docs/deploy.md`: HTTP auth, audits, container and VPS notes.
* `docs/upgrade-log.md`, `docs/upgrade-plan.md`: decisions and gate results. `CHANGELOG.md`: release notes.
