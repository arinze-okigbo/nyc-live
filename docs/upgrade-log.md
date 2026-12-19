# Upgrade log

Running record of decisions, dead ends and upstream quirks for the upgrade in
`docs/upgrade-plan.md`. Newest last. Kept by the lead.

## 2026-12-17

- **Phase 0 audit committed** (`4a2b27b`). See the plan, section 1, for gate output and root causes.
- **511NY replatformed on 2026-12-09.** `/api/getevents?format=json` and `/api/v2/get/event`
  both return the new single-page app as `text/html`. The keyless JSON events API the
  adapter used is gone. The feed-cameras lane is investigating the replacement developer
  API and its terms.
- **Owner decision: no persistent machine.** Consequences:
  - The 24 h / 50-camera vision gate (Phase 5) **will not be run** in this upgrade. It stays
    documented as not run, with a runbook, and is never reported as passed.
  - Warehouse history comes from Socrata backfill (311, collisions, permitted events),
    plus in-session collection windows of at most 2 h (the background-job cap). Every
    baseline answer carries `n_samples` and says "insufficient history" when n is too
    small.
  - Option to revisit at Phase 4: a scheduled GitHub Actions collector writing Parquet.
- **Owner decision: keys will be added** as environment variables `MTA_BUS_TIME_API_KEY`
  and `NY511_API_KEY`. Both upstreams take the key as a `?key=` query parameter, so
  header-injected network secrets can't carry them. They take effect in a new session.
  Until then both feeds are tested only on the `not_configured` path.
- **Smoke hardening** (`efe2f00`): an unexpected adapter exception is now one FAIL line,
  not a crashed run. Skip and fail semantics are pinned offline in `tests/test_smoke.py`.
- **Bug-fix lanes landed** (ledger "Open bugs"): `21c188f` (SSE per-feed params, reconnect,
  truncation-aware counts), `d869e13` (honest detail-panel missing states, disarmed search,
  clearable bus highlight, refreshing subway trip cache), `7ecfb44` (server-side trip refresh
  pinned). The "trip cache" bug turned out to be in browser JS, not the server.
- **Phase 1 lanes landed:** `44575a7` (511NY key-gated: access is now an approved NYSDOT Data
  Feed Request, https://511ny.org/help/24), `b6a0925` (elevator outages with empty `trainno`
  are real: New Dorp, SIR), `3b62695` (311 cap is by design and lag is now on
  `upstream_generated_at`; weather picks the nearest in-bbox station and retries a transient
  empty station list), `34518e0` (integration harness: one event loop for app, requests and
  `aclose`).
- **Corrections to the plan's audit:** KEWR is *inside* `NYC_BBOX`, so a KEWR-first list
  would have silently reported Newark rather than nothing. The likelier cause of the earlier
  empty Central Park result is weather.gov's occasional `200` with `features: []`. The
  event-loop bug is not proxy-specific.
- **Open, carried to Phase 2/3:** 311 `upstream_generated_at` doesn't reach tools yet
  (`Envelope` has no such field), which is a contracts v0.2 candidate. The hourly forecast
  field list is in the feed-civic report (`WeatherHourlyPeriod`).
- **MTA_BUS_TIME_API_KEY saved** on the environment by the owner. It's not visible to this
  running session (env vars load at session start), so the bus live test is still a skip
  here.

### Phase 1 gate: GREEN (2026-12-17 ~19:00 UTC, clean worktree at `34518e0`)

- `just check`: 769 passed, 27 skipped, exit 0.
- `just smoke`: exit 0. 12 OK; SKIP `ny511_cameras`, `mta_bus`, `ny511_events` (key-gated).
- `just test-live -p no:randomly`: 22 passed, 2 skipped (bus key not visible to this session;
  511NY access is granted on request), exit 0.

## 2026-12-17 (Phase 2)

- **Contracts 0.2.0 / schema v2 frozen** (`b40509a`), lead-only, before any fan-out. Additive
  only. Records were shaped from live probes:
  - LIRR publishes per-stop `delay` on 1586/1648 StopTimeUpdates, Metro-North on 208/3592,
    NYC Ferry on none. `delay_s=None` means "not published", never "on time".
  - Metro-North vehicle positions carry no coordinates, so lat/lon stay None.
  - Permitted events have no coordinates; they're never placed at a centroid.
  - `Envelope.upstream_generated_at` now carries the data's own as-of time, so 311's lag
    reaches tools.
  - Two dashboard tests pin the exact Envelope key set; they were updated for the one new
    key.
- **Dropped as stale upstreams:** DOT traffic speeds `i4gi-tjb9` (Socrata `rowsUpdatedAt`
  2026-12-11; 0 rows with `data_as_of` after 2026-12-16) and film permits `tg4x-b46p` (newest
  `enteredon` 2026-09-14). Neither can answer a "right now" question. Re-probe before
  Phase 8.
- **Commuter-rail bbox rule:** a LIRR or Metro-North trip is kept if it serves at least one
  stop inside the NYC bbox. An out-of-city vehicle position is kept only inside the metro
  sanity box (lat 40.0–42.5, lon −75.5 to −71.5); otherwise it's set to None and counted.
- **New upstream URLs are Settings fields** (`21a13b3`): LIRR/MNR static GTFS (S3
  `rrgtfsfeeds`), NYC Ferry GTFS-rt and static (HTTPS works). Realtime LIRR/MNR use
  `mta_gtfs_base` slugs.
- **Fan-out (3 write lanes):** feed-transit (rail.py, ferry.py); feed-civic A (collisions.py,
  events.py; sole owner of socrata.py this phase); feed-civic B (weather hourly,
  boundaries.py). Registry entries and docs/data-sources.md are compiled by the lead at the
  join.

### Phase 2 gate: GREEN at `76fd764` (2026-12-17, clean worktree)

- `just check`: 882 passed, 36 skipped.
- `just smoke`: exit 0. 19 OK, 3 SKIP (`ny511_cameras`, `mta_bus`, `ny511_events`, all key-gated).
  New feeds and counts: boundaries 267, collisions 1468, permitted_events 1310,
  street_closures 1404, lirr 146, metro_north 251, commuter_rail_alerts 21, nyc_ferry 30.
- `just test-live`: 31 passed, 2 skipped (bus key not visible to this session; the 511NY key
  is granted on request).
- Lane commits: `8587068` (civic B), `8737d5a` (civic A), `1efc1b2` (transit), `47c05bf`
  (`docs/data-sources.md`).
- Flake fixed (`76fd764`): the SSE outage browser test sampled mid-reconnect under load.
  1 of 4 failed with 4 cores busy before the fix; 8 of 8 passed after. The product code
  was correct.

Phase 2 decisions at the join:

- **Accepted a deviation from the transit agent:** a 404 on either commuter-rail alert feed
  is fatal (`NOT_FOUND`), even when the other agency is fine. Transient failures still serve
  partial results.
- **Corrected the brief:**
  - Metro-North vehicles do carry positions (36 of 304).
  - Metro-North joins its trip updates and vehicles within each entity, not on trip_id.
  - Its headsign comes from matching the train number to static `trip_short_name`.
