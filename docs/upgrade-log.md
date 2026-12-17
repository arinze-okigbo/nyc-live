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
