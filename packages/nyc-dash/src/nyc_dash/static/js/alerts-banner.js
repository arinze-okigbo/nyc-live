/*
 * Line status board: every known line grouped by its status right now (suspended,
 * delays, service change, planned work, good service; worst first), and below it the
 * alerts themselves -- the disruptions in effect by default, every alert grouped by
 * line once expanded, or one line's alerts once its bullet is selected. This feed
 * (mta_subway_alerts) is route-level, not point-located, so it is never drawn as map
 * pins: the map cue is the selected line's route, brought forward over the rest.
 *
 * It is not part of FEEDS/STREAM_KEYS and is not pushed over /api/stream; this module
 * fetches and polls it on its own slower cadence.
 *
 * Depends on: utils.js (el, escapeHtml, nyClock, feedStateMarkHtml), icons.js (icon), map-layers.js
 * (ROUTE_COLORS, renderLayers), state.js (highlightedRoute, which this module writes and
 * map-layers.js's subwayShapesLayer() reads; state, for the running lines),
 * status-panel.js (renderNowSummary, called at runtime only). Exposes
 * initAlertsBanner(), which app.js's boot sequence calls, and alertsBoardSummary() /
 * refreshBoardIfRoutesChanged() for status-panel.js.
 */

// Alerts change far less often than train positions, so this polls on its own cadence.
const ALERTS_POLL_MS = 60000;
// 400: 201 active were observed live on 2026-12-17 (200 was already a cap), and the
// board's statuses are only as complete as the page. Kept
// as a real cap rather than "no limit" so an extreme incident still degrades honestly
// (see truncationNoticeHtml) instead of an unbounded fetch/render.
const ALERTS_ENDPOINT = "/api/mta_subway_alerts?limit=400";

// Latest alerts shown before "Show all".
const ALERTS_PREVIEW_COUNT = 3;

// Matches subwayLayer()'s fallback for a route_id it doesn't recognise.
// Neutral grey, not the amber accent (reserved for live and selection).
const DEFAULT_ROUTE_COLOR = [176, 184, 196];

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

// The MTA's published bullet colours (MTA brand standards), used for the line bullets in
// this panel. map-layers.js's ROUTE_COLORS is the map's palette and nudges J/Z off the
// official brown for chroma; a bullet next to the MTA's own words keeps the MTA's colour.
// The letter is always printed in the bullet, so colour is never the only cue.
const MTA_BULLET_COLORS = {
  "1": [238, 53, 46], "2": [238, 53, 46], "3": [238, 53, 46],
  "4": [0, 147, 60], "5": [0, 147, 60], "6": [0, 147, 60],
  "7": [185, 51, 173],
  A: [0, 57, 166], C: [0, 57, 166], E: [0, 57, 166],
  B: [255, 99, 25], D: [255, 99, 25], F: [255, 99, 25], M: [255, 99, 25],
  G: [108, 190, 69],
  J: [153, 102, 51], Z: [153, 102, 51],
  L: [167, 169, 172],
  N: [252, 204, 10], Q: [252, 204, 10], R: [252, 204, 10], W: [252, 204, 10],
  S: [128, 129, 131],
};

function routeChipColor(route) {
  if (MTA_BULLET_COLORS[route]) return MTA_BULLET_COLORS[route];
  if (typeof ROUTE_COLORS !== "undefined" && ROUTE_COLORS[route]) return ROUTE_COLORS[route];
  // Express variants share their local's colour; the shuttles (GS, FS, H) are the
  // MTA's grey S.
  if (/^[0-9A-Z]X$/.test(route) && MTA_BULLET_COLORS[route[0]]) return MTA_BULLET_COLORS[route[0]];
  if (route === "GS" || route === "FS" || route === "H") return MTA_BULLET_COLORS.S;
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
  return `<span class="route-chip${cls}" style="${routeStyle(route)}" title="${escapeHtml(
    `${route} line`
  )}">${escapeHtml(route)}</span>`;
}

// A line's button on the status board: its bullet, nothing else (the group it sits in
// already says its status). Clicking selects that line (its alerts below, its route
// highlighted on the map). The counts live in the title, not on the bullet.
function routeButtonHtml(route, line) {
  const active = route === highlightedRoute;
  const total = line ? line.alerts.length : 0;
  const detail = total
    ? `${total} alert${total === 1 ? "" : "s"} on the ${route}`
    : `No alerts on the ${route}`;
  return `<button type="button" class="route-chip route-button${active ? " route-chip--active" : ""}" data-route="${escapeHtml(
    route
  )}" aria-pressed="${active ? "true" : "false"}" title="${escapeHtml(
    `${detail}: show them and highlight the route`
  )}" style="${routeStyle(route)}">${escapeHtml(route)}</button>`;
}

