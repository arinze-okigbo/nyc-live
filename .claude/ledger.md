# Orchestrator ledger

Orchestrator-owned. Not `docs/**` (docs-writer owns that). Rewritten each cycle.
The **Constraints** section is pasted verbatim into every worker brief.

---

## Constraints learned (append-only — never prune)

1. **Repo-wide formatters are destructive mid-cycle.** `just fmt` / repo-wide
   `ruff format` rewrites files other lanes are mid-edit in. Observed: a design
   lane's `just fmt` reformatted two Python files belonging to two other lanes.
   Workers format their own paths only.
2. **`just check` in a worker is worse than useless.** It runs the full suite over
   other lanes' half-written files, so the worker reports failures it didn't cause
   and is tempted to "fix" them. **The full gate is orchestrator-only, run once
   after the join.** All nine agent definitions were rewritten to remove this.
3. **`git stash` in a shared worktree destroys peers' uncommitted work.** An agent
   stashing to inspect its own diff briefly reverted two other lanes. Same class:
   `git checkout -- .`, `git restore`, `git clean`, `git add -A`.
4. **Ownership must forbid verbs, not just paths.** The original ownership map
   banned editing files but never banned the commands that ignore paths entirely.
   That gap caused every incident above.
5. **~6 concurrent write agents hits this account's session rate limit** and killed
   six mid-edit at once. Cap write lanes at 3–4, staggered. Read-only lanes 6–8.
6. **Never fan out across an interface that isn't decided yet.** Parallelism is
   safe here only because `contracts.py` is frozen and the frontend was
   pre-modularized — the conflicting decisions were made once, up front, by one
   mind. If a cycle needs two agents to agree on a new shape, that cycle is
   single-threaded: design the interface, freeze it, *then* fan out.
7. **~79% of multi-agent failures are specification/design/verification** (MAST,
   1,600+ traces) — i.e. the orchestrator's, not the workers'. Brief quality is
   the product.
8. **Briefs must invite disagreement.** Agents given "this brief may contain
   errors" caught real bugs in their own briefing: a wrong date format
   (DD/MM vs MM/DD, proven three ways) and a false premise about persisted history.
9. **Give agents permission to find nothing.** Those told a "nothing found" report
   is a success produced more honest work than those implicitly expected to ship.
10. **A design change you have not looked at is a guess.** Discs-at-every-zoom
    passed review in code and buried Manhattan in a solid mass on screen.
11. **Commit at every green gate.** Recovery from the six-agent kill only worked
    because the gate was green and diffs were coherent. Blast radius = one cycle.
12. **Subagents never spawn subagents.** Keep the tree depth 1 so the orchestrator
    always knows who holds which file.

---

## Backlog (each item carries its falsifiable claim, ready to paste)

**Ops-center build** — full spec at `scratchpad/OPS_CENTER_SPEC.md`.
- `/api/history/{table}` — *Claim: no dash route serves history except
  camera_density_history; adding bucketed read endpoints over Store.query_readonly
  unblocks replay. Do NOT expose warehouse.py's raw SQL to the browser — SELECT-only
  but not cost-bounded, so a cross join is a trivial DoS.*
- `nyc-historian` writer — *Claim: contracts.py declares bike_station_status,
  weather_observations, service_requests_311, subway_positions and NOTHING writes
  them; the only INSERT sites are feed_fetches, camera_frame_fetches, cameras.
  Verify by grep before building.* Volume: subway_positions ≈ 2M rows/day.
- Event + correlation engine — *Claim: the frontend has no concept of an event;
  all 4,061 lines of static/js render current state.* Budget <6 alerts/operator/hour
  (ISA-18.2 / EEMUA 191; >30 is formally "seriously deficient").
- Video wall `/wall` — alarm-driven pop-up FIRST; without it a 4×4 grid is
  decoration. Verify hotlink/CORS live before committing to browser-direct `<img>`.
- Time conductor, wall-mode stylesheet, baselines. See spec for ordering.

**Open bugs (fix lanes died mid-edit on the rate limit):**
- SSE client half of per-feed params. Server half landed. *Claim: buses drop
  3000→1000 fifteen seconds after load; assert counts are unchanged across two ticks.*
- detail-panel fabricates "no longer tracked" on errored/truncated envelopes and
  latches forever.
- Subway trip cache never refreshes (miss rate 4.6% at 1min → 6.5% at 6min).
- Search dropdown stays armed after click-away; Enter opens an unseen result.
- `highlightedBusRoute` stranded, no indicator, no way to clear.
- One SSE hiccup downgrades to polling permanently.
- Layer counts present page size as citywide total — `alerts-banner.js:131-135`
  already solved exactly this and calls it "the bug this function exists to prevent".

