# nyc-live upgrade plan

Status: **Phase 0 (audit and plan). No feature code has been written against this plan yet.**
Author: lead/orchestrator. Audited 2026-12-17 at commit `b413072`, on a clean worktree and
not the shared tree, so in-flight agent edits could not contaminate the numbers.

Goal: nyc-live becomes the MCP server an agent connects to so it can answer what is
happening in New York City, now or at a past time, with sourced, freshness-labelled data
that is never fabricated.

---

## 1. Audit: what was re-verified

### Gates (2026-12-17 ~18:40 UTC)

| Gate | Result | Notes |
|---|---|---|
| `just check` | **green**: 725 passed, 25 skipped | ruff format, ruff check, pyright 0 errors. Includes the first-paint browser tests, now runnable here (`b413072`). |
| `just smoke` | **red**: 12 OK, 2 SKIP (key-gated), 1 FAIL | The FAIL is `ny511_events`. |
| `just test-live` | **red**: 16 passed, 5 failed, 1 skipped | 3 of the 5 failures are the same `ny511_events` fault. |

Smoke counts: dot_cameras 979, mta_subway 728, alerts 202, stops 1488, shapes 261,
citibike 2519, nyc_311 20000, dohmh_inspections 6141, weather 3, air_quality 5,
elevator outages 144. SKIP: mta_bus, ny511_cameras (no key).

### Root causes of the 5 live failures (diagnosed, not yet fixed)

| Test | Cause |
|---|---|
| `test_live_ny511_events` | **The upstream moved.** `https://511ny.org/api/getevents?format=json` now returns the new 511NY single-page app (`text/html`, S3 object last-modified 2026-12-09, `x-cache: Error from cloudfront`). The keyless JSON API this adapter was built on is gone. `/api/v2/get/event` also returns HTML. The replacement developer API has to be found, and **is probably key-gated**. |
| `test_all_adapters_fresh_or_not_configured_live` | Same fault as above. |
| `test_smoke_cli_live` | Same fault as above. Smoke exit semantics are already right: skips are not failures, and it exits 1 only because of a real FAIL. |
| `test_live_elevator_outages` | **The test assumption drifted.** It asserts every outage has a non-empty `routes`, but live data now includes at least one outage whose `trainno` is empty. Decide between adapter and test: an empty `trainno` is real data, so `routes=[]` is honest and the assertion should change. |
| `test_nyc_311_endpoint_survives_socrata_publish_lag_live` | **A test-harness bug, not a 311 bug.** `RuntimeError: Event loop is closed` while httpx closes a pooled connection: an `AsyncClient` outlives the event loop that created it under Starlette's `TestClient`. |

### Brief claims that did not hold up on re-verification

* **Weather, Central Park "empty features": not reproduced today.** The adapter returned
  KNYC, KLGA and KJFK with observations and 14 forecast periods each. For the record,
  `/points` for Central Park lists **KEWR (Newark, outside NYC) first**, then KNYC. The
  adapter handles this today, but it's the likely source of the earlier empty result.
  Phase 1 adds a fixture-backed regression test for it.
* **"311 is capped at 20000 rows" is a design choice, not a defect.** `Nyc311Adapter`
  deliberately takes the newest single page (`max_pages = 1`) because erm2-nwe9
  publishes in daily batches. Observed lag reached 37.6 h, so a 24 h `$where` window
  sometimes returned zero rows while the feed was healthy. The real problems are
  narrower: (a) the log line `increase SODA_MAX_PAGES if this is real` is misleading on
  every fetch, and (b) there is no windowed, paginated 311 path for history, spikes or
  backfill. That belongs in Phase 4 collectors, not in the live feed.
* **"311 spikes in the next 2 hours" cannot be answered in real time from public data.**
  The newest erm2-nwe9 row is often more than a day old. Tools must say so, and label
  311 with its publish lag, not just `fetched_at`.

### Inventory: MCP tools today (15)

`list_cameras`, `nearby_cameras`, `get_camera_frame`, `subway_arrivals`, `subway_alerts`,
`subway_route_shapes`, `bus_positions` (key-gated), `citibike_status`, `nearby_311`,
`weather_now`, `query_warehouse` (**raw SQL from the agent**), `feed_health`, `density_now`,
`density_history`, `camera_density_history`. No MCP resources, no MCP prompts.

