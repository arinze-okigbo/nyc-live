# Verification: final gate evidence (2026-12-17)

Each claim below names the command that produced it and that command's result. Commits
are on `claude/confident-tesla-krwwhc`. Times are UTC.

## Clean-copy gate

Run in a fresh `git worktree` at `1b724ec` (check) and `53d0a49` (smoke and live tests).
Only tests and docs changed between the two.

| Command | Result |
|---|---|
| `just check` (ruff format, ruff check, pyright, pytest) | exit 0: `All checks passed!`, pyright `0 errors`, pytest **1339 passed, 81 skipped** |
| `just smoke` | exit 0: **19 OK, 3 SKIP** (`ny511_cameras`, `mta_bus`, `ny511_events`; no key) |
| `just test-live` (`NYC_LIVE_TESTS=1`, real upstreams) | exit 0: **68 passed, 2 skipped** (the bus and 511NY keys are not set) |

This sandbox needed two adjustments, and neither changes what is tested:

- `download-r2.pytorch.org` fails TLS verification behind the sandbox proxy, so a fresh
  worktree cannot download torch. The clean copy was synced with
  `--no-install-package torch --no-install-package torchvision` and run with
  `UV_NO_SYNC=1`. The real-YOLO test is skipped there. It passes in the main environment,
  which has torch 2.14.0+cpu: `uv run pytest tests/vision/test_detector.py` gives 12
  passed and 1 skipped (the "ultralytics missing" message test).
- Python cannot verify `unpkg.com` through this proxy, although curl and Chromium can, so
  the pytest first-paint probes skip. First paint was measured directly in Chromium; see
  Phase 7.

Skips in `just check` are the live-only tests, the two never-recorded DOT camera fixtures,
and environment-dependent cases. Each skip states its reason in the pytest output.

## Done-when: a stranger, under 5 minutes

Run from an empty `HOME` and an empty uv cache, installing from the public GitHub repo with
no clone. The full output is in `docs/evidence/`.

| Step | Command | Result |
|---|---|---|
| Install and connect | `uvx --from 'git+https://github.com/arinze-okigbo/nyc-live@claude/confident-tesla-krwwhc#subdirectory=packages/nyc-mcp' nyc-mcp`, driven by an MCP stdio client | Connected in **5.4 s**: 36 tools; prompts `morning_brief`, `commute_check`, `event_scout`, `whats_happening` |
| History, optional | `NYC_LIVE_DATA_DIR=$HOME/.nyc-live uvx --from '...#subdirectory=packages/nyc-collect' nyc-collect backfill` | **160 s**, 22 requests: 420 daily samples each of `nyc311.requests`, `collisions.crashes` and `collisions.injured` |
| Ask | `claude -p "What is happening in NYC right now, and is any of it unusual? Cite sources and how fresh each is." --mcp-config stranger-mcp.json --strict-mcp-config --allowedTools "mcp__nyc-live__*"` | Answered in **50 s**; see below |

Total from nothing to an answer: about 3.5 minutes, including the optional backfill.

What the answer contained (`docs/evidence/stranger-answer-2026-12-17.md`):

- Every row names a source and a freshness. Examples: subway about 6 s old, Citi Bike about
  2 min, 311 **39 h behind**, collisions about 3 days behind.
- "Unusual" was answered from 8-week same-slot baselines with sample counts. 311 on Tue
  Dec 15 was below usual: 10,537 against a median of 12,090 and a usual range of
  11,224 to 12,318, from 8 samples. Collisions and injuries on Sun Dec 13 were usual.
- 16 metrics had too little history, and the answer says they were "not checked", not
  "normal".
- Bus and 511NY are named as unavailable for lack of keys. Camera crowd counts are named
  as unavailable because no vision run had written to that data dir.

Without the backfill, `is_it_unusual` answers "Cannot tell yet: no metric has a baseline"
(`docs/evidence/stranger-tools-2026-12-17.txt` shows the earlier run). That is a correct
Missing answer, not an invented one.

Every answer carries provenance with `fetched_at`, `stale_after` and `status`. In the
tool-level run, `city_now` returned 13 sections with 30 provenance entries, and
`is_it_unusual` returned 21 sections with 150.

## Phase gates

| Phase | Gate | Evidence |
|---|---|---|
| 2: feeds | check, smoke and test-live green | `docs/upgrade-log.md` "Phase 2"; this page's clean-copy gate |
| 3: question layer | 33 or more coverage questions | `tests/coverage`: 36 of 36 answered live at the Phase 3 gate (`docs/upgrade-log.md` "Phase 3") |
| 4: warehouse | 3 historical questions answered from the warehouse alone, with sample counts | `uv run python scripts/history_questions.py --run` exits 0; answers in `docs/upgrade-log.md` "Phase 4" |
| 5: vision | NTA rollups, confidence, coverage | See Phase 5 below |
| 6: distribution | uvx stdio from clean state; HTTP with auth and rate limits; Docker; client snippets; registry; changelog; security | See Phase 6 below |
| 7: dashboard | semantic layer, warm first paint under 2 s, labelled demo | See Phase 7 below |
| 8: truth | README and docs match reality | `9e904e0`; this page |

## Phase 5: vision

- **NTA rollups and confidence:** code in `958306d` and `6bb2fd3`. Tests:
  `tests/services/test_semantic_compute.py` (rollup, frame weighting, boundaries down) and
  `tests/services/test_semantic_unusual.py` (confidence grading, `crowd_level` fields).
