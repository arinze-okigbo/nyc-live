/*
 * Service alerts, grouped by line: a grid of route bullets (each with its alert count),
 * and below it the alerts themselves -- the latest few by default, every alert grouped
 * by line once expanded, or one line's alerts once its bullet is selected. This feed
 * (mta_subway_alerts) is route-level, not point-located, so it is never drawn as map
 * pins: the map cue is the selected line's route, brought forward over the rest.
 *
 * It is not part of FEEDS/STREAM_KEYS and is not pushed over /api/stream; this module
 * fetches and polls it on its own slower cadence.
 *
 * Depends on: utils.js (el, escapeHtml, hhmmss), icons.js (icon), map-layers.js
 * (ROUTE_COLORS, renderLayers), state.js (highlightedRoute, which this module writes and
 * map-layers.js's subwayShapesLayer() reads), status-panel.js (renderNowSummary, called
 * at runtime only). Exposes initAlertsBanner(), which app.js's boot sequence calls.
 */

// Alerts change far less often than train positions, so this polls on its own cadence.
const ALERTS_POLL_MS = 60000;
// 200 covers a bad service day (174 and 198 active observed live) without paging. Kept
// as a real cap rather than "no limit" so an extreme incident still degrades honestly
// (see truncationNoticeHtml) instead of an unbounded fetch/render.
const ALERTS_ENDPOINT = "/api/mta_subway_alerts?limit=200";

// Latest alerts shown before "Show all".
const ALERTS_PREVIEW_COUNT = 3;

// Matches subwayLayer()'s fallback for a route_id it doesn't recognise.
const DEFAULT_ROUTE_COLOR = [244, 211, 94];

// Rider-facing line order (the order on the MTA map's route bullets), so a reader finds
// their line by position instead of hunting through a count-sorted list. Anything not
// listed sorts after these, alphabetically.
const ROUTE_ORDER = [
  "1", "2", "3", "4", "5", "6", "6X", "7", "7X",
  "A", "C", "E", "B", "D", "F", "FX", "M", "G", "J", "Z", "L",
  "N", "Q", "R", "W", "S", "GS", "FS", "H", "SI", "SIR",
];

function routeRank(route) {
  const i = ROUTE_ORDER.indexOf(route);
  return i === -1 ? ROUTE_ORDER.length : i;
}

function compareRoutes(a, b) {
  return routeRank(a) - routeRank(b) || a.localeCompare(b);
}

function routeChipColor(route) {
  if (ROUTE_COLORS[route]) return ROUTE_COLORS[route];
  // Express variants share their local's colour; the shuttles (GS, FS, H) are the
  // MTA's grey S.
  if (/^[0-9A-Z]X$/.test(route) && ROUTE_COLORS[route[0]]) return ROUTE_COLORS[route[0]];
  if (route === "GS" || route === "FS" || route === "H") return ROUTE_COLORS.S;
  return DEFAULT_ROUTE_COLOR;
}

// Cheap relative-luminance check so light bullets (N/Q/R/W yellow, L grey) get dark
// text and dark bullets (A/C/E blue) get light text.
function readableTextColor(rgb) {
  const [r, g, b] = rgb;
  const luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255;
  return luminance > 0.6 ? "#10141a" : "#f5f7fa";
}

function routeStyle(route) {
  const rgb = routeChipColor(route);
  return `background:rgb(${rgb[0]},${rgb[1]},${rgb[2]});color:${readableTextColor(rgb)}`;
}

// A plain, non-interactive bullet (inside an alert's text or its route list).
function routeBulletHtml(route, extraClass) {
  const cls = extraClass ? ` ${extraClass}` : "";
  return `<span class="route-chip${cls}" style="${routeStyle(route)}">${escapeHtml(route)}</span>`;
}