**Feeds with an adapter but no MCP tool** (dashboard only): `dohmh_inspections`,
`ny511_events`, `mta_elevator_outages`, `air_quality`.

### Inventory: the warehouse

Declared in frozen DDL: `cameras`, `camera_frame_fetches`, `density_samples`,
`feed_fetches`, `bike_station_status`, `weather_observations`, `service_requests_311`,
`subway_positions`. **Only `feed_fetches`, `camera_frame_fetches`, `cameras` and
`density_samples` have writers** (grep of every `INSERT INTO`). The other four tables are
declared and never written. Density history is near-empty because the 24 h vision gate has
never run.

### Inventory: distribution

None yet. No Dockerfile, no CI config (`.github/` absent), no auth on `--http`, no rate
limiting, no registry metadata, no changelog, all packages at `0.1.0`.
`README.md` is **stale and partly false**: it says live verification never happened and
that the torch and playwright deps are still to be added. All three are done.

### Candidate new sources, probed live 2026-12-17

| Source | Endpoint | Probe | Notes |
|---|---|---|---|
| NYPD collisions | Socrata `h9gi-nx95` | 200 | Newest `crash_date` 2026-12-14: **~3-day lag**. Historical, not live. |
| NYC permitted events | Socrata `tvpp-9vvx` | 200 | Future-dated rows; 5,412 starting after today. Strong for "next 2 hours". |
| Film permits | Socrata `tg4x-b46p` | 200 | Has parking-hold areas. |
| Street closures (construction) | Socrata `i6b5-j7bu` | 200 | MultiLineString geometry. |
| DOT real-time traffic speeds | Socrata `i4gi-tjb9` | 200 | **Newest `data_as_of` looked like 2026-12-11 (6 days old).** Verify before building; if it's stale, it can't answer "is traffic moving". |
| LIRR / Metro-North GTFS-rt | `api-endpoint.mta.info/.../lirr%2Fgtfs-lirr`, `mnr%2Fgtfs-mnr`, `camsys%2Flirr-alerts` | 200, keyless | Same pattern as subway. MNR carries "On-Time" status text. |
| PATH | `panynj.gov/bin/portauthority/ridepath.json` | 200 | Undocumented site endpoint. **Terms must be checked before use;** skip if unclear. |
| NYC Ferry | `nycferry.connexionz.net` GTFS zip + GTFS-rt tripupdate | 200 | Keyless. |
| NWS hourly forecast | `/gridpoints/OKX/34,45/forecast/hourly` (from `/points`) | 200 | Needed for "is it about to rain". The current adapter keeps only 12 h periods. |
| NYC GeoSearch (geocoder) | `geosearch.planninglabs.nyc/v2/search` | 200 | Keyless; resolves "Penn Station" or an address to lat/lon plus borough. |
| Borough and NTA boundaries | Socrata `gthc-hcne`, `9nt8-h7nd` | 200 | Polygons for borough and neighborhood rollups. Today `geo.py` has only a bbox. |
| Con Edison outage map | `outagemap.coned.com/resources/...` | 200 | Undocumented internal map feed. **Excluded unless the terms permit it.** |

---

## 2. Gap analysis against the target questions

| Question | Answerable today? | Missing |
|---|---|---|
| L train running normally? Next at Bedford Ave? | Partly: `subway_alerts`, `subway_arrivals` by `stop_id` or lat/lon | **Station-name resolution** ("Bedford Ave" to `L08`). **No delay metric:** NYCT GTFS-rt has predictions, not delays, so "normal" needs a defined proxy (headway gaps vs scheduled headway from static `stop_times`, plus active alerts). |
| Times Square crowd vs a normal Thursday | No | Place resolution, cameras mapped to place, **weeks** of density history, an hour-of-week baseline with sample counts. |
| Near me in the next 2 h | Partly (raw feeds, lat/lon only) | Geocoding (address or neighborhood), permitted events and street closures feeds, 511NY events (broken), ranking by recency and severity, a single-call tool. |
| Unusual in Brooklyn last night? | No | Borough polygons, persisted history (311 backfill, collisions, alerts), baselines, `is_it_unusual`. |
| Citi Bike near Penn + about to rain? | Partly | Place resolution; hourly forecast and precipitation probability. |
| Most-delayed lines today vs yesterday | No | The delay proxy above, a collector persisting it, day-over-day query. |
| Live camera near the FDR; is traffic moving? | Partly: camera and frame yes | "Moving" needs traffic speeds (freshness unverified) or vehicle-count change over time from density. |
| What changed in the last hour? | No | Snapshot diffing over persisted alerts, disruptions, density and 311 volume. |