**Perf** (baselines to beat): SSE re-sends 92% byte-identical data every cycle
(~680MB/hr per tab); data-sync fetches feeds whose layer is toggled OFF (~2.2MB
wasted per load); mta_bus cold fetch blocked 9.7s and 28.5s inline.

---

## Camera / media constraints (MEASURED — do not re-derive)

- **No video stream exists.** DOT's own Angular bundle (1,027,933 B) has zero
  matches for m3u8/hls/rtsp/webrtc/mjpeg/dash. `/stream`, `/video`, `/index.m3u8`,
  `/hls` all 404. Snapshot polling IS the design, including in DOT's own grid.
- **Poll at 2s.** Measured inter-frame gap: 2.06–2.19s for most cameras, 5.13s for
  some. Faster is pure waste. `cache-control: no-store`, so `?t=` is unnecessary.
- **No quality parameter.** `?w=1280`, `?size=large`, `?quality=100` all return
  byte-identical bytes. The ONLY honest route to "better quality" is *selecting the
  higher-res cameras*: of 973 surveyed, 821 are 352×240 but **121 are ≥640px**,
  incl. 23 at 1920×1080 and one 4K (BQE @ Kosciuszko, ~1.0 MB/frame — exclude or
  poll slowly). Build an HD-wall preset from those 121, mostly highway cams.
- **No CORS header.** `<img>` display works; `canvas.getImageData`,
  `createImageBitmap`+WebGL, and ANY client-side upscaler or CV are blocked by
  canvas tainting. `crossorigin` fails the load. Client-side WebGL/WebGPU
  upscaling is off the table — CSS `image-rendering` only, and label it upscaled.
  `X-Frame-Options: DENY`, so their multiview page cannot be iframed.
- **ToS forbids proxying.** The subscriber agreement §6: *"Transferring the
  contents of the Department's web service directories, in whole or in part, to
  the User's site is not permitted."* §5 limits permitted use, §4 requires
  attribution, §7 lets DOT kill cameras without notice. **Browser-direct `<img>`
  is the sanctioned mode; do NOT proxy or cache frames through our origin.**
  This also structurally reinforces docs/privacy.md — no frames touch our server.
- **Scaling is bandwidth-bound, not connection-bound.** Origin serves HTTP/2, so
  the HTTP/1.1 6-per-origin limit does not apply. 36 cams staggered @0.5Hz: 714
  requests, 0 errors, 2.94 Mbit/s, p95 57ms. 25-tile SD ≈1.8 Mbit/s; 25-tile
  1080p ≈19.5 Mbit/s — that is the real ceiling.
- **Undocumented but open:** `POST /cameras/graphql` (no auth) exposes
  `preset(presetId){cameraIds}` backing DOT's own grid, and `mapSettings`.

## Scanner audio — NO-GO for embedding (do not retry)

- NYPD's digital rollout has encrypted precincts borough-by-borough since 2024;
  Citywide 1/2/3 and Transit stay open. Local Law 46-2026 grants *credentialed
  press* access to encrypted feeds — not public access.
- `audio.broadcastify.com/<id>.mp3` → **401**. Their ToS §9(d) requires a
  commercial licence for *any* embedding/relay/re-streaming; API access only via
  their developer programme; they monitor for programmatic use.
- OpenMHz: `api.openmhz.com/systems` → Cloudflare challenge, `/systems` → 403.
  Also archives, not live.
- **Honest options only:** a plain hyperlink out to Broadcastify's player (a link
  is not embedding), or your own RTL-SDR (legal to receive, but moves the
  retransmission question onto you). Ship as a link-out tile or not at all.

## Verified-live feeds worth adding (all HTTP 200, checked)

NWS alerts/obs (`api.weather.gov`, CORS `*`); USGS NWIS water; NOAA CO-OPS tides
(Battery 8518750); USGS quakes; MTA `camsys%2Fsubway-alerts.json`; NYC DOT link
speeds (Socrata `i4gi-tjb9`); NEXRAD radar tiles (mesonet.agron.iastate.edu);
NWS radar WMS. **No CORS, must go via backend:** ConEd outage map (undocumented,
fragile), ADS-B aircraft (`api.adsb.lol`, ODbL, ~1s).
Dead: DEP beach `8ndv-hxh2` → 404; harbor water `5uug-f49n` newest row **2006**;
`api.mta.info/GTFS.json` → 403. Do NOT use `collector-otp-prod.camsys-apps.com`
— it needs an apikey scraped from MTA's own site.

## Do-not-retry (measured, doesn't work / already correct)

- **Do not "optimize" these — measured fine:** panning/zoom 60fps with every layer
  on; picking + autoHighlight across 6,273 points costs the same as zero pickable
  layers; the 15s refresh runs <10ms with zero long tasks; no memory leak (heap
  plateaus ~25MB through 18 cycles with a live panel open); app JS/CSS size.