// A line's button in the grid: its bullet plus how many active alerts mention it.
// Clicking selects that line (its alerts below, its route highlighted on the map).
function routeButtonHtml(route, count) {
  const active = route === highlightedRoute;
  return `<button type="button" class="route-chip route-button${active ? " route-chip--active" : ""}" data-route="${escapeHtml(
    route
  )}" aria-pressed="${active ? "true" : "false"}" title="${count} alert${count === 1 ? "" : "s"} on the ${escapeHtml(
    route
  )} — show them and highlight the route" style="${routeStyle(route)}">${escapeHtml(
    route
  )}<span class="route-count">${count}</span></button>`;
}

// The one write site for the shared `highlightedRoute` (state.js): selecting the
// already-selected line clears it, any other line replaces it. Re-renders the list, then
// asks map-layers.js to rebuild -- subwayShapesLayer()'s data hasn't changed, only the
// highlight, so without this call the map would stay stale until the next refresh.
function selectRoute(route) {
  highlightedRoute = highlightedRoute === route ? null : route;
  if (lastAlertsEnvelope) renderAlerts(lastAlertsEnvelope);
  if (typeof renderLayers === "function") renderLayers();
}

let alertsExpanded = false;

function handleAlertsClick(event) {
  const routeButton = event.target.closest(".route-button[data-route]");
  if (routeButton) {
    selectRoute(routeButton.dataset.route);
    return;
  }
  if (event.target.closest("[data-alerts-clear]")) {
    selectRoute(highlightedRoute);
    return;
  }
  if (event.target.closest("[data-alerts-toggle]")) {
    alertsExpanded = !alertsExpanded;
    if (lastAlertsEnvelope) renderAlerts(lastAlertsEnvelope);
  }
}

function alertRoutes(record) {
  return record.routes && record.routes.length ? [...record.routes].sort(compareRoutes) : [];
}

// Upstream headers name lines as "[6]"; render those as the line's own bullet. Escaped
// first, so the substitution only ever sees inert text.
function alertHeaderHtml(header) {
  return escapeHtml(header || "").replace(/\[([0-9A-Z]{1,3})\]/g, (_, route) =>
    routeBulletHtml(route, "route-chip--inline")
  );
}

function alertItemHtml(alertRecord) {
  const routes = alertRoutes(alertRecord);
  const header = alertRecord.header || "";
  // When the header already names every affected line as an inline bullet, a second
  // column of the same bullets is noise; it is kept only when it adds a line.
  const allInline = routes.length && routes.every((r) => header.includes(`[${r}]`));
  const bullets = allInline
    ? ""
    : routes.length
    ? routes.map((r) => routeBulletHtml(r)).join("")
    : `<span class="route-chip route-chip--none">?</span>`;
  return `<li class="alert-item">
    ${bullets ? `<div class="alert-routes">${bullets}</div>` : ""}
    <div class="alert-body">
      <div class="alert-header">${alertHeaderHtml(alertRecord.header)}</div>
      <div class="alert-meta">since ${hhmmss(alertRecord.active_from)}</div>
    </div>
  </li>`;
}

// Most-recently-started first. Records with no active_from sort last rather than crash.
function sortedByMostRecent(records) {
  return [...records].sort((a, b) => {
    const startedA = a.active_from ? Date.parse(a.active_from) : -Infinity;
    const startedB = b.active_from ? Date.parse(b.active_from) : -Infinity;
    return startedB - startedA;
  });
}

/** Map route -> alerts mentioning it. An alert on two lines counts for both. */
function alertsByRoute(records) {
  const groups = new Map();
  for (const record of records) {
    for (const route of alertRoutes(record)) {
      if (!groups.has(route)) groups.set(route, []);
      groups.get(route).push(record);
    }
  }
  return new Map([...groups.entries()].sort((a, b) => compareRoutes(a[0], b[0])));
}

function setAlertsCount(text, status) {
  const badge = el("alerts-count");
  if (!badge) return;
  badge.textContent = text;
  badge.dataset.status = status;
}