---

## 3. Architecture decisions (lead, made once before any fan-out)

1. **Contracts v0.2.0, additive only.** New `FeedName`s, new record types, new DuckDB
   tables. Existing models and table columns are untouched (`extra="forbid"` still holds).
   `CONTRACTS_VERSION` becomes `0.2.0` and `SCHEMA_VERSION` becomes `2` with a migration
   that only adds tables. This is single-threaded lead work done **before** any feed or
   tool agent starts (ledger constraint 6).
2. **A generic metrics table for time travel**, so not every metric needs its own DDL:
   `metric_samples(ts, metric, scope_type, scope_id, borough, nta, value, n, source_feed, collector)`
   with the PK `(metric, scope_type, scope_id, ts)`. Hour-of-week baselines are computed
   from it (`baseline(metric, scope, how, weeks)` returns median, p10, p90 and `n_samples`).
   An event table, `city_events_log`, holds alert and disruption appearance and clearance,
   which is what `what_changed` diffs. The four declared-but-unwritten tables keep their
   frozen DDL and get writers.
3. **The semantic layer lives in `src/nyc_live/services/semantic/`** as pure functions over
   envelopes and the store, so MCP and the dashboard call the same code (the existing
   principle). Every semantic answer is a `SemanticAnswer` with a `sections` map. Each
   section is an `Envelope` or an explicit `Missing(reason, feed, kind)`, so missing data
   is a first-class answer.
4. **Delay proxy, honestly named.** MTA doesn't publish NYCT delays. We publish
   `headway_gap_ratio` (observed gap between consecutive predicted arrivals divided by the
   scheduled headway for that route, direction and time band, from static GTFS) and
   `delay_alerts_active`. Tool descriptions say that this is a proxy and what it measures.
   We never call it "minutes late".
5. **`query_warehouse` (raw SQL) is deprecated, not removed.** It's replaced by typed
   `history_query(metric, scope, start, end, bucket, agg, limit)`, which is injection-proof
   by construction (enumerated identifiers, bound parameters, hard row and time limits).
   `query_warehouse` keeps working, gets a deprecation notice in its description and
   output, and is removed no earlier than v0.4.
6. **Reference data** (borough and NTA polygons, station-name index) is fetched from the
   live upstream with a 24 h+ cache. A trimmed real copy lives only under
   `tests/fixtures/` for offline tests. The repo never bundles invented geometry.
7. **Place resolution in one module** (`services/places.py`): station names from static
   GTFS, cameras by name, NTA neighborhoods, then GeoSearch for addresses. Each result
   records how it was resolved, so an agent can see that "Times Square" matched an NTA
   centroid and not a camera.

---

## 4. Lanes and ownership

`CLAUDE.md`'s ownership map stays the source of truth (feed agents own their own tests and
fixtures). This plan's agents map onto it and do **not** follow the brief's literal
"Agent E owns `tests/**`", which would put two agents on every feed's tests.

| Brief agent | Lane in this repo | Owns |
|---|---|---|
| A, Feeds | `feed-transit`, `feed-civic`, `feed-cameras` (separate agents, separate files) | `src/nyc_live/feeds/<area>.py` + their `tests/feeds/` + `tests/fixtures/<area>/` |
| B, MCP surface | `mcp-architect` | `packages/nyc-mcp/**`, `src/nyc_live/services/**` (incl. `semantic/`, `places.py`), `tests/services/**`, `tests/mcp/**` |
| C, Vision + warehouse | `cv-engineer` + a new **`collector`** lane | `packages/nyc-vision/**`; new `packages/nyc-collect/**` (schedulers writing `metric_samples` and the frozen tables) |
| D, Dashboard | `dash-engineer` | `packages/nyc-dash/**`, `tests/dash/**` |
| E, Quality | `integration-tester` + lead | `tests/integration/**`, new `tests/coverage/**` (question-coverage suite), `.github/workflows/**` (lead adds that path to the map) |
| F, Docs + distribution | `docs-writer` + lead | `README.md`, `docs/**`; `Dockerfile`, packaging metadata, `server.json` (lead-owned, because they sit next to `pyproject.toml`) |