// The one write site for the shared `highlightedRoute` (state.js): selecting the
// already-selected line clears it, any other line replaces it. Re-renders the list, then
// asks map-layers.js to rebuild -- subwayShapesLayer()'s data hasn't changed, only the
// highlight, so without this call the map would stay stale until the next refresh.
function selectRoute(route) {
  highlightedRoute = highlightedRoute === route ? null : route;
  if (lastAlertsEnvelope) renderAlertsBody(lastAlertsEnvelope);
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
    if (lastAlertsEnvelope) renderAlertsBody(lastAlertsEnvelope);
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

// -- Line status board ----------------------------------------------------------
//
// Each line's status is the worst of its alerts that are in effect right now.
//
// What the data supports (inspected live, 2026-12-17, 200 active alerts): the adapter
// maps GTFS-rt `effect`, but the MTA leaves it unset on every subway alert (effect was
// null on 200 of 200). So the classifier uses, in order:
//   1. `effect`, whenever upstream sets it (NO_SERVICE -> suspended; SIGNIFICANT_DELAYS /
//      REDUCED_SERVICE -> delays; anything else -> service change);
//   2. the MTA's own planned-work kind, which its alert ids carry
//      ("lmm:planned_work:37140" vs "lmm:alert:280922:25");
//   3. the active period (active_from / active_until) to split "in effect now" from
//      "upcoming";
//   4. the rider-facing header the MTA writes ("No [L] between ...", "... suspended",
//      "... running with delays"), for suspensions and delays only.
// Anything unplanned, in effect and neither a suspension nor a delay is a service change.
// Planned work in effect is "Planned work" (see classifyAlert for why a planned
// suspension is not promoted); upcoming planned work does not change a line's status
// today, and is counted as planned.
const LINE_STATUS = {
  suspended: { rank: 0, label: "Suspended" },
  delays: { rank: 1, label: "Delays" },
  change: { rank: 2, label: "Service change" },
  planned: { rank: 3, label: "Planned work" },
  good: { rank: 4, label: "Good service" },
};
const LINE_STATUS_ORDER = ["suspended", "delays", "change", "planned", "good"];

const EFFECT_STATUS = {
  NO_SERVICE: "suspended",
  SIGNIFICANT_DELAYS: "delays",
  REDUCED_SERVICE: "delays",
};

// "No [L] between ...", "[A] trains are suspended", "no trains running between ...".
const SUSPENSION_TEXT =
  /\bsuspended\b|^\s*no \[[0-9A-Z]{1,3}\]|\bno (?:\[[0-9A-Z]{1,3}\] )?(?:train )?(?:service|trains)\b|\bnot running\b/i;
const PARTIAL_TEXT = /\bbetween\b/i;
const DELAY_TEXT = /\bdelay/i;

function isPlannedWork(record) {
  return typeof record.id === "string" && record.id.includes(":planned_work:");
}

/** Classify one alert at `nowMs`. Returns { status, inEffect, upcoming, planned, partial,
 * suspension }:
 * `status` is a LINE_STATUS key when the alert is in effect, else null. */
function classifyAlert(record, nowMs) {
  const from = record.active_from ? Date.parse(record.active_from) : NaN;
  const until = record.active_until ? Date.parse(record.active_until) : NaN;
  const started = !Number.isFinite(from) || from <= nowMs;
  const ended = Number.isFinite(until) && until <= nowMs;
  const planned = isPlannedWork(record);
  const text = `${record.header || ""}`;
  const effect = record.effect || null;
  const suspension = EFFECT_STATUS[effect] === "suspended" || SUSPENSION_TEXT.test(text);
  const partial = suspension && PARTIAL_TEXT.test(text);
  const inEffect = started && !ended;
  const upcoming = !started;
  let status = null;
  if (inEffect) {
    // Planned work stays "planned" even when its text is a suspension: the feed collapses
    // its active periods to one first-start..last-end span (an "Overnight [3] is
    // suspended" item reads as in effect at 10 PM), so claiming it suspends the line
    // right now would overstate what the data says. Its tag still names the suspension.
    if (planned) status = "planned";
    else if (suspension) status = "suspended";
    else if (effect && EFFECT_STATUS[effect]) status = EFFECT_STATUS[effect];
    else if (!effect && DELAY_TEXT.test(text)) status = "delays";
    else status = "change";
  }
  return { status, inEffect, upcoming, planned, partial, suspension };
}

/** Per-line status from an alerts envelope plus every line known to be running.
 * Returns { lines: Map(route -> {status, partial, alerts, inEffect, upcoming}),
 *           groups: [{status, label, routes}], counts }. */
function lineStatusBoard(records, knownRoutes, nowMs) {
  const lines = new Map();
  const ensure = (route) => {
    if (!lines.has(route)) {
      lines.set(route, { status: "good", partial: true, alerts: [], inEffect: 0, upcoming: 0 });
    }
    return lines.get(route);
  };
  for (const route of knownRoutes || []) ensure(route);
  let plannedAlerts = 0;
  let inEffectAlerts = 0;
  for (const record of records) {
    const c = classifyAlert(record, nowMs);
    if (c.planned) plannedAlerts += 1;
    if (c.inEffect) inEffectAlerts += 1;
    for (const route of alertRoutes(record)) {
      const line = ensure(route);
      line.alerts.push({ record, c });
      if (c.inEffect) line.inEffect += 1;
      if (c.upcoming) line.upcoming += 1;
      if (!c.status) continue;
      const worse = LINE_STATUS[c.status].rank < LINE_STATUS[line.status].rank;
      if (worse) {
        line.status = c.status;
        line.partial = c.partial;
      } else if (c.status === line.status && c.status === "suspended" && !c.partial) {
        line.partial = false;
      }
    }
  }
  const groups = LINE_STATUS_ORDER.map((status) => {
    const routes = [...lines.entries()]
      .filter(([, line]) => line.status === status)
      .map(([route]) => route)
      .sort(compareRoutes);
    let label = LINE_STATUS[status].label;
    if (status === "suspended" && routes.every((r) => lines.get(r).partial)) label = "Part suspended";
    return { status, label, routes };
  }).filter((g) => g.routes.length);
  const linesIn = (status) => groups.find((g) => g.status === status)?.routes.length || 0;
  return {
    lines,
    groups,
    counts: {
      suspended: linesIn("suspended"),
      delays: linesIn("delays"),
      change: linesIn("change"),
      planned: linesIn("planned"),
      good: linesIn("good"),
      plannedAlerts,
      inEffectAlerts,
    },
  };
}

// Every line the dashboard knows is running: the live trains' route ids. Lines only ever
// come from data (alerts or trains), never from a hard-coded list of "all lines".
function knownRunningRoutes() {
  if (typeof state === "undefined" || !state.get) return [];
  const entry = state.get("subway_arrivals");
  const env = entry && entry.envelope;
  if (!env || env.status === "error" || !Array.isArray(env.records)) return [];
  return [...new Set(env.records.map((r) => r.route_id).filter(Boolean))];
}

/** The "Right now" tile's numbers (status-panel.js), or null before the first fetch. */
function alertsBoardSummary() {
  if (!lastAlertsEnvelope || lastAlertsEnvelope.status === "error") return null;
  return lineStatusBoard(lastAlertsEnvelope.records, knownRunningRoutes(), Date.now()).counts;
}

// hh:mm in New York time (the hero clock's zone, whatever the reader's own), with the
// date when it isn't today there. Planned work routinely starts days out.
const ALERT_DAY_FORMAT = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  weekday: "short",
  month: "short",
  day: "numeric",
});
function alertClock(ms, nowMs) {
  const d = new Date(ms);
  const time = NY_CLOCK_MINUTES.format(d);
  if (NY_DAY_KEY.format(new Date(nowMs)) === NY_DAY_KEY.format(d)) return time;
  return `${ALERT_DAY_FORMAT.format(d)} ${time}`;
}