- **Vision Zero crash data (`h9gi-nx95`)** — newest row 2026-06-11. Not live.
- **Hourly subway ridership (`wujg-7c2s`)** — newest row 2024-12-31. Dead.
- **Density heatmap non-pickability** is deliberate and documented in code. Two
  separate lanes nearly "fixed" it.
- **511NY is not key-gated** — an invalid key returns a byte-identical 200, so
  gating would switch off a working layer.
- **Discs at every zoom** — tried, buries the basemap at city scale.

---

## Open contract requests from workers

- 511 incidents and elevator outages have **no history table**; persisting them
  needs a `contracts.py` DDL change (orchestrator-only) or they stay live-only.
- **k-suppression floor** (privacy): a `person=1` density sample on a quiet
  residential street at 03:00 is effectively individual observation. Proposal:
  store the row, but have `services/density.py` return counts below k as `<k`.
  Needs a `docs/privacy.md` update. **Accepted in principle — not yet built.**

## Current cycle checkpoint (rewrite each cycle)

**Goal:** the user's /goal "Drive nyc-live to finished product", phases 2–8 of
docs/upgrade-plan.md. The user is not to be asked anything; log decisions in
docs/upgrade-log.md.

- Phase 2: DONE, green at `76fd764`.
- Phase 3: DONE, green at `25d68a4`. Pushed `563d777`; PR #2 comment posted.
- Phase 4: interface committed at `4253e37`: store history writers plus the nyc-collect
  scaffold.
  In flight (sonnet; briefs reuse scratchpad/briefs/common.md):
  - collect-A: events.py, tables.py, runner.py, retention.py and cli.py, with
    tests/collect/test_{events,tables,runner,retention,cli}.py.
  - collect-B: backfill.py, with tests/collect/test_backfill*.py and
    tests/fixtures/collect/.
- Next at the join:
  1. Commit per lane.
  2. Run a live backfill of 10 weeks into data/nyc_live.duckdb.
  3. Start `nyc-collect run --duration 90m --interval 5m` in the background.
  4. Answer 3 historical questions from the warehouse alone, with sample counts:
     - 311 per borough per day (history_query)
     - the latest crash day vs its weekday baseline (is_it_unusual collisions.crashes)
     - Citi Bike and alerts over the collection run (history_query hourly)
  5. Run the full gate, log it, push, and post on PR #2.
- Phase 7 backlog: after a wheel zoom ALL marker layers vanish (subway, cameras, alerts, bikes) until a pan; reproduced 20:54Z 2026-12-17 with 4 wheel steps at viewport centre (Playwright). Also: subway layer caps at 800 of 4,189 (page limit).
- Phase 8 backlog: README and docs/mcp.md still describe 15 tools.

## Checkpoint 2026-12-17 22:40Z (before compaction)
- Phase 4 green, logged (b50ff29). Phase 7 lanes all merged + integrated (606c283); dash 232/232; demo snapshot re-recorded with history.
- Phase 5 in flight: webcams.nyctmc.org now reachable; `nyc-vision once --cameras 10` OK (10/10, 60 samples, 4.2s). Weights at data/models/yolo11n.pt (gitignored).
- Vision run started 22:40Z: 60 cameras, interval 60s, timeout 110 min, DB data/runs/vision-2026-12-17.duckdb, log scratchpad/vision-run.log. After: `nyc-vision --db ... report` for frame-failure rate; chart.
- Phase 5 code next (inline): compute.py `_density` -> add NTA rollups (generalize `_assign_boroughs` to kind NTA; BoundaryKind.NTA exists; MetricSample.nta field; density metrics scopes ("camera","nta")); `_feeds_for` density -> {BOUNDARIES}. Confidence from sample_count in density_now/density_history/crowd_level. docs/vision.md: 24h runbook + measured under-2h numbers.
- Then Phase 6, Phase 7 gate, Phase 8. Upgrade-log needs Phase 7 lane decisions entry (no train motion: data lacks previous stop; alerts badge = disrupted now; ?tab= query; Shift+digit tabs).

## Final checkpoint 2026-12-18 00:35Z
- All phases closed. Clean gate green (1b724ec/53d0a49): check 1339 passed; smoke 19 OK/3 SKIP; test-live 68 passed.
- Done-when stranger test passed (docs/evidence/). PR #2 title/body updated with per-phase summary + blocked list; comment posted.
- Blocked (documented): 24 h vision gate (no persistent machine), MTA bus key not visible, 511NY key-gated, Docker unbuilt, not on PyPI.
- PR #2 safety-net check-in re-armed (send_later, hourly).