Lead-only: `contracts.py`, `pyproject.toml`s, `justfile`, `CLAUDE.md`, `smoke.py`, `store.py`,
`geo.py`, `http.py`, `cache.py`, the registry.

**Concurrency: at most 4 write agents at a time, staggered** (ledger constraint 5: 6 at once
killed six agents mid-edit). Read-only agents up to 6–8. Subagents never spawn subagents.
Every brief carries the ledger's forbidden verbs (`just fmt`, `just check`, `git stash`,
`git restore`, `git clean`, `git add -A`, commits) and invites the agent to disagree with
the brief.

---

## 5. Phases, work items and gates

Each phase ends with the lead running `just check`, `just smoke` and the phase's live tests,
then committing per lane with a message that names the phase.

### Phase 0: audit and plan (this document)
Gate: plan committed. **Done when this file is committed.**

### Phase 1: make what exists reliable (2 write agents + lead)
* **feed-cameras:** find the new 511NY developer API. If it's key-gated, turn
  `ny511_events` into a clean `FeedNotConfigured` feed (as `ny511_cameras` already is),
  record a real fixture, and fix the live test. If no public API exists, the adapter
  reports `not_configured` with a reason and the source is documented as lost.
* **feed-transit:** decide the elevator `routes=[]` question (expected: the test changes,
  `routes=[]` is honest), add a fixture with an empty-`trainno` row.