function alertWhenLabel(record, nowMs) {
  const from = record.active_from ? Date.parse(record.active_from) : NaN;
  const until = record.active_until ? Date.parse(record.active_until) : NaN;
  const parts = [];
  if (Number.isFinite(from)) parts.push(`${from > nowMs ? "starts" : "since"} ${alertClock(from, nowMs)}`);
  if (Number.isFinite(until)) parts.push(`until ${alertClock(until, nowMs)}`);
  return parts.join(" · ") || "no active period given";
}

function alertStatusTag(c) {
  if (c.planned) {
    const what = c.partial ? "part suspension" : c.suspension ? "suspension" : "";
    const when = c.upcoming ? "Upcoming" : "Planned";
    return `<span class="alert-tag" data-line-status="planned">${when}${what ? ` · ${what}` : ""}</span>`;
  }
  if (c.status) {
    const label = c.status === "suspended" && c.partial ? "Part suspended" : LINE_STATUS[c.status].label;
    return `<span class="alert-tag" data-line-status="${c.status}">${label}</span>`;
  }
  if (c.upcoming) return `<span class="alert-tag" data-line-status="upcoming">Upcoming</span>`;
  return `<span class="alert-tag" data-line-status="ended">Ended</span>`;
}

function alertItemHtml(alertRecord, nowMs = Date.now()) {
  const routes = alertRoutes(alertRecord);
  const header = alertRecord.header || "";
  const c = classifyAlert(alertRecord, nowMs);
  // When the header already names every affected line as an inline bullet, a second
  // column of the same bullets is noise; it is kept only when it adds a line.
  const allInline = routes.length && routes.every((r) => header.includes(`[${r}]`));
  const bullets = allInline
    ? ""
    : routes.length
    ? routes.map((r) => routeBulletHtml(r)).join("")
    : `<span class="route-chip route-chip--none">?</span>`;
  const updated = nyClock(alertRecord.updated_at, { seconds: false });
  const attribution = `MTA · ${alertWhenLabel(alertRecord, nowMs)}${updated ? ` · updated ${updated}` : ""}`;
  const description = (alertRecord.description || "").trim();
  const more =
    description && description !== header.trim()
      ? `<details class="alert-more"><summary>MTA details</summary><p class="alert-description">${alertHeaderHtml(
          description
        )}</p></details>`
      : "";
  return `<li class="alert-item" data-line-status="${c.status || (c.upcoming ? "upcoming" : "ended")}">
    ${bullets ? `<div class="alert-routes">${bullets}</div>` : ""}
    <div class="alert-body">
      <div class="alert-header">${alertHeaderHtml(alertRecord.header)}</div>
      <div class="alert-meta">${alertStatusTag(c)}<span class="alert-attrib">${escapeHtml(attribution)}</span></div>
      ${more}
    </div>
  </li>`;
}

