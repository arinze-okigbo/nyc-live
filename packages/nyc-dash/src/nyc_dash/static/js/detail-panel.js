/*
 * The click-detail panel: one persistent panel, reused by every clickable layer
 * (subway, 311, Citi Bike, DOT cameras, restaurant inspections, buses) instead of six
 * bespoke UIs. `openDetailPanel` owns the panel's DOM; each layer's `*Detail` function
 * only supplies a title, a function that fills in the body, and an `identity` (the feed
 * key + the specific record shown) so the panel can find that same record again on a
 * later refresh. The body-builder may return either a bare cleanup function (clearing a
 * setInterval, cancelling a fetch -- runs when the panel is closed or replaced) or, for
 * builders with an async subsection worth preserving across a refresh (cameraDetail's
 * live image/density chart, subwayDetail's stop list), the richer `{ cleanup, update }`
 * shape: `update(freshRecord)` re-renders just the summary fields without touching that
 * subsection. See applyBuildResult()/refreshOpenDetailPanel() below.
 *
 * refreshOpenDetailPanel(feedKey, envelope) is called by data-sync.js's applyEnvelope on
 * every feed refresh (poll or SSE) so an open panel never goes stale between clicks --
 * this is the fix for the "ETA/next-stop frozen forever" bug: previously a panel's body
 * was built exactly once, at click time, and never touched again even though the
 * underlying feed kept refreshing every REFRESH_S.
 *
 * Depends on: utils.js (el, escapeHtml, hhmmss), icons.js (icon), map-layers.js
 * (busRouteLabel). Nothing here reads state.js any more: every panel renders from the
 * record it was handed (and the fresh one refreshOpenDetailPanel finds by identity),
 * never by re-scanning a whole feed's records.
 */

// Kept in sync with the CSS transition-duration on .detail-panel below (detail-panel.css).
const DETAIL_PANEL_TRANSITION_MS = 180;

let panelCleanup = null;
// Set alongside panelCleanup when the open panel's body-builder returns the richer
// `{ cleanup, update }` shape instead of a bare cleanup function -- see
// applyBuildResult() and refreshOpenDetailPanel() below. null means "this panel has no
// lightweight update path", which makes refreshOpenDetailPanel fall back to a full
// body rebuild (still cheap for panels with no async subsections of their own).
let panelUpdate = null;
// The close animation's pending "actually hide it now" timeout. Tracked so a second
// open/close arriving before the first close's transition finishes cancels the stale
// timer instead of letting it hide a panel that was just reopened.
let panelCloseTimer = null;
// Whatever had focus right before the panel opened -- a clicked search-result <li>
// (search.js), or document.body if the trigger was a mouse-only deck.gl marker click
// (deck.gl markers are canvas-drawn, not real focusable DOM nodes). closeDetailPanel
// restores focus here so keyboard/screen-reader users don't lose their place.
let panelTriggerElement = null;
// One-shot fallback restoration target, for callers whose real trigger element won't
// survive until the panel closes (search.js's result <li>s are torn down by
// clearSearch() right after selection, so restoring to the <li> itself is impossible
// once that runs). A caller sets this global immediately before invoking a builder --
// the same "drive cross-file behavior through a shared global" idiom search.js already
// uses for highlightedBusRoute -- and openDetailPanel consumes (and clears) it on the
// very next open. closeDetailPanel falls back to it only if the primary trigger is no
// longer in the DOM.
let panelFocusFallback = null;
let panelTriggerFallback = null;
// Guards against attaching the Tab-trap keydown listener more than once: the panel
// element itself is created once in index.html and reused (only its innerHTML and
// hidden/is-open state change across opens), so the listener only needs attaching once.
let panelTrapAttached = false;

// Live-refresh bookkeeping (the "don't leave an open panel frozen" fix): which feed the
// currently-open panel belongs to, the real-world record it's currently showing, and the
// body-builder that produced it, so refreshOpenDetailPanel() can find the record's fresh
// version in the next envelope and re-render without tearing down/reopening the panel.
// feedKey uses the same strings as data-sync.js's applyEnvelope (FEEDS[].key /
// STREAM_KEYS), not DETAIL_BUILDERS' layer-id keys -- that's what refreshOpenDetailPanel
// is called with, and keeping both tables in that vocabulary avoids a second translation
// table for no benefit.
let openPanelFeedKey = null;
let openPanelRecord = null;
let openPanelBuildBody = null;
// Why the tracked record is not currently on screen, or null while it is. Only
// "gone" is a claim about the real world (the train finished its run, the bus went out
// of service), and it is only ever drawn from a fresh, complete envelope -- see
// envelopeIsConclusive(). "error" (the feed is down, or the dashboard API is
// unreachable) and "partial" (the envelope is stale, or truncated/filtered so the record
// may simply be on a page we did not receive) say what we actually know: nothing. None
// of the three latches. openPanelRecord keeps the last-seen record's identity through
// all of them, so the panel re-renders the moment the record shows up again.
let openPanelMissing = null;

// One identity field per feed, stable enough to re-find the same real-world entity
// across polls -- matches the record types in contracts.py exactly (SubwayArrival.trip_id,
// ServiceRequest.unique_key, BikeStation.station_id, Camera.id, RestaurantInspection.camis,
// BusVehicle.vehicle_id).
const DETAIL_IDENTITY = {
  subway_arrivals: (r) => r.trip_id,
  nyc_311: (r) => r.unique_key,
  citibike: (r) => r.station_id,
  dot_cameras: (r) => r.id,
  dohmh_inspections: (r) => r.camis,
  mta_bus: (r) => r.vehicle_id,
  ny511_events: (r) => r.id,
  mta_elevator_outages: (r) => r.equipment_id,
  // Air quality has no upstream id: a reading IS its Open-Meteo grid cell, and the
  // adapter already dedupes to one record per cell, so the coordinate is the identity.
  air_quality: (r) => `${r.lat},${r.lon}`,
};

// Shown in place of the panel body when the tracked record has genuinely dropped out of
// the feed, instead of leaving the last-known (now-stale) render up forever.
const RECORD_GONE_MESSAGES = {
  subway_arrivals: "This train is no longer being tracked (it may have completed its run).",
  mta_bus: "This bus is no longer being tracked (it may have gone out of service).",
  citibike: "This station is no longer reporting to the Citi Bike feed.",
  dot_cameras: "This camera is no longer in the live feed.",
  dohmh_inspections: "This restaurant is no longer in the live feed.",
  nyc_311: "This 311 request is no longer in the live feed.",
  ny511_events: "This incident has cleared -- 511NY is no longer reporting it.",
  mta_elevator_outages: "This outage is over -- MTA is no longer reporting it.",
  air_quality: "This grid cell is no longer being reported.",
};

// Shown instead when the record is absent but the envelope cannot tell us whether it is
// gone: a stale or truncated envelope may just not include it this cycle. Never phrased
// as a claim that the entity disappeared.
const RECORD_PARTIAL_MESSAGE =
  "Not in the current feed page. The feed returned only part of its data this cycle " +
  "(stale or truncated), so this item may still exist. It will reappear here if it " +
  "shows up again.";

// An errored envelope carries no records at all, so it says nothing about this item.
function recordUnavailableMessage(envelope) {
  const detail = envelope && envelope.error && envelope.error.message;
  const base = "This feed is unavailable right now, so this item's current state is unknown";
  return `${detail ? `${base} (${detail}).` : `${base}.`} It will refresh here when the feed recovers.`;
}

// Absence from an envelope proves absence from the feed only when the envelope is the
// whole, current snapshot: status "fresh" (not "stale" last-good data, not "error"
// with an empty record list), not truncated by a limit, and not narrowed by a geo
// filter (total_before_filter, when present, must equal what we received). Anything
// else is a partial view and absence from it means nothing.
function envelopeIsConclusive(envelope) {
  if (!envelope || envelope.status !== "fresh") return false;
  if (envelope.truncated) return false;
  const total = envelope.total_before_filter;
  if (total != null && Array.isArray(envelope.records) && total !== envelope.records.length) {
    return false;
  }
  return true;
}

// Every identity field above is now 1:1 with a record, including dohmh_inspections'
// camis: NYC publishes one row per violation per visit, but the adapter collapses that
// to one record per restaurant (contracts.py RestaurantInspection). The tie-break below
// is kept as cheap insurance -- it is the only thing standing between a duplicate
// identity (a feed regression, a stale cached envelope) and an arbitrary pick, and it
// costs nothing on the single-candidate path every feed actually takes today.
function findMatchingRecord(idFn, records, currentRecord) {
  const targetId = idFn(currentRecord);
  if (targetId == null) return null;
  const candidates = records.filter((r) => idFn(r) === targetId);
  if (!candidates.length) return null;
  if (candidates.length === 1) return candidates[0];
  return candidates.reduce((best, r) => {
    const bestTime = best.inspection_date ? Date.parse(best.inspection_date) : -Infinity;
    const time = r.inspection_date ? Date.parse(r.inspection_date) : -Infinity;
    return time > bestTime ? r : best;
  });
}