- **Live run (under 2 h, 60 cameras):** fetch failure **0.045 %** (3 of 6,600 attempts);
  60 cameras, 6,510 frames, 39,060 samples over 1.82 h. Exact commands and output are in
  `docs/vision.md` "Gate status".
- **On that data:**
  - 45 NTAs got rollups.
  - `crowd_level` returned detections with confidence `medium` (12 frames), a `low` camera
    row (4 frames), and an honest "no baseline yet".
- **24 h gate:** not run, because there is no persistent machine. The runbook is in
  `docs/vision.md`. The partial chart `docs/vision-partial-2026-12-17.png` covers 3 local
  hours and is labelled as such.

## Phase 6: distribution

- **uvx stdio from clean state:** see the done-when section. The wheel form
  (`uvx --from nyc_mcp-0.1.0-py3-none-any.whl --with nyc_live-0.1.0-py3-none-any.whl nyc-mcp`)
  also did an `initialize` and `tools/list` round trip from a clean HOME.
- **HTTP:**
  - `NYC_MCP_TOKENS=<t> uv run nyc-mcp --http --port 8792`.
  - `GET /healthz` returned `{"status": "ok", "version": "0.1.0", "tools": 36}`.
  - `claude mcp add --transport http ... --header "Authorization: Bearer <t>"` gave
    `√ Connected`. With a wrong token it gave `HTTP 401`.
  - The token appears 0 times in the server log.
  - Offline: `uv run pytest tests/mcp/test_http_auth.py` gives 12 passed (401, 429 with
    Retry-After, 413, open healthz, refusing a non-loopback host without tokens, tool
    timeout).
- **Claude Code stdio:** `claude mcp add nyc-live -- uv run --directory <repo> nyc-mcp`,
  then `claude mcp list`, gave `√ Connected` from a temp HOME.
- **Claude Desktop and Cursor snippets:** `uv run python scripts/test_client_snippets.py
  "$PWD" http://127.0.0.1:8794/mcp <token>`, against `nyc-mcp --http` with that token,
  printed `OK, 36 tools` for all four snippets:
  - Desktop stdio
  - Desktop remote via `mcp-remote`
  - Cursor stdio
  - Cursor URL with headers

  The apps themselves are GUI apps and were not driven.
- **Docker (built and run, 2026-12-18):** `dockerd` 29.9.3 could be started in this
  sandbox after all.
  - Build: `docker build --build-context ca=/root/.ccr -f <scratch copy> -t nyc-live:dev .`
    finished in 15 s and produced a 700 MB image. The scratch copy only adds the sandbox
    proxy CA, and its diff is the 3 lines described in the Dockerfile header. The
    unmodified file fails only at TLS to PyPI through this proxy.
  - Container as uid 10001, without torch, running `nyc-mcp --http`:
    - `/healthz` returned `{"status": "ok", "version": "0.1.0", "tools": 36}`.
    - `/mcp` returned 401 without a token and 200 for `initialize` with one.
    - `claude mcp list` showed `√ Connected`.
    - The token appears 0 times in `docker logs`.
  - `nyc-dash` container: `/` returned 200, and `/api/citibike` was `fresh`.
  - Compose (`NYC_MCP_TOKENS=... docker compose -f deploy/compose.yaml up -d --no-build`):
    - `config -q` is valid.
    - `init` exited and `mcp` became `(healthy)`.
    - `dash` on 8080 served `fresh` subway data.
    - `--profile collect run --rm collect nyc-collect once` wrote rows (449 subway
      positions, 3 weather observations).
    - Without `NYC_MCP_TOKENS`, compose refuses to start ("required variable ... missing").
- **Registry:** `server.json` validates against
  `https://static.modelcontextprotocol.io/schemas/2025-09-29/server.schema.json` with
  `jsonschema`.
- **Security:**
  - `git grep` secret patterns over tracked files, and `git log -p --all -S AKIA` over history:
    no matches.
  - `pip-audit` 2.10.1 on the exported lock printed `No known vulnerabilities found`,
    after upgrades. torch and torchvision can't be audited because they come from the
    PyTorch index, and the image excludes them.
  - `history_query` takes no SQL; see `docs/security.md` for the test names.

## Phase 7: dashboard

- Warm first paint, measured in Chromium against `uv run nyc-dash` on live feeds.
  - New page per load, after one warm-up load: FCP **48, 48, 60, 92 ms**.
  - Same-tab reloads 1.5 s apart: **232 to 856 ms**.
  - Reloads fired back to back, while the previous page's requests were still in flight:
    up to 2.3 s. That is a measurement artifact of the reload loop, recorded for
    completeness.
- Lane runs of the pytest first-paint test (`docs/upgrade-log.md` "Phase 7"): 160 to
  276 ms.
- Semantic layer: the page calls `/api/semantic/{is_it_unusual,history,...}`, the same
  service functions as the MCP tools.
- Demo mode: `nyc-dash --demo` shows the amber "DEMO, recorded ..." badge, and the status
  chip reads "Replay".
- `uv run pytest tests/dash`: 232 passed.

## Blocked, with reasons

- **The 24 h vision gate (50+ cameras, under 2 % failure, visible rush):** not run. There
  is no persistent machine, and sessions end. It is a runbook in `docs/vision.md`, never
  reported as passed.
- **MTA bus:** `MTA_BUS_TIME_API_KEY` is on the Default environment but was not visible in
  this session, so the feed reports `not_configured`.
- **511NY:** needs `NY511_API_KEY` from NYSDOT, so it is key-gated. The keyless website
  backend is deliberately not used.
- **PyPI:** `nyc-mcp` and `nyc-live` are not published. The quick start installs from
  GitHub with `uvx --from git+...`.