// The MTA publishes one multi-line incident as several alerts, one per route, with the
// same text ("lmm:alert:280922:25" on the A, ":26" on the C). Listed once.
function alertTextKey(record) {
  return `${record.header || ""}|${record.active_from || ""}`;
}

function dedupeByText(records) {
  const seen = new Set();
  return records.filter((r) => {
    const key = alertTextKey(r);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

// Worst status first, then in effect before upcoming, then most recently started.
function sortedForReading(records, nowMs) {
  const key = (r) => {
    const c = classifyAlert(r, nowMs);
    return c.status ? LINE_STATUS[c.status].rank : c.upcoming ? 5 : 6;
  };
  return [...records].sort((a, b) => {
    const byStatus = key(a) - key(b);
    if (byStatus) return byStatus;
    const startedA = a.active_from ? Date.parse(a.active_from) : -Infinity;
    const startedB = b.active_from ? Date.parse(b.active_from) : -Infinity;
    return key(a) === 5 ? startedA - startedB : startedB - startedA;
  });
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
  return envelope.status === "stale" ? ` · stale, last good ${nyClock(envelope.fetched_at) || "time unknown"}` : "";
}

function renderAlertsError(envelope) {
  window.linesNotGood = null;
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

// layout.js badges the Alerts tab with window.linesNotGood: lines disrupted right now
// (suspended, delayed or changed), the same number as the "Lines disrupted" tile.
// Planned work is listed on the board but not badged. null when there is no board.
function publishLinesNotGood(board) {
  const c = board.counts;
  window.linesNotGood = c.suspended + c.delays + c.change;
  document.dispatchEvent(new Event("lines-not-good"));
}

function boardHtml(board) {
  return board.groups
    .map((group) => {
      const n = group.routes.length;
      const buttons = group.routes.map((route) => routeButtonHtml(route, board.lines.get(route))).join("");
      return `<div class="line-group" data-line-status="${group.status}">
        <div class="line-group-head">
          <span class="line-status-dot" aria-hidden="true"></span>
          <span class="line-group-label">${escapeHtml(group.label)}</span>
          <span class="line-group-count">${n} line${n === 1 ? "" : "s"}</span>
        </div>
        <div class="line-group-routes" role="group" aria-label="${escapeHtml(group.label)}">${buttons}</div>
      </div>`;
    })
    .join("");
}

function renderAlertsEmpty(envelope) {
  const nowMs = Date.now();
  const board = lineStatusBoard([], knownRunningRoutes(), nowMs);
  publishLinesNotGood(board);
  setAlertsCount(`0 alerts${staleSuffix(envelope)}`, envelope.status);
  el("alerts-lines").innerHTML = boardHtml(board);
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

// Expanded view: every alert under its line, lines in board order (worst first). An
// alert spanning several lines is listed once, under the first of them; its bullets
// still name every line it affects.
function groupedListHtml(board, nowMs) {
  const seen = new Set();
  let html = "";
  for (const group of board.groups) {
    for (const route of group.routes) {
      const line = board.lines.get(route);
      const records = sortedForReading(
        line.alerts.map((a) => a.record),
        nowMs
      ).filter((r) => !seen.has(alertTextKey(r)));
      if (!records.length) continue;
      records.forEach((r) => seen.add(alertTextKey(r)));
      html += `<li class="alert-group-head">${routeBulletHtml(route)}<span>${escapeHtml(
        lineStatusLabel(line)
      )} · ${line.alerts.length} alert${line.alerts.length === 1 ? "" : "s"}</span></li>`;
      html += records.map((r) => alertItemHtml(r, nowMs)).join("");
    }
  }
  return html;
}

function lineStatusLabel(line) {
  if (line.status === "suspended" && line.partial) return "Part suspended";
  return LINE_STATUS[line.status].label;
}

function renderAlertsList(envelope) {
  const nowMs = Date.now();
  const records = envelope.records;
  const totalCount = totalActiveCount(envelope);
  const board = lineStatusBoard(records, knownRunningRoutes(), nowMs);
  publishLinesNotGood(board);
  const inEffect = board.counts.inEffectAlerts;
  const partial = envelope.truncated && records.length < totalCount;
  const countText = partial
    ? `${totalCount} active (showing ${records.length})`
    : `${totalCount} active · ${inEffect} in effect`;
  setAlertsCount(`${countText}${staleSuffix(envelope)}`, envelope.status);

  // A highlighted line that has dropped off the board clears, so the map is not left
  // emphasising a route the panel no longer explains.
  if (highlightedRoute && !board.lines.has(highlightedRoute)) {
    highlightedRoute = null;
    if (typeof renderLayers === "function") renderLayers();
  }

  el("alerts-lines").innerHTML = boardHtml(board);

  const list = el("alerts-list");
  const foot = el("alerts-foot");
  if (highlightedRoute) {
    const line = board.lines.get(highlightedRoute);
    const lineAlerts = sortedForReading(
      line.alerts.map((a) => a.record),
      nowMs
    );
    list.innerHTML = lineAlerts.length
      ? lineAlerts.map((r) => alertItemHtml(r, nowMs)).join("")
      : `<li class="alert-item alert-item--more">No alerts on the ${escapeHtml(highlightedRoute)}: good service.</li>`;
    const upcoming = line.upcoming ? ` · ${line.upcoming} upcoming` : "";
    foot.innerHTML = `<span class="alerts-foot-label">${routeBulletHtml(highlightedRoute)} ${escapeHtml(
      lineStatusLabel(line)
    )}${upcoming}</span>
      <button type="button" class="alerts-toggle" data-alerts-clear>Clear</button>`;
  } else if (alertsExpanded) {
    list.innerHTML =
      groupedListHtml(board, nowMs) +
      sortedForReading(
        records.filter((r) => !alertRoutes(r).length),
        nowMs
      )
        .map((r) => alertItemHtml(r, nowMs))
        .join("") +
      truncationNoticeHtml(envelope, records.length, totalCount);
    foot.innerHTML = `<button type="button" class="alerts-toggle" data-alerts-toggle aria-expanded="true">Show fewer</button>`;
  } else {
    // Collapsed: only what is disrupting service right now (planned work in effect is on
    // the board already; its alert text is one click away).
    const now = sortedForReading(
      dedupeByText(records).filter((r) => {
        const c = classifyAlert(r, nowMs);
        return c.status && c.status !== "planned";
      }),
      nowMs
    );
    list.innerHTML = now.slice(0, ALERTS_PREVIEW_COUNT).map((r) => alertItemHtml(r, nowMs)).join("");
    const label = now.length
      ? `${Math.min(now.length, ALERTS_PREVIEW_COUNT)} of ${now.length} disruptions now`
      : "No unplanned disruptions now";
    foot.innerHTML = `<span class="alerts-foot-label">${label}</span>
      <button type="button" class="alerts-toggle" data-alerts-toggle aria-expanded="false">All ${totalCount} by line</button>`;
  }
  list.classList.toggle("is-expanded", Boolean(highlightedRoute) || alertsExpanded);
  list.hidden = !list.innerHTML.trim();
  el("alerts-empty").hidden = true;
}

// Kept so selectRoute() can re-render without waiting for the next poll, and so the
// "Right now" summary (status-panel.js) can read the alert count.
let lastAlertsEnvelope = null;

// The board lists every running line, and those come from the trains envelope, which
// usually lands after the first alerts fetch. Re-render only when that set changes.
let boardRoutesSignature = "";
function refreshBoardIfRoutesChanged() {
  const signature = knownRunningRoutes().sort().join(",");
  if (signature === boardRoutesSignature) return;
  boardRoutesSignature = signature;
  if (lastAlertsEnvelope && lastAlertsEnvelope.status !== "error") renderAlertsBody(lastAlertsEnvelope);
}

function renderAlerts(envelope) {
  lastAlertsEnvelope = envelope;
  renderAlertsBody(envelope);
  if (typeof renderNowSummary === "function") renderNowSummary();
  document.dispatchEvent(new Event("alerts-updated"));
}

/** What the Now tab's answers (insights.js) read from the alerts feed, or null before the
 * first fetch. `disruptions`: unplanned alerts in effect now, worst first, one per text;
 * `startedWithin(ms)`: those whose active period began in the last `ms`. */
function alertsAnswerSnapshot() {
  const envelope = lastAlertsEnvelope;
  if (!envelope) return null;
  if (envelope.status === "error") return { envelope, disruptions: [], lines: [], startedWithin: () => [] };
  const nowMs = Date.now();
  const board = lineStatusBoard(envelope.records, knownRunningRoutes(), nowMs);
  const disrupted = (r) => {
    const c = classifyAlert(r, nowMs);
    return Boolean(c.status && c.status !== "planned");
  };
  const disruptions = sortedForReading(dedupeByText(envelope.records).filter(disrupted), nowMs).map(
    (record) => ({ record, c: classifyAlert(record, nowMs) })
  );
  const lines = board.groups
    .filter((g) => g.status === "suspended" || g.status === "delays" || g.status === "change")
    .flatMap((g) => g.routes.map((route) => ({ route, status: g.status, label: g.label })));
  const startedWithin = (ms) =>
    sortedForReading(
      dedupeByText(envelope.records).filter((r) => {
        const from = r.active_from ? Date.parse(r.active_from) : NaN;
        return Number.isFinite(from) && from <= nowMs && nowMs - from <= ms && classifyAlert(r, nowMs).inEffect;
      }),
      nowMs
    );
  return { envelope, disruptions, lines, startedWithin, counts: board.counts };
}

// The provenance line under the board: who said it, when we fetched it, and its state.
function renderAlertsSource(envelope) {
  const node = el("alerts-source");
  if (!node) return;
  const fetched = nyClock(envelope.fetched_at);
  const kind = envelope.error ? envelope.error.kind : null;
  let when = fetched ? `as of ${fetched}` : "not fetched yet";
  if (envelope.status === "stale") when = `last good ${fetched || "unknown"}`;
  if (envelope.status === "error") when = envelope.error ? envelope.error.message : "unavailable";
  node.innerHTML = `${feedStateMarkHtml(envelope.status, kind)}<span>Source: MTA subway service alerts (GTFS-rt), verbatim · ${escapeHtml(
    when
  )}</span>`;
}

function renderAlertsBody(envelope) {
  renderAlertsSource(envelope);
  if (envelope.status === "error") {
    renderAlertsError(envelope);
  } else if (!envelope.records.length) {
    renderAlertsEmpty(envelope);
  } else {
    renderAlertsList(envelope);
  }
}

async function fetchAlerts() {
  // WCAG 2.2.2: while updates are paused (hero.js), the alerts stay as they were.
  if (typeof updatesPaused !== "undefined" && updatesPaused) return;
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
      <span class="alerts-title">Line status</span>
      <span class="alerts-count" id="alerts-count" data-status="loading">loading…</span>
    </summary>
    <p class="alerts-empty" id="alerts-empty" data-status="loading" hidden></p>
    <div class="alerts-lines" id="alerts-lines" role="group" aria-label="Line status"></div>
    <ul class="alerts-list" id="alerts-list" hidden></ul>
    <div class="alerts-foot" id="alerts-foot"></div>
    <p class="alerts-source answer-source" id="alerts-source"></p>`;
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