// Normalizes what a body-builder returned into panelCleanup/panelUpdate. Builders that
// predate the refresh feature (or have nothing to preserve across a refresh) return a
// bare cleanup function, same as always; builders with an async subsection worth
// preserving (cameraDetail, subwayDetail) return `{ cleanup, update }` instead.
function applyBuildResult(result) {
  if (typeof result === "function") {
    panelCleanup = result;
    panelUpdate = null;
  } else if (result && typeof result === "object") {
    panelCleanup = typeof result.cleanup === "function" ? result.cleanup : null;
    panelUpdate = typeof result.update === "function" ? result.update : null;
  } else {
    panelCleanup = null;
    panelUpdate = null;
  }
}

// Called by data-sync.js's applyEnvelope every time a feed refreshes (poll or SSE),
// once per feed, regardless of whether a panel is open. A no-op unless the open panel
// actually belongs to `feedKey`. Finds the tracked record's fresh version by identity;
// if it's present, re-renders (via the builder's own lightweight `update`, or a full
// body rebuild if it has none or if a missing-state message replaced the body). If it
// is absent, says why honestly: "gone" only from a conclusive envelope, otherwise
// "feed unavailable" / "not in current page". Nothing latches: the tracked identity
// survives every missing state so the panel recovers when the record returns.
function refreshOpenDetailPanel(feedKey, envelope) {
  // A `?sel=` link waits for its feed's first envelope (restorePendingSelection below);
  // this is the one hook every feed refresh already passes through.
  if (pendingSelection && pendingSelection.feedKey === feedKey) {
    restorePendingSelection(envelope);
    return;
  }
  if (!openPanelFeedKey || openPanelFeedKey !== feedKey) return;
  renderProvenance(feedKey, envelope);
  const idFn = DETAIL_IDENTITY[feedKey];
  if (!idFn || !openPanelRecord || !envelope) return;
  const records = Array.isArray(envelope.records) ? envelope.records : [];
  const match =
    envelope.status === "error" ? null : findMatchingRecord(idFn, records, openPanelRecord);
  if (!match) {
    let reason = "partial";
    if (envelope.status === "error") reason = "error";
    else if (envelopeIsConclusive(envelope)) reason = "gone";
    showRecordMissingState(feedKey, reason, envelope);
    return;
  }
  const wasMissing = openPanelMissing !== null;
  openPanelMissing = null;
  openPanelRecord = match;
  if (panelUpdate && !wasMissing) {
    panelUpdate(match);
    return;
  }
  if (!openPanelBuildBody) return;
  const body = el("detail-panel-body");
  if (!body) return;
  delete body.dataset.missingMessage;
  delete body.dataset.missingReason;
  // Full rebuild path (builders with no async subsections to protect, and recovery from
  // a missing state, whose message replaced the body and tore down its subsections):
  // preserve scroll position across the innerHTML replacement so a mid-scroll reader
  // (e.g. the inspection violation list) doesn't get yanked back to the top every poll.
  // Recovering from a missing state starts at the top: the message it replaces has no
  // meaningful scroll position to carry over.
  const scrollTop = body.scrollTop;
  if (panelCleanup) {
    panelCleanup();
    panelCleanup = null;
  }
  applyBuildResult(openPanelBuildBody(body, match));
  body.scrollTop = wasMissing ? 0 : scrollTop;
}

// Accessibility: a missing-state transition is the one live-refresh change in this file
// that genuinely needs an announcement. The panel already carries role="dialog"/
// aria-modal="true" (openDetailPanel), so a screen-reader user knows they're inside a
// modal, but nothing tells them its content just changed out from under them -- a
// sighted user simply notices the visual swap. It is announced only when what the panel
// says changes (the dataset check below gates the DOM write), unlike the routine ~15s
// summary-field refresh in cameraDetail/subwayDetail's `update()` (panelUpdate), which
// is deliberately left without any live-region treatment: making an ETA tick "polite"
// would have a screen reader narrate every poll cycle.
function showRecordMissingState(feedKey, reason, envelope) {
  const body = el("detail-panel-body");
  const message =
    reason === "gone"
      ? RECORD_GONE_MESSAGES[feedKey] || "This item is no longer being tracked."
      : reason === "error"
        ? recordUnavailableMessage(envelope)
        : RECORD_PARTIAL_MESSAGE;
  openPanelMissing = reason;
  if (body && body.dataset.missingMessage === message) return;
  if (panelCleanup) {
    panelCleanup();
    panelCleanup = null;
  }
  panelUpdate = null;
  if (body) {
    body.innerHTML = emptyStateHtml(icon("alert"), message, { live: true });
    body.dataset.missingMessage = message;
    body.dataset.missingReason = reason;
  }
}

// "Focusable" for trap purposes: only elements that are actually visible and reachable
// by Tab right now. getClientRects().length > 0 excludes anything display:none (e.g. a
// hidden camera-error placeholder), which offsetParent-based checks can miss in edge
// cases (position:fixed ancestors).
const PANEL_FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function panelFocusableElements(panel) {
  return Array.from(panel.querySelectorAll(PANEL_FOCUSABLE_SELECTOR)).filter(
    (node) => node.getClientRects().length > 0
  );
}

// The drawer is a labelled, NON-modal region (role="region", aria-labelledby the title):
// the map and sidebar stay usable while it is open (click another marker, toggle a
// layer, search), so it must not trap focus or hide the rest of the page from assistive
// tech the way an aria-modal dialog does. Tab simply continues past its last control.
// Escape closes it from anywhere (app.js) and focus goes back to whatever opened it, or
// to the map if a canvas click opened it. Shift+Tab from the close button stays put on
// the first control rather than leaving the drawer backwards into the map canvas, which
// on a phone is behind the drawer and gives no visible focus.
function keepFocusAtPanelStart(ev) {
  if (ev.key !== "Tab" || !ev.shiftKey) return;
  const panel = el("detail-panel");
  if (panel.hidden) return;
  const focusable = panelFocusableElements(panel);
  if (focusable.length && document.activeElement === focusable[0]) ev.preventDefault();
}

function ensurePanelFocusTrapAttached(panel) {
  if (panelTrapAttached) return;
  panel.addEventListener("keydown", keepFocusAtPanelStart);
  panelTrapAttached = true;
}

// Where focus goes on close when the opener was not a focusable control (a deck.gl
// marker is drawn on a canvas, so document.activeElement was <body>): the map canvas,
// which MapLibre makes keyboard-focusable, so the person is back on the map they clicked.
function mapFocusTarget() {
  return document.querySelector("#map canvas.maplibregl-canvas");
}

function prefersReducedMotion() {
  return (
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches
  );
}

// `restoreFocus: false` is for the internal call at the top of openDetailPanel, which
// closes a panel that's about to be immediately replaced by another one -- there's
// nothing to "restore" to since focus is about to move into the new panel's close
// button anyway. Every real close (Escape, the × button) uses the default of true.
function closeDetailPanel({ restoreFocus = true } = {}) {
  if (panelCleanup) {
    panelCleanup();
    panelCleanup = null;
  }
  panelUpdate = null;
  openPanelFeedKey = null;
  openPanelRecord = null;
  openPanelBuildBody = null;
  openPanelMissing = null;
  if (panelCloseTimer) {
    clearTimeout(panelCloseTimer);
    panelCloseTimer = null;
  }
  const panel = el("detail-panel");
  const trigger = panelTriggerElement;
  const fallback = panelTriggerFallback;
  panelTriggerElement = null;
  panelTriggerFallback = null;
  const isUsable = (node) =>
    node &&
    node.isConnected &&
    typeof node.focus === "function" &&
    node !== document.body &&
    node !== document.documentElement;
  const restoreFocusIfRequested = () => {
    if (!restoreFocus) return;
    // Prefer the real trigger; fall back to whatever panelFocusFallback supplied (e.g.
    // search.js's #search-input) if the trigger has since been removed from the DOM.
    // Focusing a detached node throws in some browsers, and even where it doesn't,
    // there is nothing sensible to restore to -- this is a deliberate no-op rather
    // than forcing focus onto document.body when neither is usable.
    const map = mapFocusTarget();
    const target = isUsable(trigger) ? trigger : isUsable(fallback) ? fallback : isUsable(map) ? map : null;
    if (target) target.focus({ preventScroll: true });
  };
  if (restoreFocus) {
    // A real close (Escape, the x): the selection is gone from the shareable URL and
    // its ring from the map.
    if (typeof writeUrlState === "function") writeUrlState();
    if (typeof renderLayers === "function") renderLayers();
    if (typeof padMapForDrawer === "function") padMapForDrawer(false);
  }
  if (panel.hidden) {
    restoreFocusIfRequested();
    return;
  }
  if (prefersReducedMotion()) {
    panel.hidden = true;
    panel.innerHTML = "";
    restoreFocusIfRequested();
    return;
  }
  panel.classList.remove("is-open");
  panelCloseTimer = setTimeout(() => {
    panel.hidden = true;
    panel.innerHTML = "";
    panelCloseTimer = null;
  }, DETAIL_PANEL_TRANSITION_MS);
  restoreFocusIfRequested();
}

