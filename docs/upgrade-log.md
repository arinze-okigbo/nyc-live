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