// The envelope's own `total_before_filter` (Envelope, contracts.py) is the true count
// of active alerts upstream, independent of the `limit` this module sends --
// `records.length` alone is the page size and must never be presented as the total.
// Falls back to records.length only if an older envelope omits the field.
function totalActiveCount(envelope) {
  return typeof envelope.total_before_filter === "number"
    ? envelope.total_before_filter
    : envelope.records.length;
}

// "stale" still shows real, last-good data plus when it was good -- same rule every
// layer row follows -- never a fabricated refresh.
function staleSuffix(envelope) {
  return envelope.status === "stale" ? ` · stale, last good ${hhmmss(envelope.fetched_at)}` : "";
}

function renderAlertsError(envelope) {
  setAlertsCount("error", "error");
  el("alerts-lines").innerHTML = "";
  const list = el("alerts-list");
  list.innerHTML = "";
  list.hidden = true;
  el("alerts-foot").innerHTML = "";
  const empty = el("alerts-empty");
  empty.hidden = false;
  empty.dataset.status = "error";
  const message = envelope.error ? envelope.error.message : "alerts feed unavailable";
  empty.textContent = `Service alerts unavailable: ${message}`;
}

function renderAlertsEmpty(envelope) {
  setAlertsCount(`${totalActiveCount(envelope)} active${staleSuffix(envelope)}`, envelope.status);
  el("alerts-lines").innerHTML = "";
  const list = el("alerts-list");
  list.innerHTML = "";
  list.hidden = true;
  el("alerts-foot").innerHTML = "";
  const empty = el("alerts-empty");
  empty.hidden = false;
  empty.dataset.status = envelope.status;
  empty.textContent = "No active alerts. Good service on every line.";
}

// A non-interactive row after the real alerts saying exactly how many active alerts
// exist beyond the ones fetched. Empty (renders nothing) once envelope.truncated is
// false, the normal case now that the 200 limit exceeds real-world totals.
function truncationNoticeHtml(envelope, shownCount, totalCount) {
  if (!envelope.truncated || shownCount >= totalCount) return "";
  const hiddenCount = totalCount - shownCount;
  return `<li class="alert-item alert-item--more">+${hiddenCount} more active alert${
    hiddenCount === 1 ? "" : "s"
  } not shown</li>`;
}

function groupedListHtml(groups) {
  // In the grouped view an alert spanning several lines is listed once, under the
  // first of its lines in rider order; its bullets still name every line it affects.
  const seen = new Set();
  let html = "";
  for (const [route, records] of groups) {
    const fresh = sortedByMostRecent(records).filter((r) => !seen.has(r));
    if (!fresh.length) continue;
    fresh.forEach((r) => seen.add(r));
    html += `<li class="alert-group-head">${routeBulletHtml(route)}<span>${records.length} alert${
      records.length === 1 ? "" : "s"
    }</span></li>`;
    html += fresh.map(alertItemHtml).join("");
  }
  return html;
}