// `identity`, when supplied, is `{ feedKey, record }`: feedKey is the data-sync.js feed
// key this record belongs to (e.g. "subway_arrivals"), record is the specific record
// being shown. Together they let refreshOpenDetailPanel() find this same real-world
// entity again in a later envelope and re-render in place. Callers with nothing
// meaningful to track (there are none left -- every DETAIL_BUILDERS entry supplies one)
// may omit it, which simply disables live-refresh for that panel.
function openDetailPanel(title, buildBody, iconKey, identity) {
  closeDetailPanel({ restoreFocus: false }); // clears any previous camera refresh / in-flight fetch
  if (panelCloseTimer) {
    // The call above just scheduled a deferred hide+clear because a previous panel was
    // open (see closeDetailPanel). We're about to overwrite that panel's content
    // synchronously below, so that deferred timer must not be allowed to fire later
    // and wipe out what we're opening now.
    clearTimeout(panelCloseTimer);
    panelCloseTimer = null;
  }
  // Captured after the closeDetailPanel() call above (which never moves focus itself)
  // so this reflects whatever the user was actually interacting with when they
  // triggered *this* open, not a stale reference left over from a previous panel.
  panelTriggerElement = document.activeElement;
  panelTriggerFallback = panelFocusFallback;
  panelFocusFallback = null;
  const panel = el("detail-panel");
  ensurePanelFocusTrapAttached(panel);
  panel.hidden = false;
  panel.classList.remove("is-open");
  // A labelled region, not a modal dialog: see keepFocusAtPanelStart above.
  panel.setAttribute("role", "region");
  panel.removeAttribute("aria-modal");
  panel.setAttribute("aria-labelledby", "detail-panel-title");
  panel.innerHTML = `
    <div class="detail-panel-head">
      ${iconKey ? icon(iconKey) : ""}
      <h2 class="detail-panel-title" id="detail-panel-title">${title}</h2>
      <button type="button" class="detail-panel-close" id="detail-panel-close" aria-label="Close details (Esc)" title="Close (Esc)">×</button>
    </div>
    <div class="detail-panel-body" id="detail-panel-body"></div>
    <footer class="detail-provenance" id="detail-panel-provenance" aria-label="Where this data comes from"></footer>`;
  const closeBtn = el("detail-panel-close");
  closeBtn.addEventListener("click", () => closeDetailPanel());
  openPanelBuildBody = buildBody;
  openPanelFeedKey = identity ? identity.feedKey : null;
  openPanelRecord = identity ? identity.record : null;
  openPanelMissing = null;
  applyBuildResult(buildBody(el("detail-panel-body"), openPanelRecord));
  if (openPanelFeedKey) {
    const entry = typeof state !== "undefined" && state.get ? state.get(openPanelFeedKey) : null;
    renderProvenance(openPanelFeedKey, entry ? entry.envelope : null);
  }
  if (typeof writeUrlState === "function") writeUrlState();
  if (typeof renderLayers === "function") renderLayers(); // the selection ring
  if (typeof padMapForDrawer === "function") padMapForDrawer(true, openPanelRecord);
  // Move focus into the panel so keyboard users land somewhere useful, and so
  // Escape-to-close (wired in app.js) works immediately without an extra Tab.
  closeBtn.focus({ preventScroll: true });
  if (prefersReducedMotion()) {
    panel.classList.add("is-open");
    return;
  }
  // Two rAFs: the first lets the freshly-set `hidden = false` / class-less state
  // paint, the second then adds `is-open` so the CSS transition actually animates
  // from the closed state instead of jumping straight to open.
  requestAnimationFrame(() => requestAnimationFrame(() => panel.classList.add("is-open")));
}

function fieldsHtml(pairs) {
  return `<dl class="detail-fields">${pairs
    .map(([label, value]) => `<dt>${escapeHtml(label)}</dt><dd>${value}</dd>`)
    .join("")}</dl>`;
}

// Shared muted-box treatment for "nothing to show" / "this failed" states across every
// detail builder, so a dead feed or an exhausted trip reads as an intentional message
// rather than a rendering bug.
//
// `live` (default false, matching every existing call site's behavior exactly) opts a
// single instance into being announced to screen readers the moment it's inserted:
// `role="status"`/`aria-live="polite"` on a *freshly-created* node is picked up by
// modern browser/AT combinations without needing a pre-existing live region in the DOM
// (the same pattern toast/alert widgets use) -- so this works even when, unlike
// #camera-density-history / #subway-stop-list below, there's no already-open wrapper
// to hang the attribute on ahead of time. Only showRecordMissingState opts in: that's a
// significant "this item is gone / unavailable" transition, not a routine refresh,
// and every other current caller (a static empty state at open time, or content already
// inside an aria-live wrapper of its own) would get nothing but duplicate/unwanted
// announcements from turning this on by default.
function emptyStateHtml(icon, message, { live = false } = {}) {
  const liveAttrs = live ? ' role="status" aria-live="polite"' : "";
  return `<div class="detail-empty-state"${liveAttrs}>
    <span class="detail-empty-icon" aria-hidden="true">${icon}</span>
    <p>${escapeHtml(message)}</p>
  </div>`;
}

const SUBWAY_SKELETON_ROWS = 5;

// A handful of shimmering placeholder rows, previewing the shape of the stop list
// that's about to load, instead of a bare "loading…" string.
function subwaySkeletonHtml() {
  const row = '<li class="skeleton-row"><span class="skeleton-chip"></span><span class="skeleton-chip skeleton-chip-narrow"></span></li>';
  return `<ul class="detail-stop-list detail-skeleton-list">${row.repeat(SUBWAY_SKELETON_ROWS)}</ul>`;
}

const CAMERA_REFRESH_MS = 3000;
const CAMERA_DENSITY_WINDOW_S = 3600;
const DENSITY_CHART_WIDTH = 280;
const DENSITY_CHART_HEIGHT = 56;
const DENSITY_CHART_PADDING = 4;

// One-shot fetch of an hour of aggregated person/vehicle counts for a single camera.
// No polling: the chart reflects "the last hour as of when you opened this panel".
function fetchCameraDensityHistory(cameraId, windowS) {
  const url = `/api/camera_density_history?camera_id=${encodeURIComponent(cameraId)}&window_s=${windowS}`;
  return fetch(url, { headers: { accept: "application/json" } }).then((r) => r.json());
}