* **feed-civic:** fix the misleading 311 paging warning (it's a recency page by design),
  expose the observed publish lag in the snapshot's provenance, add a regression test for
  the KEWR-first `/points` ordering, and add the hourly forecast (needs contract v0.2,
  which moves it to Phase 2 if the contract isn't frozen yet).
* **integration-tester:** fix the `Event loop is closed` harness bug in the 311 publish-lag
  dash test.
* **lead:** smoke already treats skips as non-failures; add a test pinning that.
  **Gate:** smoke all OK except key-gated SKIPs; live tests pass or skip with a stated reason.

### Phase 2: contracts v0.2 (lead, single-threaded), then new feeds (≤4 agents)
1. Lead freezes contracts v0.2: new FeedNames and records for LIRR/MNR status, NYC Ferry,
   collisions, permitted events, film permits, street closures, traffic speeds (if the
   data is fresh), hourly forecast, places; `metric_samples`; `city_events_log`. Commit
   it alone.
2. Fan out, in priority order:
   * `feed-transit`: LIRR + MNR (GTFS-rt + alerts), NYC Ferry, MTA bus arrivals (key-gated),
     PATH only if the terms allow.
   * `feed-civic`: permitted events, street closures, film permits, collisions, hourly
     forecast plus NWS zone alerts, NTA and borough boundaries.
   * `feed-cameras`: 511NY events and cameras on the new API, DOT traffic speeds (after
     the freshness check).
   * `feed-micromobility`: nothing new in-feed (trend history comes from collectors).
3. `docs/data-sources.md`: every source with endpoint, auth, rate limit, license or terms,
   and observed publish lag.
   **Gate:** each new feed has an adapter, offline test with a trimmed real fixture, live
   test, and a smoke line.

### Phase 3: the agent question layer (mcp-architect, with collectors in parallel)
* Raw tools for the four unexposed feeds plus every Phase 2 feed.
* Semantic tools: `city_now`, `what_changed`, `near_me`, `transit_status`, `crowd_level`,
  `is_it_unusual`, `history_query`, `feed_health` (extended), `data_catalog`.
* MCP resources: `nyc://now`, `nyc://borough/{name}/brief`, `nyc://catalog`. MCP prompts:
  `morning_brief`, `commute_check`, `event_scout`.
* Every description covers what it answers, inputs, freshness, failure modes and one example.
* `tests/coverage/`: the 8 brief questions plus 25 more, each mapped to tool calls.
  Offline it replays fixtures; `-m live` runs it against real data.
  **Gate:** coverage suite passes live, or each failing question shows the exact missing
  feed or key.

### Phase 4: memory (collector lane)
* `packages/nyc-collect`: one scheduler, one collector per metric. Covers transit
  headway-gap and delay alerts, 311 volume by category × borough × NTA (windowed,
  paginated Socrata query, separate from the live recency page), Citi Bike availability,
  weather, alerts appear/clear into `city_events_log`, and writers for the four orphan
  tables.
* Retention: raw `subway_positions` 7 days hot, then Parquet daily. Hourly rollups kept
  365 days. Daily compaction job.
* Backfill: 311 and collisions from Socrata history (≥8 weeks, so baselines have n ≥ 8 per
  hour-of-week).
  **Gate:** after a collector run, three historical questions are answered from the
  warehouse alone with sample counts shown. Realistic set: "311 noise complaints in
  Brooklyn last night vs the 8-week same-hour median" (backfilled), "collisions in
  Queens last week vs prior week" (backfilled), and "Citi Bike availability near Penn
  Station over the last N hours" (collected live).

### Phase 5: vision at scale
* Run the 24 h, 50+ camera gate (see blocker B2), publish the frame-failure rate and the
  rush-hour chart (`docs/vision-rush.png`).
* Per-NTA density rollups into `metric_samples`, and confidence from sample counts in
  `density_now` / `density_history` / `crowd_level`. The privacy rules are unchanged:
  frames in memory only, counts only, no faces, plates or tracking.

### Phase 6: distribution
* `uvx nyc-mcp`: publish-ready package metadata, tested from a clean `HOME` and a clean uv
  cache.
* `--http`: bearer-token auth, a per-token rate limit, per-tool timeouts, `/healthz`.
* Dockerfile and compose; deploy notes for a small VPS.
* Config snippets for Claude Code, Claude Desktop, Cursor and generic MCP clients, each
  tested (Claude Code via `claude mcp add`; the others to the extent this environment
  allows, with anything untested labelled as such).
* `server.json` registry metadata, semver, `CHANGELOG.md`.
* Security pass: secret scan, input validation on every tool, `pip-audit` / `uv` audit,
  and a test showing `history_query` takes no SQL.

### Phase 7: dashboard as proof
* The dashboard calls the semantic services (the same functions MCP calls) and drops its
  private handlers where an equivalent exists.
* Keep the < 2 s warm first-paint gate in `just check` (measured: 128 ms on 2026-12-17).
* Demo mode: replay of a recorded real warehouse snapshot, with a visible "DEMO: recorded
  data from <date>" banner. It never claims to be live.

### Phase 8: truth pass
Rewrite README and docs from measured reality; every claim gets a runnable command. Final
run of all gates, with the evidence pasted into `docs/verification.md` with dates.
`docs/upgrade-log.md` is kept throughout.

---

## 6. Blockers and decisions needed from the owner

* **B1, keys.** `MTA_BUS_TIME_API_KEY` and `NY511_API_KEY` aren't set, and 511NY events
  probably now need a key too. Without them those feeds ship and are tested only on the
  `not_configured` path. Keys can be added through the environment's secret form, never in
  chat or in the repo.
* **B2, long-running gates.** The 24 h vision gate and any multi-day collection can't run
  reliably in this cloud session: the container is reclaimed after inactivity and
  background jobs are capped at 2 h. They need a persistent host (your Mac or a small
  VPS). The backfillable history (311, collisions) can be done here.
* **B3, Docker.** The `docker` CLI exists here but no daemon is running, so the image can
  be written but not built or run in this session.
* **B4, terms-unclear sources.** PATH (`ridepath.json`) and the Con Edison outage map are
  undocumented site endpoints. They're excluded until their terms are confirmed.
* **B5, data honesty limits.** 311 lags ~1–1.5 days and collisions ~3 days. DOT traffic
  speeds may be stale. Tools will label these and won't present them as "right now".