function renderAlertsList(envelope) {
  const records = sortedByMostRecent(envelope.records);
  const totalCount = totalActiveCount(envelope);
  const groups = alertsByRoute(records);
  const countText =
    envelope.truncated && records.length < totalCount
      ? `${totalCount} active (showing ${records.length})`
      : `${totalCount} active`;
  setAlertsCount(`${countText}${staleSuffix(envelope)}`, envelope.status);

  // A highlighted line that no longer has alerts drops out of the grid; clear it so the
  // map is not left emphasising a route the panel no longer explains.
  if (highlightedRoute && !groups.has(highlightedRoute)) {
    highlightedRoute = null;
    if (typeof renderLayers === "function") renderLayers();
  }

  el("alerts-lines").innerHTML = [...groups.entries()]
    .map(([route, list]) => routeButtonHtml(route, list.length))
    .join("");

  const list = el("alerts-list");
  const foot = el("alerts-foot");
  if (highlightedRoute) {
    const lineAlerts = sortedByMostRecent(groups.get(highlightedRoute));
    list.innerHTML = lineAlerts.map(alertItemHtml).join("");
    foot.innerHTML = `<span class="alerts-foot-label">${routeBulletHtml(highlightedRoute)} ${
      lineAlerts.length
    } alert${lineAlerts.length === 1 ? "" : "s"} · route highlighted</span>
      <button type="button" class="alerts-toggle" data-alerts-clear>Clear</button>`;
  } else if (alertsExpanded) {
    list.innerHTML =
      groupedListHtml(groups) +
      records.filter((r) => !alertRoutes(r).length).map(alertItemHtml).join("") +
      truncationNoticeHtml(envelope, records.length, totalCount);
    foot.innerHTML = `<button type="button" class="alerts-toggle" data-alerts-toggle aria-expanded="true">Show fewer</button>`;
  } else {
    list.innerHTML = records.slice(0, ALERTS_PREVIEW_COUNT).map(alertItemHtml).join("");
    foot.innerHTML =
      records.length > ALERTS_PREVIEW_COUNT
        ? `<span class="alerts-foot-label">Latest ${ALERTS_PREVIEW_COUNT} of ${totalCount}</span>
           <button type="button" class="alerts-toggle" data-alerts-toggle aria-expanded="false">Show all by line</button>`
        : "";
  }
  list.classList.toggle("is-expanded", Boolean(highlightedRoute) || alertsExpanded);
  list.hidden = false;
  el("alerts-empty").hidden = true;
}

// Kept so selectRoute() can re-render without waiting for the next poll, and so the
// "Right now" summary (status-panel.js) can read the alert count.
let lastAlertsEnvelope = null;

function renderAlerts(envelope) {
  lastAlertsEnvelope = envelope;
  if (envelope.status === "error") {
    renderAlertsError(envelope);
  } else if (!envelope.records.length) {
    renderAlertsEmpty(envelope);
  } else {
    renderAlertsList(envelope);
  }
  if (typeof renderNowSummary === "function") renderNowSummary();
}

async function fetchAlerts() {
  try {
    const response = await fetch(ALERTS_ENDPOINT, { headers: { accept: "application/json" } });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
    renderAlerts(payload);
  } catch (err) {
    // The API itself is unreachable, or returned something unparseable. Say so
    // honestly; never invent an alert or fall back to a previous render silently.
    renderAlerts({
      status: "error",
      fetched_at: null,
      records: [],
      error: { kind: "internal", message: `dashboard API unreachable: ${err.message}` },
    });
  }
}

// Builds the section once inside index.html's #alerts-section. Guards against
// double-insertion if called more than once.
function buildAlertsSection() {
  if (el("alerts-details")) return;
  const host = el("alerts-section");
  if (!host) return;
  const details = document.createElement("details");
  details.id = "alerts-details";
  details.className = "alerts-details";
  details.open = true;
  details.innerHTML = `
    <summary>
      <span class="alerts-title">Service alerts</span>
      <span class="alerts-count" id="alerts-count" data-status="loading">loading…</span>
    </summary>
    <p class="alerts-empty" id="alerts-empty" data-status="loading" hidden></p>
    <div class="alerts-lines" id="alerts-lines" role="group" aria-label="Lines with active alerts"></div>
    <ul class="alerts-list" id="alerts-list" hidden></ul>
    <div class="alerts-foot" id="alerts-foot"></div>`;
  host.appendChild(details);
  // One delegated listener on the persistent <details>: every render replaces the
  // buttons inside it via innerHTML, but this element is created once, right here.
  details.addEventListener("click", handleAlertsClick);
}

// Single entry point for the boot sequence in app.js. Builds the DOM once, fetches
// immediately so the section has real content on first paint, then polls.
function initAlertsBanner() {
  buildAlertsSection();
  fetchAlerts();
  setInterval(fetchAlerts, ALERTS_POLL_MS);
}