// Hand-rolled sparkline: two <polyline>s (person, vehicle) plotted on a shared y-scale
// against window_start order. No charting library -- this project doesn't have one and
// isn't adding one for a single small trend line.
function densityHistoryHtml(records) {
  const w = DENSITY_CHART_WIDTH;
  const h = DENSITY_CHART_HEIGHT;
  const pad = DENSITY_CHART_PADDING;
  const maxValue = Math.max(1, ...records.map((r) => Math.max(r.person_mean, r.vehicle_mean)));
  const toPoints = (key) =>
    records
      .map((r, i) => {
        const x = records.length > 1 ? pad + (i / (records.length - 1)) * (w - pad * 2) : w / 2;
        const y = h - pad - (r[key] / maxValue) * (h - pad * 2);
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
  return `<div class="density-chart-wrap">
    <svg class="density-chart" viewBox="0 0 ${w} ${h}" role="img"
         aria-label="Person and vehicle counts over the last hour">
      <polyline points="${toPoints("vehicle_mean")}" fill="none" stroke="var(--stale)"
                stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round"/>
      <polyline points="${toPoints("person_mean")}" fill="none" stroke="var(--text)"
                stroke-width="1.5" stroke-linejoin="round" stroke-linecap="round"/>
    </svg>
    <div class="density-chart-legend">
      <span class="density-legend-item"><span class="density-legend-swatch density-legend-person"></span>person</span>
      <span class="density-legend-item"><span class="density-legend-swatch density-legend-vehicle"></span>vehicle</span>
    </div>
  </div>`;
}

// The summary strip at the top of cameraDetail's panel -- the only part that needs to
// change on a refresh (is_online / roadway / direction / area can all shift feed to
// feed). Kept as its own function so both the initial build and the lightweight
// `update()` below render it identically.
function cameraSummaryFieldsHtml(camera) {
  return fieldsHtml([
    ["Status", camera.is_online ? "online" : "offline"],
    ["Roadway", escapeHtml(camera.roadway || "—")],
    ["Direction", escapeHtml(camera.direction || "—")],
    ["Area", escapeHtml(camera.area || "—")],
  ]);
}

function cameraDetail(camera) {
  openDetailPanel(
    escapeHtml(camera.name),
    (body, initialCamera) => {
      body.innerHTML =
        `<div id="camera-summary-fields">${cameraSummaryFieldsHtml(initialCamera)}</div>` +
        `<p class="detail-subhead">
           Live view
           <span class="live-badge" id="camera-live-badge" hidden>
             <span class="live-dot" aria-hidden="true"></span>LIVE
           </span>
         </p>
         <div class="camera-live">
           <img id="camera-live-img" alt="Live view of ${escapeHtml(camera.name)}" hidden />
           <div class="camera-live-error" id="camera-live-error" hidden>
             ${emptyStateHtml(icon("dot_cameras"), "Live image is unavailable right now.")}
           </div>
         </div>
         <p class="detail-subhead">${icon("chart")} Density (last hour)</p>
         <div id="camera-density-history" class="detail-loading" aria-busy="true" aria-live="polite">
           <span class="detail-sr-only">Loading density history…</span>
         </div>`;
      const img = body.querySelector("#camera-live-img");
      const errNode = body.querySelector("#camera-live-error");
      const liveBadge = body.querySelector("#camera-live-badge");
      img.onerror = () => {
        img.hidden = true;
        errNode.hidden = false;
        liveBadge.hidden = true;
      };
      const refresh = () => {
        img.hidden = false;
        errNode.hidden = true;
        liveBadge.hidden = false;
        img.src = `${camera.image_url}?_ts=${Date.now()}`;
      };
      // WCAG 2.2.2: the global "Pause updates" (updatesPaused, data-sync.js) also stops
      // this 3 s image refresh; resuming fetches a current frame, never a replay.
      const isPaused = () => typeof updatesPaused !== "undefined" && updatesPaused;
      let timer = null;
      const startTimer = () => {
        clearInterval(timer);
        timer = isPaused() || document.visibilityState === "hidden" ? null : setInterval(refresh, CAMERA_REFRESH_MS);
      };
      const showPausedBadge = () => {
        liveBadge.hidden = false;
        liveBadge.dataset.paused = "true";
        liveBadge.lastChild.textContent = "PAUSED";
      };
      const onPaused = () => {
        clearInterval(timer);
        timer = null;
        showPausedBadge();
      };
      const onResumed = () => {
        delete liveBadge.dataset.paused;
        liveBadge.lastChild.textContent = "LIVE";
        refresh();
        startTimer();
      };
      document.addEventListener("nyc:updates-paused", onPaused);
      document.addEventListener("nyc:updates-resumed", onResumed);
      refresh();
      startTimer();
      if (isPaused()) showPausedBadge();
      // Good-network-citizen behavior: nyctmc.org does not rate-limit this endpoint
      // itself, so a hidden background tab still polling every 3s is wasted load with
      // no one watching. Pause while hidden, refresh immediately on return so the image
      // isn't stale the moment the user looks back.
      const onVisibilityChange = () => {
        if (document.visibilityState === "hidden") {
          clearInterval(timer);
        } else if (!isPaused()) {
          refresh();
          startTimer();
        }
      };
      document.addEventListener("visibilitychange", onVisibilityChange);

      const chartNode = body.querySelector("#camera-density-history");
      let chartCancelled = false;
      fetchCameraDensityHistory(camera.id, CAMERA_DENSITY_WINDOW_S)
        .then((env) => {
          if (chartCancelled) return;
          chartNode.removeAttribute("aria-busy");
          if (env.status === "error" || !env.records.length) {
            const message =
              (env.error && env.error.message) || "No density data for this camera yet.";
            chartNode.innerHTML = emptyStateHtml(icon("chart"), message);
            return;
          }
          chartNode.innerHTML = densityHistoryHtml(env.records);
        })
        .catch((err) => {
          if (chartCancelled) return;
          chartNode.removeAttribute("aria-busy");
          chartNode.innerHTML = emptyStateHtml(
            icon("alert"),
            `Could not load density history: ${err.message}`
          );
        });

      return {
        cleanup: () => {
          chartCancelled = true;
          clearInterval(timer);
          document.removeEventListener("visibilitychange", onVisibilityChange);
          document.removeEventListener("nyc:updates-paused", onPaused);
          document.removeEventListener("nyc:updates-resumed", onResumed);
        },
        // Refresh path: only the summary strip is rebuilt. The live image poll and the
        // one-shot density-history fetch above are intentionally left running
        // untouched -- restarting them every ~15s poll cycle would re-flash the image
        // and the chart's loading skeleton for no reason, since neither depends on
        // anything in the fresh envelope beyond identity (already unchanged).
        update: (freshCamera) => {
          const fieldsNode = body.querySelector("#camera-summary-fields");
          if (fieldsNode) fieldsNode.innerHTML = cameraSummaryFieldsHtml(freshCamera);
        },
      };
    },
    "dot_cameras",
    { feedKey: "dot_cameras", record: camera }
  );
}

// hhmmss() (utils.js) renders time-of-day only, which is useless for an inspection: the
// feed's visits are days to weeks old, so the calendar date is the only part that
// carries information. Kept as its own helper for the "Inspected" field.
function inspectionDateLabel(iso) {
  if (!iso) return "unknown date";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString([], { timeZone: NYC_TIME_ZONE });
}

// The only critical_flag value that changes how a row should read. Measured against the
// live feed (500 records / 1,708 violations): "Critical" 948, "Not Critical" 747,
// "Not Applicable" 13. It is upstream free text, so anything else is passed through
// verbatim rather than being bucketed into a guess.
const CRITICAL_FLAG = "critical";

function isCriticalViolation(violation) {
  return String(violation.critical_flag || "").trim().toLowerCase() === CRITICAL_FLAG;
}

// "5 violations, 2 critical" -- the critical count is the part a reader actually acts
// on, so it goes in the heading rather than being left for them to tally off the list.
function violationCountLabel(violations) {
  const total = violations.length;
  const critical = violations.filter(isCriticalViolation).length;
  const noun = total === 1 ? "violation" : "violations";
  return critical ? `${total} ${noun}, ${critical} critical` : `${total} ${noun}`;
}

// Same list shell as the subway stop list (.detail-stop-list), so this reads as one
// consistent "detail list" pattern across layers. Server-side order is preserved as-is:
// the adapter already emits the graded inspection's violations first, then Critical
// before non-critical, then code ascending -- re-sorting here could only diverge from it.
function violationRowHtml(violation) {
  const critical = isCriticalViolation(violation);
  const code = violation.code ? `Code ${escapeHtml(violation.code)}` : "Uncoded";
  const flag = violation.critical_flag
    ? escapeHtml(violation.critical_flag)
    : "severity not stated";
  const marker = critical ? `${icon("alert", "inspection-critical-glyph")} ` : "";
  const description = escapeHtml(
    violation.description || "DOHMH published no description for this violation."
  );
  return `<li class="inspection-violation-row" data-critical="${critical}">
    <div class="inspection-history-row-head">
      <span>${code}</span>
      <span class="inspection-violation-flag">${marker}${flag}</span>
    </div>
    <p class="inspection-history-violation">${description}</p>
  </li>`;
}

// The claim this section is allowed to make. `violations` is every violation cited on
// the single visit shown above it -- NOT the restaurant's inspection history. Earlier
// visits are genuinely absent from this feed (the adapter collapses each restaurant to
// its most recent visit), so the section says so rather than letting one visit read as
// a complete record.
const INSPECTION_SCOPE_NOTE =
  "This feed carries each restaurant's most recent inspection only, not its earlier visits.";

function inspectionViolationsHtml(record) {
  // Defensive: an envelope cached before `violations` existed, or a partial record from
  // a degraded feed, must render the honest empty state rather than throw.
  const violations = Array.isArray(record.violations) ? record.violations : [];
  const count = violations.length ? ` (${violationCountLabel(violations)})` : "";
  // The warning glyph belongs to a visit that actually cited something; pairing it with
  // the clean-visit state below would put a ⚠️ directly above "no violations were cited".
  const headingIcon = violations.length ? icon("alert") : icon("dohmh_inspections");
  const heading = `<p class="detail-subhead">${headingIcon} Violations cited on this inspection${count}</p>`;
  const note = `<p class="detail-subhead detail-subhead-note">${escapeHtml(INSPECTION_SCOPE_NOTE)}</p>`;
  // An empty list is a real result -- a visit where DOHMH cited nothing -- not missing
  // data, so it gets an affirmative message. Deliberately left at emptyStateHtml's
  // default (not opted into its live-region flag): this is static content rendered at
  // open time and re-rendered unchanged on every poll, so announcing it would be
  // repetitive noise. See emptyStateHtml's own note on the one caller that opts in.
  const listOrEmpty = violations.length
    ? `<ul class="detail-stop-list inspection-history-list inspection-violation-list">${violations
        .map(violationRowHtml)
        .join("")}</ul>`
    : emptyStateHtml(icon("check"), "No violations were cited on this inspection.");
  return heading + listOrEmpty + note;
}

const VIOLATION_LIST_SELECTOR = ".inspection-violation-list";

// refreshOpenDetailPanel preserves the panel *body*'s scroll across a full rebuild, but
// this builder's body never scrolls: the violation list is the scroll container
// (.detail-stop-list caps it at 220px, and the feed's largest visit -- 14 violations --
// overflows that by ~1,280px, measured live). So the rebuild has to carry the list's own
// scroll position, or a reader partway down it gets yanked to the top on every poll.
// `body` still holds the previous render when the builder is re-invoked, which is what
// makes reading the outgoing value here possible.
function violationListScrollTop(body) {
  const list = body.querySelector(VIOLATION_LIST_SELECTOR);
  return list ? list.scrollTop : 0;
}

// This is a plain full-body rebuild on refresh (no async subsection to protect, see
// refreshOpenDetailPanel's fallback path), so `body`/`r` here can be either the initial
// open-time record or a fresh one found by identity (camis) in a later envelope.
function inspectionDetail(record) {
  openDetailPanel(
    escapeHtml(record.dba || "Unnamed restaurant"),
    (body, r) => {
      const listScrollTop = violationListScrollTop(body);
      body.innerHTML =
        fieldsHtml([
          ["Cuisine", escapeHtml(r.cuisine || "—")],
          ["Grade", escapeHtml(r.grade || "ungraded")],
          ["Score", r.score != null ? r.score : "—"],
          ["Inspected", r.inspection_date ? inspectionDateLabel(r.inspection_date) : "—"],
          // DOHMH's `action`: the visit's outcome, and the only place "Establishment
          // Closed by DOHMH" surfaces at all. Took the slot of the old single-violation
          // row, which is now just violations[0] repeated verbatim by the section below.
          ["Result", escapeHtml(r.action || "—")],
        ]) + inspectionViolationsHtml(r);
      const list = body.querySelector(VIOLATION_LIST_SELECTOR);
      if (list) list.scrollTop = listScrollTop;
    },
    "dohmh_inspections",
    { feedKey: "dohmh_inspections", record }
  );
}

function service311Detail(record) {
  openDetailPanel(
    escapeHtml(record.complaint_type || "311 request"),
    (body, r) => {
      body.innerHTML = fieldsHtml([
        ["Descriptor", escapeHtml(r.descriptor || "—")],
        ["Agency", escapeHtml(r.agency || "—")],
        ["Status", escapeHtml(r.status || "—")],
        ["Borough", escapeHtml(r.borough || "—")],
        ["Address", escapeHtml(r.incident_address || "—")],
        ["Opened", r.created_at ? `${agoLabel(r.created_at)} · ${whenLabel(r.created_at)}` : "—"],
      ]);
    },
    "nyc_311",
    { feedKey: "nyc_311", record }
  );
}

function bikeDetail(record) {
  openDetailPanel(
    escapeHtml(record.name),
    (body, r) => {
      const bikes =
        r.ebikes_available != null
          ? `${r.bikes_available} (${r.ebikes_available} e-bikes)`
          : `${r.bikes_available}`;
      body.innerHTML = fieldsHtml([
        ["Bikes", bikes],
        ["Docks", r.docks_available],
        ["Capacity", r.capacity != null ? r.capacity : "—"],
        ["Renting", r.is_renting ? "yes" : "no"],
        ["Returning", r.is_returning ? "yes" : "no"],
        ["Last reported", r.last_reported ? `${agoLabel(r.last_reported)} · ${clockLabel(r.last_reported)}` : "—"],
      ]);
    },
    "citibike",
    { feedKey: "citibike", record }
  );
}

// Raw trip data (the full stop_times list per trip) is fetched lazily on first click and
// cached, but NOT for the page's lifetime: the realtime feed adds trips and moves stop
// times every cycle, so a map frozen at first fetch misses later trips ("no longer
// available" for a train that is plainly running) and shows stale times for the rest.
// The cache lives until the envelope's own stale_after (floored a few seconds out so a
// stale/skewed timestamp can't cause a refetch storm), and is also rebuilt early when a
// clicked trip is missing from a map that is at least SUBWAY_TRIPS_MIN_AGE_MS old. Each
// rebuild replaces the map wholesale (it never grows), all callers share one in-flight
// request, and a failure -- including an errored envelope -- is never cached. The static
// stop names (loadSubwayStops below) really are fixed for a page load.
const SUBWAY_TRIPS_URL = "/api/mta_subway?limit=5000"; // live feed carries ~740 trips
const SUBWAY_TRIPS_MIN_AGE_MS = 5000;
let subwayTripsCache = null; // { byTripId, fetchedAtMs, staleAtMs, conclusive }
let subwayTripsInFlight = null;
let subwayStopsCache = null;

function fetchSubwayTrips() {
  if (!subwayTripsInFlight) {
    subwayTripsInFlight = fetch(SUBWAY_TRIPS_URL, { headers: { accept: "application/json" } })
      .then(async (r) => {
        const env = await r.json();
        if (!r.ok) throw new Error(env.detail || `HTTP ${r.status}`);
        if (!env || env.status === "error") {
          throw new Error((env && env.error && env.error.message) || "trip feed unavailable");
        }
        const now = Date.now();
        const staleAfter = env.stale_after ? Date.parse(env.stale_after) : NaN;
        const byTripId = new Map();
        for (const trip of env.records || []) byTripId.set(trip.trip_id, trip);
        subwayTripsCache = {
          byTripId,
          fetchedAtMs: now,
          staleAtMs: Math.max(Number.isFinite(staleAfter) ? staleAfter : 0, now + SUBWAY_TRIPS_MIN_AGE_MS),
          // Same rule as the panel itself: only a fresh, complete envelope lets a miss
          // mean "this trip is gone" rather than "not in what we received".
          conclusive: envelopeIsConclusive(env),
        };
        return subwayTripsCache;
      })
      .finally(() => {
        subwayTripsInFlight = null;
      });
  }
  return subwayTripsInFlight;
}

// Resolves { trip, conclusive } for one trip_id: trip is null when absent, and
// `conclusive` says whether that absence means anything. Rejects when the trip feed
// (or the dashboard API) is unavailable.
async function loadSubwayTrip(tripId) {
  let cache = subwayTripsCache;
  const now = Date.now();
  if (!cache || now >= cache.staleAtMs) {
    cache = await fetchSubwayTrips();
  } else if (!cache.byTripId.has(tripId) && now - cache.fetchedAtMs >= SUBWAY_TRIPS_MIN_AGE_MS) {
    cache = await fetchSubwayTrips();
  }
  return { trip: cache.byTripId.get(tripId) || null, conclusive: cache.conclusive };
}

function subwayTripsCacheIsStale() {
  return !subwayTripsCache || Date.now() >= subwayTripsCache.staleAtMs;
}

function loadSubwayStops() {
  if (!subwayStopsCache) {
    subwayStopsCache = fetch("/api/mta_subway_stops?limit=1500", {
      headers: { accept: "application/json" },
    })
      .then((r) => r.json())
      .then((env) => {
        const byStopId = new Map();
        for (const stop of env.records || []) byStopId.set(stop.stop_id, stop);
        return byStopId;
      })
      .catch((err) => {
        subwayStopsCache = null;
        throw err;
      });
  }
  return subwayStopsCache;
}

// -- Readable times ---------------------------------------------------------------
//
// Riders read "in 4 min" and "9:20 PM", not "9:20:37 PM" or a raw ETA in seconds.
// Every time here is computed from the record's own timestamps against the clock now.

/** "9:20 PM" in New York time (no seconds). Every clock on this page is NYC time,
 * whatever the reader's own time zone: these are times of events in the city. */
function clockLabel(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return escapeHtml(iso);
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit", timeZone: NYC_TIME_ZONE });
}

/** "in 4 min" / "now" / "2 min ago" for a moment relative to now. */
function relativeMinutes(ms, nowMs = Date.now()) {
  const minutes = Math.round((ms - nowMs) / 60000);
  if (minutes === 0) return "now";
  return minutes > 0 ? `in ${minutes} min` : `${-minutes} min ago`;
}

/** "arrives in 2 min" from a SubwayArrival's eta_s; under half a minute is "arriving now". */
function etaPhrase(etaS) {
  if (etaS == null || !Number.isFinite(etaS)) return "arrival time unknown";
  if (etaS < 30) return "arriving now";
  return `arrives in ${Math.max(1, Math.round(etaS / 60))} min`;
}

/** "just now", "4 min ago", "3 h ago", "2 d ago" for a past timestamp. */
function agoLabel(iso) {
  if (!iso) return "—";
  const ms = Date.now() - Date.parse(iso);
  if (!Number.isFinite(ms)) return escapeHtml(iso);
  const m = Math.round(ms / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  if (h < 48) return `${h} h ago`;
  return `${Math.round(h / 24)} d ago`;
}

// GTFS-rt NYCT direction. Without a per-line terminal table in the data, this is the
// whole claim the feed makes; the trip's own last stop ("to Norwood-205 St") is added
// once the stop list loads. Never a bare "N".
const SUBWAY_DIRECTION_WORDS = { N: "Northbound", S: "Southbound" };

function subwayDirectionText(record, terminalName) {
  const words = SUBWAY_DIRECTION_WORDS[record.direction] || "";
  if (words && terminalName) return `${words} to ${terminalName}`;
  if (terminalName) return `to ${terminalName}`;
  return words;
}

function subwayPredictionsAge() {
  const entry = typeof state !== "undefined" && state.get ? state.get("subway_arrivals") : null;
  const env = entry && entry.envelope;
  if (!env || typeof freshnessLabel !== "function") return "";
  return freshnessLabel(env);
}

// The summary strip at the top of subwayDetail's panel -- the direction stays fixed for
// a given trip_id (it is in the panel title), but "Next stop"'s ETA is the whole reason
// this file exists: it must keep counting down (or jump to the next station) as the feed
// refreshes, not freeze at whatever it read when the panel opened.
function subwaySummaryFieldsHtml(record) {
  const age = subwayPredictionsAge();
  return fieldsHtml([
    [
      "Next stop",
      `<span class="detail-strong">${escapeHtml(record.stop_name || "unnamed stop")}</span> · ${etaPhrase(record.eta_s)}`,
    ],
    ["Predictions", age ? escapeHtml(age) : "—"],
  ]);
}

// Re-labels the relative times in an already-rendered stop list (no refetch), so "in 4
// min" keeps counting down between trip-feed refreshes.
function refreshStopListTimes(listNode) {
  const nowMs = Date.now();
  for (const row of listNode.querySelectorAll("li[data-arrival]")) {
    const ms = Number(row.dataset.arrival);
    const rel = row.querySelector(".stop-rel");
    if (rel) rel.textContent = relativeMinutes(ms, nowMs);
    row.classList.toggle("is-past", ms < nowMs - 30000);
  }
}

function subwayDetail(record) {
  const direction = subwayDirectionText(record, null);
  openDetailPanel(
    `<span title="trip ${escapeHtml(record.trip_id)}">${escapeHtml(record.route_id)} train</span>` +
      `<span class="detail-title-direction" id="subway-direction-label">${
        direction ? ` · ${escapeHtml(direction)}` : ""
      }</span>`,
    (body, initialRecord) => {
      body.innerHTML =
        `<div id="subway-summary-fields">${subwaySummaryFieldsHtml(initialRecord)}</div>` +
        `<p class="detail-subhead">Stops on this trip</p>
         <div id="subway-stop-list" class="detail-loading" aria-busy="true" aria-live="polite">
           ${subwaySkeletonHtml()}
           <span class="detail-sr-only">Loading full stop list…</span>
         </div>`;
      const listNode = body.querySelector("#subway-stop-list");
      let cancelled = false;
      let refreshing = false;
      const renderStopList = ({ trip, conclusive }, stops) => {
        listNode.removeAttribute("aria-busy");
        if (!trip) {
          listNode.innerHTML = emptyStateHtml(
            icon("subway"),
            conclusive
              ? "This train is no longer in the realtime trip feed (it may have completed its run)."
              : "This train is not in the current trip feed page (the feed is stale or truncated), so its stop list is unavailable right now."
          );
          return;
        }
        if (!trip.stop_times.length) {
          listNode.innerHTML = emptyStateHtml(icon("subway"), "No stop times reported for this trip.");
          return;
        }
        const nowMs = Date.now();
        const nextStopId = openPanelRecord ? openPanelRecord.stop_id : initialRecord.stop_id;
        listNode.innerHTML = `<ul class="detail-stop-list">${trip.stop_times
          .map((st) => {
            const stop = stops.get(st.stop_id);
            const name = stop ? stop.name : "unnamed stop";
            const ms = st.arrival ? Date.parse(st.arrival) : NaN;
            const known = Number.isFinite(ms);
            const cls = [
              st.stop_id === nextStopId ? "is-next" : "",
              known && ms < nowMs - 30000 ? "is-past" : "",
            ]
              .filter(Boolean)
              .join(" ");
            const when = known
              ? `<span class="stop-rel">${relativeMinutes(ms, nowMs)}</span><span class="stop-clock">${clockLabel(st.arrival)}</span>`
              : `<span class="stop-clock">—</span>`;
            return `<li${cls ? ` class="${cls}"` : ""}${known ? ` data-arrival="${ms}"` : ""} data-stop-id="${escapeHtml(st.stop_id)}"${
              stop ? "" : ` title="GTFS stop ${escapeHtml(st.stop_id)}"`
            }><span>${escapeHtml(name)}</span><span class="stop-when">${when}</span></li>`;
          })
          .join("")}</ul>`;
        const last = trip.stop_times[trip.stop_times.length - 1];
        const terminal = last && stops.get(last.stop_id);
        const label = el("subway-direction-label");
        const text = subwayDirectionText(initialRecord, terminal ? terminal.name : null);
        if (label && text) label.textContent = ` · ${text}`;
      };
      const renderStopListError = (err) => {
        listNode.removeAttribute("aria-busy");
        listNode.innerHTML = emptyStateHtml(
          icon("alert"),
          `The full stop list is unavailable right now: ${err.message}`
        );
      };
      const loadStopList = (tripId) =>
        Promise.all([loadSubwayTrip(tripId), loadSubwayStops()]).then(([result, stops]) => {
          if (!cancelled) renderStopList(result, stops);
        });
      loadStopList(initialRecord.trip_id).catch((err) => {
        if (!cancelled) renderStopListError(err);
      });
      return {
        cleanup: () => {
          cancelled = true;
        },
        // Refresh path: the ETA/next-stop summary is rebuilt every poll. The stop list
        // is re-rendered (in place, no skeleton flash) only once the trip cache has
        // passed its own stale_after, so its times follow the feed instead of freezing
        // at first click without refetching ~740 trips on every ~15s tick.
        update: (freshRecord) => {
          const fieldsNode = body.querySelector("#subway-summary-fields");
          if (fieldsNode) fieldsNode.innerHTML = subwaySummaryFieldsHtml(freshRecord);
          for (const row of listNode.querySelectorAll("li.is-next")) row.classList.remove("is-next");
          for (const row of listNode.querySelectorAll("li[data-stop-id]")) {
            if (row.dataset.stopId === freshRecord.stop_id) row.classList.add("is-next");
          }
          refreshStopListTimes(listNode);
          if (refreshing || !subwayTripsCacheIsStale()) return;
          refreshing = true;
          loadStopList(freshRecord.trip_id)
            .catch((err) => {
              if (!cancelled) renderStopListError(err);
            })
            .finally(() => {
              refreshing = false;
            });
        },
      };
    },
    "subway",
    { feedKey: "subway_arrivals", record }
  );
}

// Only the fields BusVehicle actually reports get a row: the SIRI MonitoredCall /
// Occupancy fields on the contract are optional and absent on vehicles that aren't
// currently monitored (see the contract's own docstring) -- that's expected, not a
// bug, so a missing next-stop or occupancy value is omitted rather than shown as "—".
// This is a plain full-body rebuild on refresh (no async subsection here to protect),
// so the fields list is computed fresh from whichever record (initial or refreshed) is
// passed in, fixing the same "next_stop_eta frozen forever" bug as subwayDetail above.
function busDetail(record) {
  const routeLabel = escapeHtml(busRouteLabel(record.route_id));
  openDetailPanel(
    record.route_id ? `${routeLabel} bus` : "Bus",
    (body, r) => {
      const fields = [["Route", r.route_id ? escapeHtml(busRouteLabel(r.route_id)) : "—"]];
      if (r.next_stop_name) {
        const etaMs = r.next_stop_eta ? Date.parse(r.next_stop_eta) : NaN;
        const eta = Number.isFinite(etaMs)
          ? ` · ${etaMs - Date.now() < 30000 ? "arriving now" : `arrives ${relativeMinutes(etaMs)}`}`
          : "";
        fields.push(["Next stop", `${escapeHtml(r.next_stop_name)}${eta}`]);
      }
      if (r.stops_away != null) fields.push(["Stops away", r.stops_away]);
      if (r.occupancy) fields.push(["Occupancy", escapeHtml(r.occupancy)]);
      if (r.bearing != null) fields.push(["Bearing", `${Math.round(r.bearing)}°`]);
      body.innerHTML = fieldsHtml(fields);
    },
    "bus",
    { feedKey: "mta_bus", record }
  );
}

// hhmmss() is time-of-day, which is right for a train two minutes out and wrong for an
// incident window that can span weeks (a roadwork item's planned_end is routinely months
// away). These carry the date too.
function whenLabel(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return escapeHtml(iso);
  const opts = { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZone: NYC_TIME_ZONE };
  if (d.getFullYear() !== new Date().getFullYear()) opts.year = "numeric";
  return escapeHtml(d.toLocaleString([], opts));
}

function incidentDetail(record) {
  openDetailPanel(
    escapeHtml(record.event_subtype || record.event_type),
    (body, r) => {
      const fields = [
        ["Type", escapeHtml(r.event_type)],
        // "unranked" rather than the literal "unknown": upstream declining to grade an
        // incident is a fact about the feed, not a severity to act on.
        ["Severity", r.severity && r.severity !== "unknown" ? escapeHtml(r.severity) : "unranked"],
      ];
      if (r.roadway) fields.push(["Roadway", escapeHtml(r.roadway)]);
      if (r.direction) fields.push(["Direction", escapeHtml(r.direction)]);
      if (r.lanes_affected) fields.push(["Lanes", escapeHtml(r.lanes_affected)]);
      if (r.county) fields.push(["County", escapeHtml(r.county)]);
      fields.push(["Started", whenLabel(r.started_at)]);
      if (r.planned_end) fields.push(["Planned end", whenLabel(r.planned_end)]);
      body.innerHTML =
        fieldsHtml(fields) +
        `<p class="detail-subhead">Description</p><p>${escapeHtml(r.description || "—")}</p>`;
    },
    "incident",
    { feedKey: "ny511_events", record }
  );
}

function elevatorDetail(record) {
  openDetailPanel(
    escapeHtml(record.station),
    (body, r) => {
      const fields = [
        // The headline claim. A scheduled outage is not a broken lift, and a rider
        // planning a trip needs that distinction before anything else on this panel.
        ["Status", r.is_upcoming ? "Outage scheduled" : "Out of service now"],
        ["Equipment", `${escapeHtml(r.equipment_type)} ${escapeHtml(r.equipment_id)}`],
      ];
      if (r.routes && r.routes.length) fields.push(["Routes", escapeHtml(r.routes.join(", "))]);
      if (r.serving) fields.push(["Serves", escapeHtml(r.serving)]);
      fields.push(["ADA", r.is_ada ? "yes" : "no"]);
      if (r.reason) fields.push(["Reason", escapeHtml(r.reason)]);
      fields.push([r.is_upcoming ? "Starts" : "Out since", whenLabel(r.outage_started)]);
      fields.push(["Back in service", whenLabel(r.estimated_return)]);
      body.innerHTML = fieldsHtml(fields);
    },
    "elevator",
    { feedKey: "mta_elevator_outages", record }
  );
}

function airQualityDetail(record) {
  openDetailPanel(
    `Air quality · AQI ${record.us_aqi == null ? "—" : record.us_aqi}`,
    (body, r) => {
      const ugm3 = (v) => (v == null ? "—" : `${v} µg/m³`);
      body.innerHTML =
        fieldsHtml([
          ["US AQI", r.us_aqi == null ? "—" : `${r.us_aqi} · ${escapeHtml(aqiBand(r.us_aqi))}`],
          ["PM2.5", ugm3(r.pm2_5)],
          ["PM10", ugm3(r.pm10)],
          ["Ozone", ugm3(r.ozone)],
          ["Nitrogen dioxide", ugm3(r.nitrogen_dioxide)],
          ["Observed", whenLabel(r.observed_at)],
        ]) +
        // Say where the number is actually from: Open-Meteo snaps a request to its own
        // ~0.1 degree grid, so this reading can sit a kilometre or two from the marker's
        // apparent neighbourhood. Presenting it as a street-level measurement would overclaim.
        `<p class="detail-subhead-note">Modelled hourly for this Open-Meteo grid cell, not a
         street-level sensor reading.</p>`;
    },
    "air_quality",
    { feedKey: "air_quality", record }
  );
}

const DETAIL_BUILDERS = {
  subway: subwayDetail,
  nyc311: service311Detail,
  citibike: bikeDetail,
  cameras: cameraDetail,
  dohmh: inspectionDetail,
  bus: busDetail,
  ny511: incidentDetail,
  elevators: elevatorDetail,
  airquality: airQualityDetail,
};

function handleMapClick(info) {
  if (!info || !info.object || !info.layer) return;
  // A city-zoom cluster or hexagon is a summary, not a record: clicking it zooms in to
  // where its records are drawn individually (map-layers.js's zoomIntoAggregate).
  if (info.layer.props && info.layer.props.aggregateOf) {
    zoomIntoAggregate(info);
    return;
  }
  const builder = DETAIL_BUILDERS[layerKey(info.layer)];
  if (builder) builder(info.object);
}

// ---------------------------------------------------------------------------
// Provenance footer: every detail ends with where its data came from and how fresh it is.
// ---------------------------------------------------------------------------
//
//   Source        feed name, plus the upstream URL from GET /api/ledger
//   Fetched       when this dashboard fetched the snapshot (NYC time, and how long ago)
//   Stale after   the snapshot's own TTL deadline
//   Status        Live / Stale / Down / Awaiting key, as text and a glyph shape
//   Published     the agency's own as-of time (Envelope.upstream_generated_at), when given
//
// Envelopes do not carry a source URL, so the ledger is fetched lazily, once, the first
// time a detail opens, and cached by feed. If it cannot be fetched the footer says so;
// it never shows a guessed URL.
const NYC_TIME_ZONE = "America/New_York";
const LEDGER_URL = "/api/ledger";
let ledgerSources = null; // Map<feed name, ledger row> once loaded
let ledgerRequest = null; // in-flight Promise
let ledgerProblem = null; // why the ledger could not be read, or null

function loadLedgerSources() {
  if (ledgerSources) return Promise.resolve(ledgerSources);
  if (!ledgerRequest) {
    ledgerRequest = fetch(LEDGER_URL, { headers: { accept: "application/json" } })
      .then(async (response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const payload = await response.json();
        const rows = new Map();
        for (const row of (payload && payload.feeds) || []) rows.set(row.feed, row);
        ledgerSources = rows;
        ledgerProblem = null;
        return rows;
      })
      .catch((err) => {
        ledgerProblem = err.message || "request failed";
        return null;
      })
      .finally(() => {
        ledgerRequest = null;
      });
  }
  return ledgerRequest;
}

const nycClockFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: NYC_TIME_ZONE,
  hour: "numeric",
  minute: "2-digit",
  second: "2-digit",
});
const nycDateTimeFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: NYC_TIME_ZONE,
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
});
const nycDayFormat = new Intl.DateTimeFormat("en-CA", { timeZone: NYC_TIME_ZONE });