- **Open, needs the user:** NYC Ferry `/vehicleposition` is served but not listed on the
  developer page. It is in use and flagged in `docs/data-sources.md`.
- **Deferred to a later additive contracts bump (0.3), none blocking:**
  - `partial_errors` on Snapshot and Envelope.
  - `TransitTrip.trip_short_name`.
  - Stop and trip schedule-relationship fields.
  - Fix the `TransitTrip` docstring, which wrongly says Metro-North vehicles have no
    coordinates.
- **Not done:** decoding MTA extension 1005 (track and status text). It needs the MTA proto
  or approval to read an undocumented field.
- **Phase 3 must key permitted events on `(event_id, starts_at)`.**

## Phase 3: agent question layer (started 2026-12-17)

Decisions (made autonomously under the user's /goal; logged here, not asked):

- **NYC Ferry `/vehicleposition` is kept.** It is served on the same documented GTFS-rt
  utility host as `/tripupdate`, under the same Developer Terms, and without it ferry trips
  have no positions. It stays flagged in `docs/data-sources.md` for re-check in Phase 8.
- **Frozen semantic interface, written by the lead before fan-out** (ledger rule 6):
  * `services/semantic/types.py`: `SemanticAnswer`, `Section`, `Missing`, `Provenance`
    (`SEMANTIC_VERSION` 1.0) plus the shared helpers `provenance_from_*`, `missing_from_envelope`
    and `build_answer`.
  * `services/semantic/metrics.py`: the metric catalog (`METRICS_VERSION` 1.0), the
    `MetricSample` row, `Baseline`, `MIN_BASELINE_SAMPLES=6`, `BASELINE_WEEKS=8`. Phase 3 reads
    these names and Phase 4 collectors write them.
  * Signature stubs for `places.py`, `now.py`, `transit.py`, `catalog.py`, `compute.py`,
    `unusual.py` and `history.py`.
- **Semantic types live in services, not contracts.py.** They are the tool-output shape,
  versioned on their own (`semantic_version` is in every answer). contracts.py stays at 0.2.0.
- **No street-address geocoding in v1.** No geocoder is wired up, and adding one needs a terms
  review. Places resolve from station, NTA, borough, camera and Citi Bike names; anything
  else is `place_not_resolved`.
- **Delay proxy:** `subway.headway_s_median` / `_max` (observed gaps between predicted
  arrivals). The scheduled-headway ratio from static stop_times is deferred, since the
  static loader does not parse stop_times today. Rail uses the delays the feed publishes.
- **Baselines** are same-slot (hour-of-week for hourly metrics, day-of-week for daily ones)
  over 8 weeks of `metric_samples`, and need n ≥ 6. Below that the answer is
  `insufficient_history`, never a guess. Phase 4 backfill provides the history.

### Phase 3 gate: GREEN at `25d68a4` (2026-12-17, clean worktree)

- `just check`: 1188 passed, 72 skipped.
- `just smoke`: 19 OK, 3 SKIP (key-gated: `ny511_cameras`, `mta_bus`, `ny511_events`).
- `just test-live`: 67 passed, 2 skipped (bus key not visible to this session; 511NY on
  request). This includes **tests/coverage: 36/36 questions answered live** (9 from the
  brief plus 27 added).
- Lane commits:
  - `9b451a8` (D: transit, catalog, pytz)
  - `3f05633` (E: MCP surface)
  - `ffa215f` (C: compute, unusual, history)
  - `c498b94` (B: places, now)
  - `c3e9530`/`3be165b` (coverage suite and join fixes)
  - `25d68a4` (feed_health compatibility)
- Headline question, live at 20:12 UTC: `city_now` returned 11 of 13 sections, each with
  fresh provenance. Bus and 511 are Missing `not_configured`. `is_it_unusual` answers
  "Cannot tell yet": 19 current values, 0 baselines. Phase 4 backfill is what makes this
  answerable.

Join findings, all fixed:

- `transit_status` rejected valid lines that had no live trains. It now validates
  against all 29 NYCT route_ids, checked against the live `routes.txt`.
- `build_answer` gives a bare Missing synthesized provenance.
- `locate` read an unregistered boundaries feed as "outside NYC".
- `is_it_unusual` said "nothing unusual" when zero comparisons were possible.
- Adding pytz changed `query_warehouse`'s timestamp output. Restored to ISO strings.
- `feed_health` changed shape in place, which broke the seam tests. It is now additive over
  the legacy keys.
- The places↔now import cycle is broken by lazy `semantic` exports.

Decisions:

- `query_warehouse` carries a top-level `deprecation` key; its Envelope keys are unchanged.
- The MCP stdio client passes the server only HOME/LOGNAME/PATH/SHELL/TERM/USER. In this
  sandbox that drops the proxy and CA variables, so live stdio runs here must pass them
  explicitly. Real installs are unaffected.

Carried to later phases:

- README and `docs/mcp.md` still describe the 15-tool surface. They get rewritten in the
  Phase 8 truth pass (36 tools, 3 resources, 4 prompts).
- The camera markers on the dashboard don't redraw after a wheel zoom (Phase 7).

## Phase 4: warehouse collectors and backfill (2026-12-17)

Lanes, run in parallel with disjoint files:

- collect-A (`1e0e2ac`): `nyc-collect` run/once/retention/status, the `city_events_log`
  observer, and the raw tables. 54 offline tests.
- collect-B (`1f80b4f`): Socrata backfill for 311 and collisions. 13 offline tests plus
  1 live test, with real trimmed fixtures (window Mar 3–10 2026, across the DST change).

Decisions:

- Stale envelopes count as no evidence. A stale snapshot never refreshes `last_seen` or
  writes raw rows. Metric samples follow `current_samples` as before.
- Upcoming elevator outages are excluded from the events log until they actually start.
- The backfill queries Socrata in 14-day slices. A single 70-day aggregate timed out:
  16.6 s for the day×borough query and 67.6 s for the top-15 types, against the 15 s
  client timeout. The top 15 is summed exactly on our side across slices.
- The newest published day is never written, since it may be incomplete. Collisions'
  `crash_date` is midnight-only, so its newest day is always held back.
- Retention archives rows that arrive late for an already-archived day as
  `<day>.<n>.parquet` (`a3ea8d1`). Lane A's version skipped them, then deleted them
  unarchived.
- `Store.upsert_metric_samples` now uses multi-row INSERTs of 500 rows, last duplicate
  wins (`87fc2e0`). Per-row `executemany` cost about 6 ms a row.
- `NYC_LIVE_DUCKDB_PATH` doesn't follow `NYC_LIVE_DATA_DIR`. Set both, or neither.
- `nyc-collect run` holds the DuckDB write lock for its whole duration. DuckDB allows no
  reader from another process meanwhile, so query between runs or from the same process.

Join findings in `is_it_unusual`, fixed in `c4600df`:

- Values were judged in today's slot. 311 and collisions lag by days, so a Sunday count
  was compared with a Thursday baseline. Each value is now compared in its own slot.
- The baseline window started at `at - 8 weeks` instead of that bucket's start, so it
  dropped the oldest same-slot sample (7 instead of 8).
- `at` only moved the baseline. Now `at` reads the stored samples for that bucket
  (historical mode), so "was last Sunday unusual?" is answered from the warehouse alone.
  The MCP tool exposes `at`.
- Naming a metric now includes every borough scope, as it already did for routes.

Collection run, 2026-12-17 20:48 to 22:18Z: 19 ticks of about 600 metric rows and about
23.2k table rows each. Two sources failed on every tick, and both failures are expected:
`ny511_events` is not configured, and `metrics:density` has no vision run.

- Final table counts: `bike_station_status` 50,380, `city_events_log` 1,594,
  `metric_samples` 6,847, `service_requests_311` 20,000, `subway_positions` 9,908,
  `weather_observations` 11.
- Finding: 243 `subway_positions` rows had a timestamp in the future. MTA stamps
  scheduled, not-yet-started trips ahead of time. The collector now skips any vehicle
  stamped more than 1 minute after `fetched_at` (`d157769`). I deleted those rows from
  the local warehouse.

Backfill: `nyc-collect backfill` ran live in 125 s with 22 requests and no failures. It
stored 5,208 rows of `nyc311.requests` and 420 each of `collisions.crashes` and
`collisions.injured`, covering 72 days.

Historical questions, answered from the warehouse alone with
`uv run python scripts/history_questions.py --run` (exit 0):

- Q1, 311 requests per borough per day, Dec 10 to 15. Six buckets per borough, each
  with a sample count. Example: BROOKLYN 3496, 3577, 3041, 2842, 3838, 3292.
- Q2, was Sunday 2026-12-13 unusual for collisions? Citywide 211 against a median of
  222 (p10 192.7, p90 237.2, n=8) is usual. Borough results:
  - BRONX 21 and BROOKLYN 63 were below usual.
  - QUEENS 73 was above usual (range 55.2 to 70.6).
  - 3 of 6 comparisons were unusual.
- Q3, hourly Citi Bike availability and subway alerts, last three hours. Bikes:
  32166, 32049, 31806. Alerts: 29, 32, 34.

Phase 4 gate, run on a clean worktree at `9ae1a60`:

- `just check`: 1263 passed, 73 skipped.
- `just smoke`: 19 OK, 3 SKIP (`ny511_cameras`, `mta_bus`, `ny511_events`).
- `just test-live`: 68 passed, 2 skipped.

Phase 4 status: green.

## Phase 7: dashboard upgrades (2026-12-17)

Four lanes (api, map, panels, layout), merged in `c18daa4`, `becca77`, `1e87f94`,
`4e6eb2c` and integrated in `606c283`. Full dash suite 232 passed. Warm first paint
160 to 276 ms across lane runs.

Decisions:

- **Train motion was not built.** A `subway_arrivals` record has only the next stop and
  its ETA. The service drops past stop times, so no previous stop or departure time
  reaches the client. Animating between stops would invent positions. Dots stay at the
  next stop, and the tooltip says so.
- **The line status board doesn't rely on `effect`.** `effect` was null on 200 of 200
  live alerts. Status comes from the MTA id kind (`planned_work` versus `alert`), the
  active period and the header text. Planned work never shows as Suspended, because the
  adapter collapses active periods into one span.
- **The Alerts tab badge counts lines disrupted now** (suspended, delayed or changed),
  the same number as the "Lines disrupted" tile. Planned work is listed on the board
  but not counted in the badge.
- **The alerts page went from 200 to 400.** 202 alerts were active live, so 200 was
  already cutting the list short.
- **311 at city zoom uses a server-side grid** (`/api/nyc_311/grid`). The clusters count
  every located request the adapter holds (19,675 of 20,000), not one 1,000-row page.
- **The selected tab is stored as `?tab=` in the query string, not the hash.** The hash
  must stay `#zoom/lat/lon`, which `app.js` rewrites on every map move.
- **Tabs switch with Shift+1/2/3**, because 1 to 9 already toggle layers.
- **Demo mode:** an amber badge shows the recording time, the status chip reads
  "Replay", and feeds read stale because they keep their original timestamps. Records
  are capped at 600 per feed and flagged as truncated. The snapshot was re-recorded
  with the warehouse unlocked: 16 semantic answers, none Missing.
- **Phones and tablets:** under 900 px the sidebar becomes a bottom sheet with three
  heights, and the legend starts collapsed.

## Phase 5: vision coverage (in progress, 2026-12-17)

- `webcams.nyctmc.org` is reachable from this sandbox now; it was blocked during
  Phase 3. `nyc-vision once --cameras 10`: 10 of 10 cameras OK, 60 samples, 4.2 s, on
  CPU with `yolo11n.pt`.
- Collection run: started 22:36Z with 60 cameras every 60 s and a 110-minute cap,
  writing to `data/runs/vision-2026-12-17.duckdb`. Results will be logged when it ends.
- Per-NTA rollups (958306d): camera density samples now
  carry `nta` and `borough`. NTA samples are the frame-weighted mean over the NTA's
  cameras, with `n` equal to the frames behind it. When boundaries are down, camera
  values remain and the rollup is reported as Missing.
- Confidence: `density_confidence(frames, baseline_n)` grades readings low, medium or
  high:
  - Low below 5 frames, high from 30 frames.
  - A baseline with fewer than 8 samples caps the level at medium; fewer than 6 makes
    it low.
  - `crowd_level` reports the confidence on the detections section, on each camera row
    and on each comparison.
  - `density_now` and `density_history` return the frozen `CameraDensity` records, so
    they carry `sample_count` but no confidence field.

## Phase 5 close (2026-12-18)

The live vision run finished after 110 ticks, 22:36Z to 00:25Z, with 60 cameras on CPU.

- Fetch failure rate: 0.045 %, 3 of 6,600 attempts, all `not_jpeg`. 87 frames could not be
  decoded, 72 of them from one camera.
- Totals: 6,510 frames, 39,060 samples.
- Rollups on this real data cover 45 NTAs. `crowd_level` reports confidence `medium` from
  12 frames.
- The full report and commands are in `docs/vision.md` "Gate status".

Decision: Phase 5 is closed as **done except the 24 h gate**. NTA rollups, confidence and
coverage are built, tested and exercised on real frames. The 24 h, 50-camera gate needs a
persistent machine, as agreed. It is a runbook and is listed as blocked in
`docs/verification.md`, never as passed. The partial chart is
`docs/vision-partial-2026-12-17.png`, labelled 3 of 24 hours.

Phase 8 close: the truth pass is in (`9e904e0`) and the clean-copy gate is green
(`1b724ec`). The done-when stranger test passed; the evidence is in `docs/evidence/` and
`docs/verification.md`.

Two test fixes found by the clean gate:

- The real-YOLO test now also skips when torch is absent.
- The alerts-badge test no longer races the board's first publish.

The sandbox cannot download torch from `download-r2.pytorch.org` (TLS), and Python can't
verify `unpkg.com`. Both workarounds are in `docs/verification.md`.

## Client snippets tested (2026-12-18)

`scripts/test_client_snippets.py` connects a real MCP client to every JSON snippet in
`docs/clients.md`, against a local `nyc-mcp --http` with a token. All 4 printed
`OK, 36 tools`:

- Claude Desktop stdio
- Claude Desktop remote via `mcp-remote`
- Cursor stdio
- Cursor URL with headers

Decision: the GUI apps cannot run in this sandbox, so this tests the config content, and
the docs say so. The 24 h vision gate and the Docker build stay blocked, as already agreed
in the goal (runbook only, and marked unbuilt).

## Docker built and run (2026-12-18)

`dockerd` exists in this sandbox and starts when launched by hand, so the earlier "no Docker
daemon" finding came from not trying to start one. Built `deploy/Dockerfile` with only the
sandbox proxy CA added in a scratch copy, then ran the containers and the compose stack. The
evidence is in `docs/verification.md` Phase 6 and `docs/deploy.md`. Every "unbuilt" label
is removed.

Decision: the committed Dockerfile carries no CA lines. A normal network does not need
them, and baking a proxy CA into a public image would be wrong.

## 2026-12-18 — Production rules recorded

Production is live at https://live.arinzeokigbo.com (GCP e2-micro VM). The VM tracks
`claude/confident-tesla-krwwhc` and redeploys within 10 minutes of a new head, with a
health check and rollback. Checked before this push: `/api/health` answered from `dc0b1af`
with the store open and feeds reporting.

Decision: the prod rules (green gate before every push, keep the `nyc-dash` entrypoint,
`/api/health` and in-place DuckDB migration, lean image without torch, honest degradation for
unset env vars, a live-in-10-minutes note after each push) are now in `CLAUDE.md` so every
later session follows them.

Push: docs only (`CLAUDE.md`, this log). Full gate run first. Live within 10 minutes of the push.

Gate evidence (clean worktree): `just check` exit 0, 1346 passed, 74 skipped; `just smoke`
20 OK, 2 SKIP (ny511_cameras, ny511_events). `mta_bus` now returns real data (n=1625) because
`MTA_BUS_TIME_API_KEY` is visible in this session. The docs still list the bus feed as
key-gated; that wording gets revisited in a later push.

## 2026-12-18 — Crowd density on prod, 511NY diagnostics

Asked: fix the 511NY events feed and crowd density on https://live.arinzeokigbo.com.

Crowd density. Prod answered `not_configured` ("nyc-vision has not produced density samples
yet") because nothing ran a detector there: the dashboard image leaves out torch, the VM has
1 GB, and (verified with two processes) a DuckDB file held read-only by the dashboard refuses
any other writer, so even a separate detector container could never insert a row.
Decisions:
* Detector: YOLO11n exported to ONNX (`models/yolo11n.onnx`, 10.7 MB, AGPL-3.0 weights, same
  license exposure nyc-vision already has) on ONNX Runtime, no torch. On 15 real DOT frames:
  115 boxes vs 113 for the torch path, 90 ms per frame on one thread, 120 MB peak with the
  memory arena off (torch path 418 MB).
* Runs inside nyc-dash (`nyc_dash.density_sampler`), on by default when the model resolves,
  `NYC_DASH_DENSITY=off` to disable. 24 stable cameras every 300 s.
* Storage: a lock-free Parquet spool (`nyc_live.density_spool`) that every reader unions with
  `density_samples`. No schema change, so the in-place DuckDB migration is untouched.
* Semantic density now takes camera locations from the live camera feed, since a read-only
  reader never had nyc-vision filling `cameras`.
* Dockerfile: `COPY models` and `UV_NO_CACHE=1`. uv's cache had been baked into the image
  (298 MB); the image is 755 MB now against 700 MB before, with ONNX Runtime and the model in.
Evidence: dash on live feeds with a read-only store, 24/24 cameras per tick, `/api/density`
fresh; a second read-only process got `crowd_level` with confidence "low, 3 frames" and the
baseline reported as `insufficient_history` (baselines still need `nyc-collect`). Memory flat
over 7 ticks. Container: 111 MiB, model found at `/app/models`, spool at `/data/density_spool`.

511NY events. Not fixable in code yet. The new 511NY platform issues its feed URL and docs only
with NYSDOT approval of the Data Feed Request (https://511ny.org/help/24, checked today; it lists
"Traffic events (JSON)"). The only keyless source is the website's own backend, which the goal
rules out. Prod's error was a bare JSON decode error; the adapter now names an empty body and
reports status, content type and size for any non-JSON body (never the key).
`NYC_LIVE_NY511_EVENTS_URL` takes the approved URL with the key, both on the VM.

Gate (clean worktree at `eed6f45`): `just check` exit 0, 1364 passed, 74 skipped; `just smoke`
20 OK, 2 SKIP (ny511_cameras, ny511_events). Pushed to `claude/confident-tesla-krwwhc`: live
within 10 minutes (VM auto-deploy). After deploy, `/api/health` shows `density_sampler` and the
first density samples arrive about 5 minutes later.

## 2026-12-19 14:50 UTC: density sampler startup delay (`2dec2ce`)

Approved by the user. The sampler now waits `NYC_DASH_DENSITY_STARTUP_DELAY_S` (default 120 s,
0 disables) after process start before loading the model and running the first tick. On the
previous deploy the first tick overlapped feed warm-up and the root page took 25 s and 11 s; the
delay lets the cold start serve pages first. Unset means the 120 s default; no key involved.

Gate (clean worktree at `2dec2ce`): `just check` exit 0, 1366 passed, 74 skipped; `just smoke`
20 OK, 2 SKIP (ny511_cameras, ny511_events). Pushed to `claude/confident-tesla-krwwhc`: live
within 10 minutes (VM auto-deploy). After deploy, `/api/health` shows the sampler message
"waiting 120 s after startup before the first tick" for about two minutes, then ticks resume.

## 2026-12-19 — Six feeds "fresh" while hours old: fixed (`c9f10ee`)

Prod health at 14:50 UTC: LIRR (30 s TTL) last good at 14:10, still "fresh"; subway 12 min old,
"fresh". Root cause: the feed cache is on demand, so a feed nobody requests is never refetched,
and `CachedFeed.health()` called an expired snapshot fresh whenever no refresh error had been
recorded. The Dec 18 01:00 ET "freeze" was just the last time a visitor's page asked for those
feeds. Fix: health is fresh only inside TTL plus a grace of one TTL (clamped 60 s to 5 min), then
"stale" with no invented error. `FeedRegistry.refresh_expired()` plus `nyc_dash.warmer.FeedWarmer`
refresh every configured, expired feed every 30 s (each feed's own TTL governs cadence, so static
GTFS and boundaries stay daily). Rejected: marking unrefreshed feeds "error" (nothing failed;
that would be its own lie). Rejected: warming from the browser (needs a visitor; the bug).
Memory: a local run with all 20 feeds held plus the sampler sat flat at 480 MB RSS for 5 min;
prod already held every feed after page visits, so steady state does not grow. Regression tests:
`tests/test_cache_health.py`, `tests/dash/test_warmer.py`. Gate: 1373 passed, smoke 20 OK. Pushed
15:10 UTC: live within 10 minutes.

## 2026-12-19 — UI upgrade, Phase 0: research and audit

**Audit of prod before the upgrade** (screenshots at 1440x900 and 390 px, FCP 1.1 s desktop and
0.6 s mobile, no overflow, no console errors beyond a basemap sprite warning):
* No city clock and no one-line answer. The header says "20 feeds fresh · 1 down", and the "down"
  feed is 511NY, which is awaiting a key, not down.
* The map opens with half the viewport on New Jersey and the sidebar covering Queens.
* Every Now tile repeats "no history yet": true, but noise. The "unusual" card is honest but
  says nothing about what it needs.
* No feed ledger with history, no pause control (WCAG 2.2.2), no print stylesheet, layers and
  selection not in the URL.
* At 390 px the Now tiles are a sideways scroller cut off mid-word, and the legend button
  overlaps the map attribution.
* Good already: SSE with polling fallback, honest stale/error pills, keyboard layer, tabs with
  URL state, reduced-motion rules, deck.gl aggregation for 311 and Citi Bike.

**Research** (a subagent read primary sources; full memo with URLs kept in the session, key
sources inline): Bloomberg Terminal (fixed-position panels, colour-coded command keys, CVD
palettes); Flightradar24 (filters that fade rather than hide, tap for detail, coverage gaps
explained: support.fr24.com); Windy (layers say what, the timeline says when, a legend per
layer); Transit and Citymapper (live vs scheduled in text and glyph; Citymapper's animated live
glyph is misread as wifi: citymapper.com/i/1151); the MTA live map (detail with zoom,
suspended segments faded, alerts verbatim: work.co/news/mta-new-live-subway-map); USGS
(`generated`, `updated`, reviewed vs automatic on every event, list as the twin of the map:
earthquake.usgs.gov/data/comcat/data-eventterms.php); NYC Open Data (rowsUpdatedAt separate from
metadata, declared update frequency); GOV.UK (focus colour reserved, 19 px body, unavailable
pages say when service returns); USWDS (grade-based contrast tokens, a table twin for every chart,
one site alert, `role=status` unless urgent); Apple MapKit "muted" emphasis; Linear (three-input
themes, Cmd-K); Vercel Geist colour roles; WCAG 2.2 (2.2.2 has no 5-second exemption for content
updating in parallel; 4.1.3 warns against chatty live regions; 2.5.8 24 px targets; 2.4.11
focus not obscured); web.dev Core Web Vitals (LCP 2.5 s, INP 200 ms, CLS 0.1); deck.gl and
MapLibre large-data guidance.

**Brief:** `docs/design-brief.md`, which covers adopt/adapt/reject and why. Where research
overrode the original ask:
1. "Pause updates" is required, not optional (WCAG 2.2.2).
2. No pulsing live dots.
3. 511NY reads "awaiting key", never "down".
4. "Changed in the last hour" uses in-memory history since process start, labelled with its real
   window, because prod's store is read-only and baselines need collectors. No timeline or
   playback until an archive exists.
5. Focus has its own non-amber colour.

**Rejected:** web fonts (bytes for no gain), a light default theme, a command language as the
only input, timelines over data we do not hold, gradient KPI cards.

**Build plan:** four parallel lanes with disjoint files.
* HERO: clock, city sentence, honest freshness chip, Pause, polite announcer.
* LEDGER: the 22-feed table with in-memory sparklines from the new `GET /api/ledger`, plus print
  CSS.
* MAP: borough framing, layers and selection in the URL, provenance footer on every entity, frame
  timing.
* ANSWER+MOBILE: the four answers (happening now, last hour, unusual, near me), a 2×2 grid on
  mobile, tokens, focus, contrast.

The orchestrator owns `index.html`, the backend (`/api/ledger`, `CachedFeed.history()`) and
integration.

## 2026-12-19 — UI upgrade shipped (`f57ef3d`..`bf4a980`)

Built in four parallel lanes against `docs/design-brief.md`, then integrated and critiqued over
three screenshot rounds (desktop 1440×900 and 390 px phone).

**Shipped**
- **Hero strip:** the New York clock and one sentence built only from live or stale envelopes
  ("357 trains on 24 lines · 3 lines disrupted · 4°C mostly clear · AQI 67 moderate · 2,049
  buses · 32,381 bikes available"). Every segment has its source and time. The freshness line is
  honest: "20 of 20 feeds current · 511NY awaiting key"; 511NY is never counted as down.
- **Pause updates** (button and `P`): WCAG 2.2.2. Resuming refetches current data. One polite
  live region speaks at most once a minute, and only on a material change.
- **Feeds tab:** all 22 feeds in a real table. Each row shows state as text plus a glyph, record
  count, age, TTL, and a sparkline of in-memory refresh history from the new `GET /api/ledger`. A
  detail row adds source URL, publish lag, the verbatim error and latency. Fewer than 2 points
  reads "collecting since", never a drawn line.
- **Answers:** four questions on the Now tab.
  - Happening now: verbatim MTA and NWS alerts.
  - Changed in the last hour: ledger record counts, labelled with the real window.
  - Unusual vs baseline: says exactly what history is missing.
  - Near me: geolocation only on click, nothing stored.
- **Map:**
  - Opens framed on the five boroughs.
  - `?layers=` and `?sel=` URL state, copy link (`L`), home (`H`).
  - MTA GTFS line colours; amber reserved for live and selection.
  - Status shown by shape as well as colour.
  - A provenance footer (source, fetched, stale after, published) on every entity drawer.
  - Search covers stations, lines and boroughs.
  - Unchanged SSE ticks no longer rebuild layer data.
- **Phone:** 2×2 Now grid (no sideways scroller), sheet gestures without scroll fights, safe-area
  insets, the legend moved clear of the map controls, 44 px tabs. No overflow at 320 or 390 px.
- **Accessibility:** a white focus ring with a dark halo (not amber), contrast tokens checked
  (muted text ≥5:1), global reduced motion, New York times throughout.
- **Print:** a light, dated record (hero, Now, alerts, the full ledger with source URLs), with no
  map chrome.
- **Security:** key-like query parameters are redacted in `/api/health` and `/api/ledger` URLs.

**Measured** (local, warm cache): first contentful paint 640 ms desktop, 404 ms on an iPhone 13
emulation. No horizontal overflow. Console: no errors; only deck.gl/luma.gl deprecation and
headless-GPU warnings remain, and the basemap "wood-pattern" warning is fixed. Frame timing
cannot be judged here (software WebGL). Main-thread render work is under 3 ms per SSE tick
per feed.

**Rejected while integrating**
- Shrinking the phone hero by putting the freshness line on the clock row: at 390 px it either
  truncated "awaiting key" (dishonest) or orphaned it.
- Hiding the zoom buttons on phones: pinch needs a single-pointer alternative (WCAG 2.5.1).

**Gate** (clean worktree at `bf4a980`): `just check` exit 0, 1433 passed, 74 skipped; `just
smoke` 20 OK, 2 SKIP (ny511_cameras, ny511_events). Pushed to `claude/confident-tesla-krwwhc`
at 16:19 UTC: live within 10 minutes (VM auto-deploy).

## 2026-12-19 — UI upgrade: prod verification

The new build (`/api/ledger` present) went live at 16:32 UTC.
- **Settled state, from 16:52:**
  - Homepage 0.17–0.26 s.
  - Every feed fresh except the two 511NY feeds, which read "awaiting key".
  - Density sampler 24/24 cameras.
- **Browser check of live.arinzeokigbo.com:**
  - Warm first contentful paint 516 ms on desktop.
  - No horizontal overflow at 1440 px or 390 px.
  - No console errors; only deck.gl and headless-GPU warnings.
- **Deploy window, 16:27–16:52:**
  - Two pushes a minute apart (`bf4a980`, then the log entry `a1d0fe2`) produced two deploys, at about 16:32 and 16:42.
  - Between them the second image built on the same e2-micro, and the sampler's first tick and cold-start fetches ran too.
  - Result: homepage loads of 1–7 s, two page loads timing out, and a 502 during the second restart.
  - Lesson: batch the upgrade-log entry into the same push as the code; every push to this branch is a rebuild and restart on a 1 GB VM.
- **Rejected: a warmer throttle** (5-minute floor, 2 refreshes at once), drafted during the slow window.
  - The warmer ran 15:35–16:19 with 0.4 s homepage loads, so the evidence pointed at the deploys, not the warmer.
  - Not shipped. Revisit if CPU-credit throttling shows up outside a deploy.

## 2026-12-19 — Baseline history on prod, neighbourhood search, jank measured

Closing the "still dark" items from the UI upgrade.

**Verified first:** the previous push (`dab5c9d`, docs only) deployed at about 17:16 UTC.
There were about 2.5 minutes of 502s and timeouts during the restart. It has been 200 since,
with 20 feeds fresh and the two 511NY feeds reading `not_configured`.

**Unusual vs baseline: now answers.**
- **Why it was dark:** baselines read `metric_samples`. Prod runs nyc-dash alone with the
  DuckDB file read-only and no nyc-collect, so the table never gained a row.
- **Fix:** a metric sampler in nyc-dash. Every 10 minutes it computes the catalog metrics
  from the dashboard's own cached feeds (no extra upstream traffic). It writes changed rows
  to a lock-free Parquet spool (`nyc_live.metric_spool`, same design as the density spool).
- **Readers:** `is_it_unusual`, `history` and the catalog read
  `Store.metric_relation()`, which is the table plus the spool, one row per key. The table
  wins, then the newest file.
- **Seeding:** once per data directory it runs the collector's Socrata backfill (server-side
  day aggregates). Live run: 6,035 rows over 72 days from 22 requests in about 130 s, peak RSS
  292 MB.
- **Result:** daily 311 and collision figures are graded today against 8 same-weekday
  samples. Example from the live check: Staten Island had 13 crashes against a usual 4.7 to
  11.6, so it reads "above usual".
- **Still waiting:** hourly metrics (trains, alerts, bikes, weather) need 6 same-hour-of-week
  samples, which is six weeks of uptime. Until then they stay an honest
  `insufficient_history`, and the panel says how many figures are waiting.
- **Bug caught in the live check:** parts written in the same tick shared a filename, so
  the backfill's parts were overwritten by the live tick's part. Names now carry a
  per-process sequence. Regression tests cover this in the spool and the sampler.
- **Rejected:**
  - Writing every tick unconditionally: 4x the rows for no information. Only changed rows
    are written.
  - Opening the store writable in the dashboard: it would block the MCP server's reads.
  - Lowering `MIN_BASELINE_SAMPLES` to light up hourly metrics sooner: that would weaken
    the claim, not the wait.

**Neighbourhood search.**
- `GET /api/places/neighborhoods` serves the 262 NTA 2020 neighbourhoods with name,
  borough, interior point and bbox. Polygons stay on the server.
- Size: 38 KB raw, 10 KB gzip. It is cached for an hour in the browser when fresh, and
  carries the boundaries feed's status, timestamps and source.
- Search loads it lazily on first focus, so first paint never waits for it.
- Matching: prefix first, then word start, at most 5 results. Selecting one frames the map
  on the bbox.
- Each result shows "NYC Planning NTA 2020 · fetched …". A down feed means no
  neighbourhood results, never a bundled list.
- Browser check: "astoria" returns 5 neighbourhoods, then stations. No console errors and
  no overflow at 390 px.

**Jank, measured as far as this container allows.**
- Setup: all layers on (about 10,400 points: 2,608 subway, 2,521 Citi Bike, 2,192 buses,
  974 cameras, 1,000 311, 1,000 inspections, and the rest), panning while SSE updates
  arrived.
- In 37 s of CPU profile, our own scripts took about 134 ms and deck.gl plus MapLibre about
  570 ms.
- The remaining ~27.7 s was native `(program)` time: headless Chromium's software WebGL
  rasteriser.
- So JavaScript cost is not the bottleneck. Real frame timing at 20k points needs a GPU
  device, and remains an accepted exception for this container.

**Accepted exceptions (still dark, with reason)**
- **511NY:** needs NYSDOT key approval. The feeds read `not_configured` and "awaiting key".
- **Hourly baselines:** need six weeks of uptime by construction (see above).
- **Frame timing on a GPU:** cannot be measured in this container; JavaScript cost is
  measured and small.
- **Phone header, about 160 px:** shrinking it either truncated "awaiting key" or broke
  the zoom alternative (rejected earlier). A collapsible hero is the next candidate.

**Gate** (clean worktree at `b320e65`): `just check` exit 0, 1452 passed, 74 skipped. `just
smoke`: 20 OK, 2 SKIP (ny511_cameras, ny511_events). Pushed to
`claude/confident-tesla-krwwhc` together with this entry, so there is one deploy. It will be
live within 10 minutes (VM auto-deploy). The metric sampler's first tick runs 3 minutes
after start, and the backfill a few minutes after that.

## 2026-12-19: Feed warm-up fix (never-fetched static feeds, stale 30 s feeds)

- **Symptom, 16:43 to 16:49 UTC (the deploy window above):** `mta_subway_stops` and
  `mta_elevator_outages` read `never_fetched` with zero attempts in `/api/ledger`; the 30 s feeds
  (subway, bus, LIRR, ferry) and Citi Bike went stale; fetch latencies were 13 to 62 s.
- **Root cause, in code:** the deploy contention was the trigger; these defects made it stick.
  - The warmer gathered every due feed, waited for the slowest under a 60 s `wait_for`, then
    slept 30 s. A round took 90 s or more, longer than a 30 s TTL plus the 60 s health grace.
  - The static GTFS stops parse runs in a worker thread and took over 60 s on the starved VM.
    The timeout cancelled the await but not the thread, left no error or history (so health said
    `never_fetched`), and the next round started another parse of the same zip. The elevator
    station index started one more. The piled-up parse threads starved the event loop.
  - A cancelled static GTFS download left the 24 h rate-limit stamp in place, so the next
    attempt would sleep for a day holding the per-URL lock.
- **Fix:**
  - Static GTFS stops and shapes parses are single-flight and cancellation-proof (`ParseMemo`),
    shared by the stops feed and the elevator index. A cancelled download releases its stamp.
  - The warmer schedules each feed on its own on a 5 s tick, with one refresh per feed in flight.
    Short-TTL (2 min or less) and long-TTL feeds use separate lanes (4 and 3 slots). A failed feed
    backs off one TTL, clamped to 30 s to 5 min. Startup delay is 5 s. Timeout is 180 s.
  - A warm timeout is recorded as an `upstream_timeout` error, never swallowed.
  - This is not the throttle rejected above: the cadence stays each feed's TTL and the 30 s
    feeds refresh at least as often as before.
- **Local run (sandbox, real upstreams):** every configured feed warmed within about 55 s of
  start; the 30 s feeds refreshed every 34 to 35 s; the stops feed reused the elevator index's
  parse (2 ms).
- **Gate** (clean worktree, code identical to `b0cf052`): `just check` exit 0, 1432 passed,
  86 skipped. `just smoke` 18 OK, 3 SKIP (no 511NY or Bus Time key in the sandbox), 1 FAIL:
  `dot_cameras`, because the sandbox cannot reach webcams.nyctmc.org at all (plain curl gets no
  response); prod serves it fresh. Pushed to `claude/confident-tesla-krwwhc` together with this
  entry, as one deploy: live within 10 minutes of the push (VM auto-deploy).

## 2026-12-19: 511NY disabled until NYSDOT issues the key

- **Owner request:** switch the 511NY features off while the key is pending, and turn them on
  when the key arrives, with no code change.
- **Design:** `nyc_live.feeds.KEY_PENDING_FEEDS` = `ny511_cameras`, `ny511_events`. While
  `NY511_API_KEY` is unset, both are disabled: left out of `/api/health`, `/api/ledger`, MCP
  `feed_health` and warm-up, so they never read as an error and never make a fetch attempt.
  The adapters stay registered. A direct request (`/api/ny511_events`, the MCP tool) still
  returns an honest `not_configured` envelope without touching the upstream. The sidebar hides
  the "Traffic incidents" toggle and forces the layer off while its envelope says
  `not_configured`. Bus Time keeps its existing "awaiting key" behaviour.
- **Re-enable:** add `NY511_API_KEY=<key>` to the VM's environment file used by nyc-dash, then
  restart the dashboard (or let the next deploy restart it). Both feeds then appear in health,
  warm on the next tick and the toggle comes back. No code change.
- **Tests (offline, network blocked):** `tests/services/test_key_pending_feeds.py` covers key
  absent and key present; the integration health tests now expect 511NY absent without a key.

## 2026-12-19 — Incident: prod unresponsive after the baseline push; metric sampler now opt-in

**What happened** (`9414577`, pushed 17:31 UTC):
- 17:40–17:53: the site timed out, static files included. That is far longer than the usual
  2.5-minute deploy restart.
- 17:53: the new build answered (homepage 0.3 s, feeds recovering).
- 17:56: the metric sampler's first run began the one-time Socrata backfill.
- From about 17:58 the VM stopped answering again; it was still down at 18:05.
- 18:12: it was answering slowly (homepage 5.3 s, 6 feeds stale). The backfill had
  finished (6,035 rows), but the first tick still had not.

**Overlapping deploys.** A concurrent session pushed two warm-up commits on top of
`9414577`: `4c8e968` (the warmer's static and long-TTL lanes) and `c52ae94` at 18:02
(511NY disabled until the key exists, and a wider warm lane). The VM therefore built and
restarted more than once in this window. I found this only when my mitigation push was
rejected. I merged their work rather than force-pushing, and gated the merged result.

**Cause, as far as I can see from outside:**
- The timing points at the metric sampler's first run (backfill, then the first tick).
- That run came on top of the cold start (feed warmer, density model load) on the 1 GB
  e2-micro.
- I cannot see the VM's memory or CPU from here. Locally the same run peaked at 292 MB and
  took 130 s, but this container has far more CPU and no swap.
- That local check was not a valid proxy for prod.

**Mitigation:**
- The sampler is now off by default (`NYC_DASH_METRIC_INTERVAL_S` defaults to 0). That
  returns the dashboard's background work to the last verified-stable set: warmer and density
  sampler.
- The readers (table plus spool), neighbourhood search and the endpoint stay. They do nothing
  until asked.
- Any spool files already written on prod are read as history; they are real samples.

**Consequence:** "unusual vs baseline" goes back to honest `insufficient_history` on prod
until the sampler is proven safe.

**Before re-enabling it:**
- Run the sampler and the backfill inside a 1 GB, 2-vCPU-burst budget, such as a
  memory-capped cgroup, with the warmer and density sampler running.
- Move the backfill out of the web process: a one-shot job, or a low-priority thread with
  small pages.
- Re-enable by setting the environment variable on the VM. Do not change the code default.

**Lesson:** a background job's first run on prod must be measured under prod's memory and
CPU limits, not just locally. On a 1 GB VM, new background work stays opt-in until that
measurement exists.

**Mitigation push.**
- The merged gate found `c52ae94` red on its own:
  `tests/integration/test_phase1_feeds.py` still looked up the 511NY feeds in health after
  they were removed from it.
- Fixed the test: those feeds must be absent from health and `not_configured` on a direct
  refresh.
- Gate on the merged head (`72013a4`): `just check` exit 0, 1470 passed, 74 skipped.
  `just smoke`: 20 OK, 2 SKIP.
- Pushed with this entry. It will be live within 10 minutes (VM auto-deploy), and the
  restart comes up with the metric sampler off.

**Mitigation verified on prod (18:43–18:47 UTC):**
- Sampler reads "switched off"; 20 of 20 feeds fresh (511NY is now hidden by `c52ae94`);
  homepage 0.21 s.
- `/api/places/neighborhoods` is fresh with 262 entries.
- Browser: "astoria" finds 5 neighbourhoods, then stations. No console errors, no overflow at
  390 px.
- "Unusual vs baseline" grades 3 figures, using the real backfill history already in the
  spool.

**Revised read of the outages:**
- Just before my push was picked up, the previous build ran a normal sampler tick (674
  rows; backfill skipped by its marker) with responses of 0.5–0.9 s.
- The outage then ran from 18:30 to 18:42, starting when the VM picked up the push.
- So the image build and restart on the 1 GB e2-micro is the main cause: about 12 minutes
  down per deploy today, against 2.5 minutes earlier. The backfill may have added to the
  17:58 stall.
- The sampler stays off until measured under a 1 GB cap.
- Highest-value fix: build the image off the VM (CI to a registry) so a deploy is a pull
  and a restart.

This entry was committed locally and not pushed on its own, because every push currently
costs about 12 minutes of downtime. It goes out with the next code push.

## 2026-12-19 — Compact phone header; hourly history collection resumed

**Phone header: 141 px to 98 px.**
- Collapsed (the default on phones), the header is one line: the clock, the start of the
  city sentence, and a "More" button. "More" expands the full sentence, the date and the
  freshness line.
- Screen readers always get the full sentence.
- The freshness line stays visible while collapsed whenever a feed is stale, down or
  loading. When every feed is current, the status dot carries that and the line waits for
  "More".
- This gives the map 43 px more height on a 390 px phone. Desktop is unchanged.
- Measured on iPhone 13 and iPhone SE emulation: no overflow, keyboard toggle works, no
  console errors.
- Iteration: the first version put "Less" between the clock and the sentence; it is now
  pinned right. The search placeholder was cut off at 390 px ("…lines, rou") and is now
  "Search places, stations, lines" (the full description stays in the aria-label).
- Rejected:
  - Shrinking the wordmark row: the 36 px controls with 44 px hit areas set its height.
  - Dropping the freshness line on phones: degraded states must never be hidden.

**Hourly history: collection resumed.**
- The metric sampler's 10-minute tick is on again by default. The one-time backfill is
  opt-in (`NYC_DASH_METRIC_BACKFILL_WEEKS`, default 0); prod's spool already holds it.
- Evidence for prod: at 18:29 a tick ran with responses of 0.5–0.9 s.
- Evidence locally: with the density sampler on, 5 ticks at a 60 s cadence held RSS at
  404–440 MB, against 456–472 MB with the sampler off. Health responses stayed around 2 ms,
  and each tick wrote only changed rows (39 of 674).
- Hourly baselines still need 6 same-hour-of-week samples, which is six weeks of uptime by
  construction; the panel keeps saying how many figures are waiting.

**Accepted exceptions (unchanged):**
- **511NY:** needs the NYSDOT key.
- **Frame timing on a real GPU:** not measurable in this container. JavaScript is
  measured: about 0.13 s of our own code per 37 s.

**Gate and push:** see the next entry. This entry goes out in the same push as the code,
together with the earlier unpushed verification entry.

**Gate** (clean worktree at `d179904`): `just check` exit 0, 1473 passed, 74 skipped. `just
smoke`: 20 OK, 2 SKIP (ny511_cameras, ny511_events). Pushed to
`claude/confident-tesla-krwwhc`. It will be live within 10 minutes (VM auto-deploy), after
the build window, which has been about 12 minutes of downtime per deploy today.

## 2026-12-19 — Prod re-verification sweep; two fixes; layered image to shorten deploy outages

**Re-verified on prod after the 19:04 push** (Playwright against live.arinzeokigbo.com, scripts
in the session scratchpad):
- Desktop hero renders on one line.
- Keyboard: `/` focuses search, `?` opens the shortcut sheet, `Esc` closes it, `P` prints.
  Every tab stop shows a visible focus ring, with one exception, fixed below.
- Ledger: 20 feeds, each with a sparkline and a source URL. 511NY is hidden while its key is
  pending (see "511NY disabled…").
- Near me, with the location spoofed to Grand Central, returned the real station 110 m away
  with its arrivals.
- URL hash state (layer, zoom, selection) round-trips.
- Mobile sheet: swiping up snaps to full and swiping down snaps to peek. No console errors.

**Fix 1: silent tab stop.**
- deck.gl's overlay wrapper `<div tabindex=0>` had no name and no role, so keyboard users
  landed on an invisible stop.
- It is now `tabindex=-1 aria-hidden=true`. Map keyboard control stays on MapLibre's
  labelled canvas.
- Regression test: `test_deck_wrapper_is_not_a_silent_tab_stop`.

**Fix 2: sheet "half" snap.**
- On a 390×664 viewport, Enter on the sheet handle moved the sheet from peek 409 to 381.
  That is a 28 px step, which reads as broken.
- Half is now at least 50% of the available height, and at least the midpoint between peek
  and full: 409 to 261 on the same viewport.
- Tests assert that half is ≥ 50%, at least 100 px above peek, and at least 50 px below
  full.

**Deploy outages: layered Docker image.**
- Today's evidence: each deploy took the site down for about 12 minutes. Outages started
  with the VM's image build, not the app.
- Cause: the Dockerfile copied all source before `uv sync`, so every code change reinstalled
  every dependency (onnxruntime, numpy, duckdb and others) on a 1 GB machine.
- The image now has two install layers:
  1. Lockfile and package manifests only, with `uv sync --no-install-workspace`.
  2. Source, then a workspace-only sync.
- Measured here, building through the proxy-CA scratch copy described in the file header:
  - Full build: 32 s.
  - Rebuild after a code-only change: 4.8 s. Layer 1 came from cache; the code-layer sync
    took 3.1 s.
  - The container serves `/api/health` 200 within 2 s under
    `nyc-dash --host 0.0.0.0 --port 8080`.
  - torch and nyc_vision are absent.
  - Image size: 756 MB.
- Not yet verified: the VM's deploy script is not in this repo. The saving only shows up if
  the VM keeps Docker's build cache between deploys (no `--no-cache`, no
  `docker builder prune`). The first deploy after this change still rebuilds layer 1 once.
  The deploy after that shows the real effect.
- Rejected:
  - Building on the VM with `--memory` limits: slower and no less downtime.
  - Moving builds to CI with a registry: the right next step, but it needs registry
    credentials on the VM and changes to the deploy script outside this repo.

**Accepted exceptions (unchanged):**
- **511NY:** needs the NYSDOT key.
- **Hourly "unusual" baselines:** need six same-hour-of-week samples, so about six weeks of
  collection. Collection is running; daily baselines already grade.
- **20k-point frame timing on real GPUs:** not measurable in this container. Our JavaScript
  measures about 0.13 s per 37 s.

**Gate and push** (clean worktree at `db245e7`):
- `just check` exit 0: 1474 passed, 74 skipped.
- `just smoke`: 20 OK, 2 SKIP (ny511_cameras, ny511_events).
- Pushed 19:58 UTC. Live within 10 minutes of the VM picking it up.

**Prod verification:**
- Failure windows from a 20 s health probe:
  - 20:00:43 to 20:01:34.
  - 20:02:47 to 20:10:36.
  - One 502 at 20:14:16, the container swap.
- About 9 minutes in total, against about 12 for each earlier deploy today. As expected,
  this deploy had to build the new dependency layer once.
- The new JavaScript is served: `removeDeckTabStop` in app.js and the new half rule in
  layout.js.
- `sweep2.js` against prod:
  - No unnamed tab stop remains. Every stop shows a ring; the tabpanel draws its ring on
    its first child.
  - Enter on the sheet handle now goes from peek 409 to half 261, where it used to stop at
    381.
  - Swiping up gives full (114) and swiping down gives peek (409).
- All 20 feeds are fresh. The metric sampler's first tick ran at 20:17:31 and wrote 618
  rows.
- Latency was uneven, up to about 8 s, for roughly 10 minutes after the swap while the VM
  paged back in from swap. From 20:26: home 0.23–0.41 s, health 0.14–0.22 s.
- This log-only push changes no file the image copies, so it is the first deploy whose
  build should be fully cached. The next entry records its outage window.