/** "3:17:44 PM ET" today in New York, "Dec 18, 7:06 AM ET" on any other day. */
function nycTimeLabel(iso) {
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return null;
  const sameDay = nycDayFormat.format(new Date(ms)) === nycDayFormat.format(new Date());
  return `${(sameDay ? nycClockFormat : nycDateTimeFormat).format(new Date(ms))} ET`;
}

/** "12 s ago", "4 min ago", "in 3 min", "2 h ago" relative to now. */
function relativeAge(iso) {
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return "";
  const delta = Math.round((Date.now() - ms) / 1000);
  const future = delta < 0;
  const s = Math.abs(delta);
  let text;
  if (s < 60) text = `${s} s`;
  else if (s < 3600) text = `${Math.round(s / 60)} min`;
  else if (s < 172800) text = `${Math.round(s / 3600)} h`;
  else text = `${Math.round(s / 86400)} d`;
  return future ? `in ${text}` : `${text} ago`;
}

function timeWithAge(iso) {
  const clock = nycTimeLabel(iso);
  if (!clock) return null;
  return `<time datetime="${escapeHtml(iso)}">${escapeHtml(clock)}</time> <span class="prov-age">· ${escapeHtml(relativeAge(iso))}</span>`;
}

/** The brief's status vocabulary for one envelope: { kind, word, note }. */
function drawerStatus(envelope) {
  if (!envelope) return { kind: "awaiting", word: "Loading", note: "no snapshot received yet" };
  const err = envelope.error;
  if (envelope.status === "error") {
    if (err && err.kind === "not_configured") {
      return { kind: "awaiting", word: "Awaiting key", note: err.message || "" };
    }
    return { kind: "down", word: "Down", note: (err && err.message) || "feed unavailable" };
  }
  if (envelope.status === "stale") {
    const clock = envelope.fetched_at ? nycTimeLabel(envelope.fetched_at) : null;
    const why = err && err.message ? ` · ${err.message}` : "";
    return { kind: "stale", word: "Stale", note: `${clock ? `last good ${clock}` : "last good snapshot"}${why}` };
  }
  return { kind: "live", word: "Live", note: "" };
}

function feedDisplayName(feedKey) {
  const feed = typeof FEEDS !== "undefined" ? FEEDS.find((f) => f.key === feedKey) : null;
  return feed ? feed.label : feedKey;
}

// A source URL that still holds a template ("{lat},{lon}", "{gtfs,gtfs-ace,...}") is a
// description of many requests, not one address: shown as text with the template in its
// title, never as a link that would 404.
function sourceHtml(row) {
  if (!row || !row.source_url) return null;
  const url = row.source_url;
  let host = url;
  try {
    host = new URL(url.replace(/\{[^}]*\}/g, "x")).host;
  } catch (err) {
    host = url;
  }
  if (/[{}]/.test(url) || !/^https?:\/\//.test(url)) {
    return `<span class="prov-url" title="${escapeHtml(url)}">${escapeHtml(host)}</span>`;
  }
  return `<a class="prov-url" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(url)}">${escapeHtml(host)}<span class="detail-sr-only"> (opens in a new tab)</span></a>`;
}

function provenanceHtml(feedKey, envelope) {
  const feedName = envelope && envelope.feed ? envelope.feed : null;
  const row = ledgerSources && feedName ? ledgerSources.get(feedName) : null;
  const status = drawerStatus(envelope);
  let source = escapeHtml(feedDisplayName(feedKey));
  if (feedName) source += ` <span class="prov-feed">(${escapeHtml(feedName)})</span>`;
  const link = sourceHtml(row);
  if (link) source += ` · ${link}`;
  else if (ledgerProblem) source += ` · <span class="prov-missing">source URL unavailable (${escapeHtml(ledgerProblem)})</span>`;
  else if (!ledgerSources) source += ` · <span class="prov-missing">loading source…</span>`;
  else if (feedName) source += ` · <span class="prov-missing">no source URL published</span>`;
  const rows = [["Source", source]];
  rows.push(["Fetched", (envelope && envelope.fetched_at && timeWithAge(envelope.fetched_at)) || "never"]);
  rows.push(["Stale after", (envelope && envelope.stale_after && timeWithAge(envelope.stale_after)) || "—"]);
  rows.push([
    "Status",
    `<span class="prov-status" data-status="${status.kind}">${statusGlyph(status.kind)}<span class="prov-status-word">${escapeHtml(status.word)}</span></span>${
      status.note ? ` <span class="prov-note">${escapeHtml(status.note)}</span>` : ""
    }`,
  ]);
  const published = envelope && envelope.upstream_generated_at ? nycTimeLabel(envelope.upstream_generated_at) : null;
  rows.push([
    "Published",
    published
      ? `Published by agency at <time datetime="${escapeHtml(envelope.upstream_generated_at)}">${escapeHtml(published)}</time> <span class="prov-age">· ${escapeHtml(relativeAge(envelope.upstream_generated_at))}</span>`
      : `<span class="prov-missing">the agency publishes no as-of time for this feed</span>`,
  ]);
  return `<dl class="prov-fields">${rows.map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${v}</dd>`).join("")}</dl>`;
}

function renderProvenance(feedKey, envelope) {
  const node = el("detail-panel-provenance");
  if (!node) return;
  node.innerHTML = provenanceHtml(feedKey, envelope);
  if (ledgerSources || ledgerProblem) return;
  loadLedgerSources().then(() => {
    // Still the same panel? Re-render with the source now known.
    if (openPanelFeedKey !== feedKey) return;
    const entry = typeof state !== "undefined" && state.get ? state.get(feedKey) : null;
    const current = el("detail-panel-provenance");
    if (current) current.innerHTML = provenanceHtml(feedKey, entry ? entry.envelope : envelope);
  });
}

// ---------------------------------------------------------------------------
// Shareable selection (`?sel=<layer>:<id>`, written by app.js's writeUrlState).
// ---------------------------------------------------------------------------

/** `{ feedKey, id }` for the open panel, or null. Read by app.js's writeUrlState. */
function currentDetailSelection() {
  if (!openPanelFeedKey || !openPanelRecord) return null;
  const idFn = DETAIL_IDENTITY[openPanelFeedKey];
  const id = idFn ? idFn(openPanelRecord) : null;
  return id == null ? null : { feedKey: openPanelFeedKey, id: String(id) };
}

// A selection from the URL waiting for its feed's first envelope.
let pendingSelection = null;

function setPendingSelection(feedKey, id, { keepView = false } = {}) {
  pendingSelection = { feedKey, id: String(id), keepView };
}

// Feed key -> the logical layer id DETAIL_BUILDERS is keyed by.
const SELECTION_LAYER = {
  subway_arrivals: "subway",
  nyc_311: "nyc311",
  citibike: "citibike",
  dot_cameras: "cameras",
  dohmh_inspections: "dohmh",
  mta_bus: "bus",
  ny511_events: "ny511",
  mta_elevator_outages: "elevators",
  air_quality: "airquality",
};
const SELECTION_FLY_ZOOM = 15.5;

/** Open the linked item from its feed's first envelope, or say plainly why not. */
function restorePendingSelection(envelope) {
  const pending = pendingSelection;
  pendingSelection = null;
  const label = feedDisplayName(pending.feedKey);
  const dropFromUrl = () => {
    if (typeof writeUrlState === "function") writeUrlState();
  };
  if (!envelope || envelope.status === "error") {
    const why = envelope && envelope.error && envelope.error.message ? `: ${envelope.error.message}` : "";
    showMapNote(`The linked ${label} item could not be checked because the ${label} feed is down${why}.`);
    dropFromUrl();
    return;
  }
  const idFn = DETAIL_IDENTITY[pending.feedKey];
  const records = Array.isArray(envelope.records) ? envelope.records : [];
  // Trains are drawn once per trip at their next stop (subwayTrains): open that record.
  const pool = pending.feedKey === "subway_arrivals" && typeof subwayTrains === "function" ? subwayTrains(records) : records;
  const match = pool.find((r) => String(idFn(r)) === pending.id);
  if (!match) {
    showMapNote(
      envelopeIsConclusive(envelope)
        ? `The linked ${label} item is no longer in the live feed.`
        : `The linked ${label} item is not in the part of the feed loaded now; it may still exist.`
    );
    dropFromUrl();
    return;
  }
  const builder = DETAIL_BUILDERS[SELECTION_LAYER[pending.feedKey]];
  if (!builder) return;
  if (!pending.keepView && map && match.lat != null && match.lon != null) {
    map.jumpTo({ center: [match.lon, match.lat], zoom: Math.max(map.getZoom(), SELECTION_FLY_ZOOM) });
  }
  builder(match);
}

// ---------------------------------------------------------------------------
// Transient map note: one short sentence over the map (a shared item that no longer
// exists, an unreadable link). Visible for a while, dismissable, and announced once
// through the page's polite status region rather than a live region of its own.
// ---------------------------------------------------------------------------
const MAP_NOTE_MS = 9000;
let mapNoteTimer = null;

function showMapNote(message) {
  const host = el("map");
  if (!host) return;
  let note = el("map-note");
  if (!note) {
    note = document.createElement("div");
    note.id = "map-note";
    note.className = "map-note";
    host.appendChild(note);
  }
  note.innerHTML = `${icon("alert")}<span class="map-note-text">${escapeHtml(message)}</span><button type="button" class="map-note-close" aria-label="Dismiss note">×</button>`;
  note.hidden = false;
  note.querySelector(".map-note-close").addEventListener("click", hideMapNote);
  const status = el("shortcut-status");
  if (status) status.textContent = message;
  clearTimeout(mapNoteTimer);
  mapNoteTimer = setTimeout(hideMapNote, MAP_NOTE_MS);
}

function hideMapNote() {
  clearTimeout(mapNoteTimer);
  const note = el("map-note");
  if (note) note.hidden = true;
}
