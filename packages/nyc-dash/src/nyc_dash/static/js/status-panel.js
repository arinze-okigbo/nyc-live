/*
 * The sidebar: the "Right now" summary, the per-feed layer list (switch + status dot +
 * age + count), and the header's live-status chip. Everything here reads
 * envelope.status and nothing else -- see the degradation rules in data-sync.js.
 *
 * Depends on: utils.js (el, hhmmss, escapeHtml), state.js (state), map-layers.js (FEEDS,
 * renderLayers, located, subwayTrains, aqiColor, aqiBand, hiddenAtCurrentZoom),
 * alerts-banner.js (lastAlertsEnvelope, totalActiveCount).
 */

// Pictogram + accent colour for each layer row, matching that layer's map colour (see
// map-layers.js). Continuous ramps and categorical layers pick one representative stop
// from their own palette rather than inventing a new hue.
const LAYER_ICON = {
  subway_arrivals: { icon: "subway", color: "#f4d35e" }, // ROUTE_COLORS fallback
  density: { icon: "density", color: "#f2994a" }, // mid-stop of the heatmap's warm ramp
  nyc_311: { icon: "nyc_311", color: "#d03b3b" }, // STATUS_CRITICAL
  citibike: { icon: "citibike", color: "#72a8e2" }, // mid-stop of the bike ramp
  dot_cameras: { icon: "dot_cameras", color: "#8d99ae" },
  dohmh_inspections: { icon: "dohmh_inspections", color: "#2ecc71" }, // GRADE_A
  mta_bus: { icon: "bus", color: "#f4d35e" }, // ROUTE_COLORS fallback, same as subway
  ny511_events: { icon: "incident", color: "#d97f24" }, // GRADE_B amber
  mta_elevator_outages: { icon: "elevator", color: "#ef476f" }, // GRADE_C
  air_quality: { icon: "air_quality", color: "#8d99ae" },
};

function layerIconHtml(key) {
  const spec = LAYER_ICON[key];
  if (!spec) return "";
  return icon(spec.icon, `layer-marker layer-marker-${key}`);
}

// How often the relative ages ("12s", "4m") re-render between data arrivals. Ages are
// computed from each envelope's own fetched_at, never from when the page received it.
const AGE_TICK_MS = 5000;

function buildPanel() {
  const list = el("layers");
  for (const feed of FEEDS) {
    const li = document.createElement("li");
    li.id = `layer-${feed.key}`;
    li.className = "layer-row";
    li.dataset.status = "loading";
    li.innerHTML = `
      <div class="layer-head">
        <input type="checkbox" role="switch" id="toggle-${feed.key}" ${feed.defaultVisible ? "checked" : ""} />
        <label for="toggle-${feed.key}">${layerIconHtml(feed.key)}<span class="layer-name">${escapeHtml(
          feed.label
        )}</span></label>
        <span class="layer-age" id="age-${feed.key}"></span>
        <span class="pill" id="pill-${feed.key}" data-status="loading">loading…</span>
      </div>
      <div class="layer-sub">
        <span class="detail" id="detail-${feed.key}"></span>
        <span class="layer-hint" id="hint-${feed.key}" hidden>zoom in to see</span>
      </div>`;
    list.appendChild(li);
    li.classList.toggle("is-on", feed.defaultVisible);
    state.set(feed.key, { envelope: null, visible: feed.defaultVisible });
    el(`toggle-${feed.key}`).addEventListener("change", (ev) => {
      state.get(feed.key).visible = ev.target.checked;
      li.classList.toggle("is-on", ev.target.checked);
      refreshZoomHints();
      renderLayers();
    });
    // Flash animation is CSS-driven (see .pill.flash in layers-panel.css); this just
    // clears the class once it finishes so the same pill can flash again later.
    el(`pill-${feed.key}`).addEventListener("animationend", (ev) => {
      if (ev.animationName === "pill-flash") ev.target.classList.remove("flash");
    });
  }
  setInterval(refreshAges, AGE_TICK_MS);
}

// "zoom in to see" on a switched-on layer that its city-tier form holds back (cameras,
// restaurant grades), so a layer is never silently blank. Called on toggle and whenever
// renderLayersNow crosses a zoom-tier boundary.
function refreshZoomHints() {
  for (const feed of FEEDS) {
    const hint = el(`hint-${feed.key}`);
    if (!hint) continue;
    const entry = state.get(feed.key);
    const usable = entry && entry.envelope && entry.envelope.status !== "error";
    hint.hidden = !(entry && entry.visible && usable && hiddenAtCurrentZoom(feed));
  }
}

/** Compact relative age of an ISO timestamp: "now", "12s", "4m", "2h", "3d". */
function ageLabel(iso) {
  if (!iso) return "";
  const ms = Date.now() - Date.parse(iso);
  if (!Number.isFinite(ms)) return "";
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 10) return "now";
  if (s < 60) return `${s}s`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.round(m / 60);
  if (h < 48) return `${h}h`;
  return `${Math.round(h / 24)}d`;
}

/** The age text for one envelope, by status: fresh "12s ago", stale "stale · 4m",
 * error "error". The exact time is in the element's title. */
function freshnessLabel(envelope) {
  if (!envelope) return "";
  if (envelope.status === "error") return "error";
  const age = ageLabel(envelope.fetched_at);
  if (envelope.status === "stale") return age ? `stale · ${age}` : "stale";
  return age === "now" ? "just now" : age ? `${age} ago` : "";
}

function refreshAges() {
  for (const feed of FEEDS) {
    const entry = state.get(feed.key);
    const node = el(`age-${feed.key}`);
    if (!node || !entry || !entry.envelope) continue;
    node.textContent = freshnessLabel(entry.envelope);
  }
  renderNowSummary();
}

// Pulses a pill briefly when its status category actually flips (fresh<->stale<->error),
// not on every poll tick that merely refreshes the same status with new numbers.
// See .pill.flash in layers-panel.css, which no-ops under prefers-reduced-motion.
function flashPill(pill) {
  pill.classList.remove("flash");
  void pill.offsetWidth; // restart the animation if a flash is already mid-flight
  pill.classList.add("flash");
}

// Plain-language summary for the ErrorKinds whose raw message tends to carry upstream
// jargon (dataset ids, SQL-shaped filters, raw HTTP bodies) -- the raw message moves to
// the element's title instead (still surfaced in the UI, just not the primary text).
// NOT_CONFIGURED and INTERNAL are deliberately absent: their messages are already plain
// English (e.g. density's "run `just vision run`" hint).
const ERROR_KIND_SUMMARY = {
  upstream_http: "upstream rejected the request",
  upstream_timeout: "upstream is slow to respond",
  upstream_parse: "upstream data looks wrong right now",
  rate_limited: "rate-limited by the upstream",
  not_found: "upstream endpoint not found",
};

// When the API capped this feed at the page size we asked for, `records.length` is the
// page, not the city. The envelope says so itself (`truncated`, plus
// `total_before_filter`; see Envelope in contracts.py), so the count gets an explicit
// "N of M loaded" rather than letting the page pass for the total.
function truncationNote(envelope) {
  if (!envelope.truncated || typeof envelope.total_before_filter !== "number") return "";
  const loaded = envelope.records.length;
  const total = envelope.total_before_filter;
  if (loaded >= total) return "";
  return ` · ${loaded.toLocaleString()} of ${total.toLocaleString()} loaded (page limit)`;
}

// The 311 row counts what the city clusters count. map-layers.js publishes
// window.nyc311GridInfo = { source: "grid" | "page", total, located, shown, ... } and
// calls setPill("nyc_311", ...) when it changes. "grid" bins every request the adapter
// holds server-side; "page" clusters only the loaded page, so it says "N of M".
// Returns null (the layer's own count is used) when the map lane has published nothing.
function nyc311RowText() {
  const info = typeof window !== "undefined" ? window.nyc311GridInfo : null;
  if (!info || typeof info.total !== "number") return null;
  const total = info.total.toLocaleString();
  // At street zooms the map draws individual dots, not clusters.
  const how = info.clustered === false ? "on map" : "clustered";
  if (info.source === "grid") return `${total} requests (all), ${how}`;
  const shown = typeof info.shown === "number" ? info.shown.toLocaleString() : null;
  if (shown === null || info.shown >= info.total) return `${total} requests, ${how}`;
  return `showing ${shown} of ${total} requests, ${how}`;
}

function setPill(key, envelope) {
  const pill = el(`pill-${key}`);
  const detail = el(`detail-${key}`);
  if (!pill) return;
  const feed = FEEDS.find((f) => f.key === key);
  const row = el(`layer-${key}`);
  const age = el(`age-${key}`);
  const previousStatus = pill.dataset.status;
  pill.dataset.status = envelope.status;
  detail.dataset.status = envelope.status;
  if (row) row.dataset.status = envelope.status;
  if (age) {
    age.textContent = freshnessLabel(envelope);
    age.title = envelope.fetched_at ? `fetched ${hhmmss(envelope.fetched_at)}` : "";
  }
  if (previousStatus && previousStatus !== "loading" && previousStatus !== envelope.status) {
    flashPill(pill);
  }
  refreshZoomHints();
  if (envelope.status === "error") {
    pill.textContent = "error";
    const err = envelope.error;
    const summary = err && ERROR_KIND_SUMMARY[err.kind];
    detail.textContent = summary || (err ? err.message : "feed unavailable");
    detail.title = summary && err ? err.message : "";
    return;
  }
  const gridText = key === "nyc_311" ? nyc311RowText() : null;
  const counted =
    gridText ||
    (feed && feed.count ? feed.count(envelope) : `${envelope.records.length} records`) +
      truncationNote(envelope);
  if (envelope.status === "stale") {
    pill.textContent = "stale";
    const err = envelope.error;
    const summary = err && ERROR_KIND_SUMMARY[err.kind];
    const why = err ? ` · ${summary || err.message}` : "";
    detail.textContent = `last good ${hhmmss(envelope.fetched_at)} · ${counted}${why}`;
    detail.title = summary && err ? err.message : "";
    return;
  }
  detail.title = `fetched ${hhmmss(envelope.fetched_at)}`;
  pill.textContent = "fresh";
  detail.textContent = counted;
}

// The header's one status chip: stream mode (connection-badge, data-sync.js) plus how
// many registered feeds are healthy right now. The per-feed breakdown is its title.
function applyHealth(payload) {
  const counts = { fresh: 0, stale: 0, error: 0, never_fetched: 0 };
  const feeds = payload.feeds || [];
  for (const feed of feeds) {
    counts[feed.status] = (counts[feed.status] || 0) + 1;
  }
  const badge = el("health-badge");
  const bad = counts.error;
  badge.dataset.status = bad || counts.stale ? (counts.fresh ? "stale" : "error") : "fresh";
  // Only feeds something has asked for: a registered feed nothing on this page reads
  // stays never_fetched, and counting it would make "11/22" look like half the city is down.
  const parts = [`${counts.fresh} feeds fresh`];
  if (counts.stale) parts.push(`${counts.stale} stale`);
  if (bad) parts.push(`${bad} down`);
  badge.textContent = parts.join(" · ");
  badge.title = feeds
    .map((f) => `${f.feed}: ${f.status}${f.last_error ? ` (${f.last_error.message})` : ""}`)
    .join("\n");
}

// -- "Right now" summary --------------------------------------------------------
//
// Four tiles, each driven by one or two envelopes already in memory (no extra fetch).
// A tile shows its feed's state exactly like a layer row does: fresh (age), stale (age,
// in the stale colour), or error (the message, no number). "–" is the loading state.

let lastWeatherEnvelope = null;

function setNowTile(id, { status, value, meta, age, title }) {
  const tile = el(`now-${id}`) || (id === "weather" ? el("weather-badge") : null);
  if (!tile) return;
  tile.dataset.status = status;
  const valueNode = el(`now-${id}-value`);
  const metaNode = el(`now-${id}-meta`);
  if (valueNode) valueNode.innerHTML = value;
  if (metaNode) metaNode.innerHTML = meta;
  let ageNode = tile.querySelector(".now-age");
  if (!ageNode) {
    ageNode = document.createElement("span");
    ageNode.className = "now-age";
    tile.appendChild(ageNode);
  }
  ageNode.textContent = age || "";
  if (title !== undefined) tile.title = title;
}

function errorText(envelope) {
  const err = envelope && envelope.error;
  if (!err) return "feed unavailable";
  return ERROR_KIND_SUMMARY[err.kind] || err.message;
}

function nowTileFor(id, envelope, render) {
  if (!envelope) return;
  if (envelope.status === "error") {
    setNowTile(id, {
      status: "error",
      value: "–",
      meta: escapeHtml(errorText(envelope)),
      age: "unavailable",
      title: envelope.error ? envelope.error.message : "",
    });
    return;
  }
  const { value, meta } = render(envelope);
  setNowTile(id, {
    status: envelope.status,
    value,
    meta,
    age: freshnessLabel(envelope),
    title: envelope.fetched_at ? `fetched ${hhmmss(envelope.fetched_at)}` : "",
  });
}

function renderNowSummary() {
  const subway = state.get("subway_arrivals");
  nowTileFor("trains", subway && subway.envelope, (env) => {
    const trains = subwayTrains(env.records);
    const lines = new Set(trains.map((t) => t.route_id)).size;
    const partial = truncationNote(env) ? " · partial" : "";
    return { value: trains.length.toLocaleString(), meta: `on ${lines} lines${partial}` };
  });

  if (typeof lastAlertsEnvelope !== "undefined" && lastAlertsEnvelope) {
    if (typeof refreshBoardIfRoutesChanged === "function") refreshBoardIfRoutesChanged();
    nowTileFor("alerts", lastAlertsEnvelope, alertsTileContent);
  }

  const bikes = state.get("citibike");
  nowTileFor("bikes", bikes && bikes.envelope, (env) => {
    const total = env.records.reduce((sum, r) => sum + (r.bikes_available || 0), 0);
    const docks = env.records.length.toLocaleString();
    const of =
      env.truncated && typeof env.total_before_filter === "number"
        ? ` of ${env.total_before_filter.toLocaleString()}`
        : "";
    return { value: total.toLocaleString(), meta: `at ${docks}${of} docks` };
  });

  renderWeatherTile();
}

// The alerts tile counts lines, not alert records: "2 lines delayed now · 168 planned".
// The line statuses come from alerts-banner.js's classifier (see its header for what the
// MTA data does and does not distinguish). A capped page makes every count a floor.
function alertsTileContent(env) {
  const counts = typeof alertsBoardSummary === "function" ? alertsBoardSummary() : null;
  const label = el("now-alerts") && el("now-alerts").querySelector(".now-label");
  if (label) label.textContent = "Lines disrupted";
  if (!counts) {
    return { value: totalActiveCount(env).toLocaleString(), meta: "alerts" };
  }
  const disrupted = counts.suspended + counts.delays + counts.change;
  const parts = [];
  if (counts.suspended) parts.push(`${counts.suspended} suspended`);
  if (counts.delays) parts.push(`${counts.delays} delayed`);
  if (counts.change) parts.push(`${counts.change} changed`);
  if (!parts.length) parts.push("good service");
  const partial = env.truncated ? " · partial" : "";
  const planned = `${counts.plannedAlerts.toLocaleString()} planned`;
  return {
    value: disrupted.toLocaleString(),
    meta: `${parts.join(", ")} now · ${planned}${partial}`,
  };
}

function aqiSummaryHtml() {
  const entry = state.get("air_quality");
  const env = entry && entry.envelope;
  if (!env) return "";
  if (env.status === "error") return `<span class="now-aqi" data-status="error">AQI unavailable</span>`;
  const values = env.records.map((r) => r.us_aqi).filter((v) => v != null);
  if (!values.length) return "";
  // The worst reading in the city, not an average: an average of five stations would be
  // a number no station measured.
  const worst = Math.max(...values);
  const [r, g, b] = aqiColor(worst);
  const stale = env.status === "stale" ? ` · stale ${ageLabel(env.fetched_at)}` : "";
  return `<span class="now-aqi"><span class="now-aqi-dot" style="background:rgb(${r},${g},${b})"></span>AQI ${worst} ${escapeHtml(
    aqiBand(worst)
  )}${stale}</span>`;
}

function renderWeatherTile() {
  const envelope = lastWeatherEnvelope;
  if (!envelope) return;
  if (envelope.status === "error") {
    setNowTile("weather", {
      status: "error",
      value: "–",
      meta: `weather unavailable${aqiSummaryHtml() ? ` · ${aqiSummaryHtml()}` : ""}`,
      age: "unavailable",
    });
    return;
  }
  // Central Park often reports a sky condition with no temperature; the tile then uses
  // the first configured station that measured one and names it, rather than showing a
  // dash for a number another station does have.
  const report =
    envelope.records.find((r) => r.observation && r.observation.temperature_c != null) ||
    envelope.records[0];
  if (!report) {
    setNowTile("weather", {
      status: envelope.status,
      value: "–",
      meta: `no station reported ${aqiSummaryHtml()}`,
      age: freshnessLabel(envelope),
    });
    return;
  }
  const obs = report.observation || {};
  const temp = obs.temperature_c == null ? "–" : `${Math.round(obs.temperature_c)}°C`;
  const sky = obs.text ? escapeHtml(obs.text) : escapeHtml(report.station_name);
  const station = report.station_name
    .replace(/^New York( City)?,\s*/, "")
    .replace(/\s+(International\s+)?Airport$/, "");
  const age = freshnessLabel(envelope);
  setNowTile("weather", {
    status: envelope.status,
    value: `${temp}<span class="now-value-sub">${sky}</span>`,
    meta: aqiSummaryHtml() || escapeHtml(station),
    age: age ? `${station} · ${age}` : station,
  });
}

function applyWeather(envelope) {
  const badge = el("weather-badge");
  badge.dataset.status = envelope.status;
  lastWeatherEnvelope = envelope;
  // Alert urgency is computed over every configured station's WeatherReport, not just
  // the one below that drives the tile's temperature text -- see
  // applyWeatherAlertSeverity's own comment for why.
  applyWeatherAlertSeverity(envelope.records);
  renderWeatherTile();
  if (envelope.status === "error") {
    badge.title = envelope.error ? envelope.error.message : "";
    renderWeatherForecast([]);
    renderWeatherAlerts([]);
    return;
  }
  const report = envelope.records[0];
  if (!report) {
    badge.title = "";
    renderWeatherForecast([]);
    renderWeatherAlerts([]);
    return;
  }
  const obs = report.observation || {};
  badge.title =
    `${report.station_name} · observed ${hhmmss(obs.observed_at)}` +
    (envelope.status === "stale" ? ` · last good ${hhmmss(envelope.fetched_at)}` : "") +
    (envelope.error ? `\n${envelope.error.message}` : "") +
    alertTitleSuffix(envelope.records);
  renderWeatherForecast(report.forecast);
  // Unlike the forecast (primary station only, matches the tile's own temperature),
  // alerts are collected across every record in the envelope -- see comment above.
  renderWeatherAlerts(envelope.records);
}

// -- Weather forecast + alerts popover ---------------------------------------
//
// The weather badge only has room for the current observation, but the backend
// already fetches a fuller NWS forecast (`report.forecast`: a handful of upcoming
// named periods, e.g. "Tonight"/"Tomorrow", each with its own temperature/sky/precip/
// wind) that was previously fetched and silently discarded. Surfaced here as a small
// click-to-toggle popover anchored under the badge, not the badge's `title` tooltip:
// a native tooltip can't hold several periods' worth of distinct fields without
// collapsing into a hard-to-scan wall of plain text, can't be dismissed or reached
// without hovering (awkward on touch), and every other "more detail" affordance in
// this app (the click-detail panel) is already click-driven for the same reasons.
// This popover is self-contained here rather than routed through detail-panel.js,
// which is out of scope for this file and owned/being edited elsewhere right now.
//
// Since extended to also list active `WeatherReport.alerts` (real NWS alerts, e.g. a
// rip current statement) in their own section above the forecast periods -- see the
// "Weather alerts" block further down for the severity-badge and aggregation logic.
const FORECAST_PERIODS_SHOWN = 3;

let weatherForecastPeriods = [];
let weatherAlertEntries = [];
let weatherPopoverEl = null;
let weatherPopoverResizeHandler = null;

function periodTempLabel(period) {
  return period.temperature_c == null ? "—" : `${Math.round(period.temperature_c)}°C`;
}

function weatherPeriodHtml(period) {
  const precip =
    period.precip_probability_pct == null
      ? ""
      : ` · ${Math.round(period.precip_probability_pct)}% precip`;
  const wind = period.wind_speed ? ` · ${escapeHtml(period.wind_speed)} wind` : "";
  return `<li>
    <div class="weather-period-head">
      <span class="weather-period-name">${escapeHtml(period.name)}</span>
      <span class="weather-period-temp">${periodTempLabel(period)}</span>
    </div>
    <p class="weather-period-detail">${escapeHtml(period.short_forecast)}${precip}${wind}</p>
  </li>`;
}

// Anchored with `position: fixed` against the badge's own bounding rect rather than
// nested inside the badge -- `.badge` sets `overflow: hidden` (chrome.css) to ellipsize
// long single-line text, which would silently clip a popover appended as its child.
function positionWeatherPopover() {
  if (!weatherPopoverEl) return;
  const rect = el("weather-badge").getBoundingClientRect();
  const width = weatherPopoverEl.offsetWidth || 260;
  weatherPopoverEl.style.top = `${rect.bottom + 8}px`;
  // The tile sits at the sidebar's right edge: clamp so the card never leaves the window.
  weatherPopoverEl.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))}px`;
}

function setWeatherPopoverOpen(open) {
  const badge = el("weather-badge");
  if (open) {
    positionWeatherPopover();
    weatherPopoverEl.hidden = false;
    badge.setAttribute("aria-expanded", "true");
    weatherPopoverResizeHandler = positionWeatherPopover;
    window.addEventListener("resize", weatherPopoverResizeHandler);
  } else {
    weatherPopoverEl.hidden = true;
    badge.setAttribute("aria-expanded", "false");
    if (weatherPopoverResizeHandler) {
      window.removeEventListener("resize", weatherPopoverResizeHandler);
      weatherPopoverResizeHandler = null;
    }
  }
}

// Built once, on the first forecast this session actually has data to show -- there's
// nothing to make clickable, and nothing to close a listener over, until then.
function ensureWeatherPopover() {
  if (weatherPopoverEl) return;
  const badge = el("weather-badge");
  const popover = document.createElement("div");
  popover.id = "weather-forecast-popover";
  popover.className = "weather-forecast-popover";
  popover.hidden = true;
  popover.setAttribute("role", "dialog");
  popover.setAttribute("aria-label", "Upcoming forecast");
  document.body.appendChild(popover);
  weatherPopoverEl = popover;
  badge.setAttribute("role", "button");
  badge.setAttribute("tabindex", "0");
  badge.setAttribute("aria-haspopup", "dialog");
  badge.setAttribute("aria-expanded", "false");
  const toggle = (ev) => {
    ev.preventDefault();
    if (!weatherPopoverHasContent()) return;
    setWeatherPopoverOpen(popover.hidden);
  };
  badge.addEventListener("click", toggle);
  badge.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" || ev.key === " ") toggle(ev);
  });
  document.addEventListener("click", (ev) => {
    if (popover.hidden || badge.contains(ev.target) || popover.contains(ev.target)) return;
    setWeatherPopoverOpen(false);
  });
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && !popover.hidden) setWeatherPopoverOpen(false);
  });
}

// -- Weather alerts (severity badge + popover section) ----------------------
//
// `WeatherReport.alerts` (contracts.py) is real NWS alerts.weather.gov data -- unlike
// the forecast, an empty list is the normal case, so nothing renders when it's empty
// (no "no active alerts" placeholder). When it's non-empty this is safety information,
// not convenience like the forecast, so it gets its own visual channel on the badge
// itself (severity color + pulse for the worst active alert, see chrome.css) rather
// than being something the user only discovers by clicking through.
//
// Severity order matches WeatherAlertSeverity (contracts.py) worst-first, so the badge
// and the popover's ordering always agree on what to lead with.
const ALERT_SEVERITY_RANK = { Extreme: 4, Severe: 3, Moderate: 2, Minor: 1, Unknown: 0 };

// Aggregated across every record in the envelope, not just the one driving the badge's
// temperature (`envelope.records[0]`). This app tracks multiple stations (Central Park,
// La Guardia, JFK); a coastal station can have an active rip-current statement while the
// primary station shows clear skies, and a user must not be left thinking "no alerts"
// just because the station picked for the temperature reading happens to have none.
// Each entry keeps its station_name so the popover can attribute an alert to the right
// location once more than one report is in play.
function collectWeatherAlerts(records) {
  const entries = [];
  for (const report of records || []) {
    for (const alert of report.alerts || []) {
      entries.push({ stationName: report.station_name, alert });
    }
  }
  entries.sort(
    (a, b) => ALERT_SEVERITY_RANK[b.alert.severity] - ALERT_SEVERITY_RANK[a.alert.severity]
  );
  return entries;
}

// Extreme/Severe read as urgently as this app's existing `--error` status color (plus a
// pulse -- see .badge[data-alert-severity] in chrome.css); Moderate/Minor read as
// `--stale`, present but not alarming. Reuses the same two tokens the status pills
// already use rather than inventing a third color for "alert".
function applyWeatherAlertSeverity(records) {
  const badge = el("weather-badge");
  const entries = collectWeatherAlerts(records);
  if (entries.length) {
    badge.dataset.alertSeverity = entries[0].alert.severity.toLowerCase();
  } else {
    delete badge.dataset.alertSeverity;
  }
}

// A short native-tooltip summary of the worst active alert, appended to the badge's
// existing `title` -- a quick hover confirms *why* the badge looks urgent without
// needing to click into the popover for the full list.
function alertTitleSuffix(records) {
  const entries = collectWeatherAlerts(records);
  if (!entries.length) return "";
  const top = entries[0];
  const more = entries.length > 1 ? ` (+${entries.length - 1} more)` : "";
  return `\n⚠ ${top.alert.event} — ${top.alert.severity} (${top.stationName})${more}`;
}

function alertAreaHtml(alert) {
  // area_desc ("Kings (Brooklyn); Southwest Suffolk; ...") tells the user whether the
  // alert actually covers where they are, which the station name alone doesn't -- shown
  // whenever NWS provided one rather than trying to fuzzy-compare it against the
  // station's own location.
  return alert.area_desc
    ? `<p class="weather-alert-area">${escapeHtml(alert.area_desc)}</p>`
    : "";
}

function weatherAlertHtml(entry) {
  const { stationName, alert } = entry;
  const headline = alert.headline
    ? `<p class="weather-alert-headline">${escapeHtml(alert.headline)}</p>`
    : "";
  return `<li class="weather-alert" data-severity="${escapeHtml(alert.severity.toLowerCase())}">
    <div class="weather-alert-head">
      <span class="weather-alert-severity">${escapeHtml(alert.severity)}</span>
      <span class="weather-alert-event">${escapeHtml(alert.event)}</span>
    </div>
    ${headline}
    ${alertAreaHtml(alert)}
    <p class="weather-alert-station">${escapeHtml(stationName)}</p>
  </li>`;
}

// Real forecast periods only -- an empty `forecast` (legitimate: `_report_for` can
// resolve a station with a good observation, see weather.py) removes the popover
// affordance entirely rather than opening onto an empty or fabricated placeholder.
// This now also depends on weatherAlertEntries: the popover (and its click affordance)
// must stay open to a station with alerts but no forecast, and vice versa.
function weatherPopoverHasContent() {
  return weatherForecastPeriods.length > 0 || weatherAlertEntries.length > 0;
}

// Alerts render as their own visually distinct section (see .weather-alert-list in
// chrome.css: left accent border, tinted background, severity-cased text) above the
// forecast periods -- urgent, station-specific information first, routine upcoming
// conditions after, rather than one flat list where an alert would just look like
// another forecast entry.
function renderWeatherPopoverBody() {
  if (!weatherPopoverEl) return;
  const alertsHtml = weatherAlertEntries.length
    ? `<ul class="weather-alert-list">${weatherAlertEntries.map(weatherAlertHtml).join("")}</ul>`
    : "";
  const forecastHtml = weatherForecastPeriods.length
    ? `<ul class="weather-period-list">${weatherForecastPeriods
        .slice(0, FORECAST_PERIODS_SHOWN)
        .map(weatherPeriodHtml)
        .join("")}</ul>`
    : "";
  weatherPopoverEl.innerHTML = alertsHtml + forecastHtml;
  if (!weatherPopoverEl.hidden) positionWeatherPopover();
}

// Shared tail of renderWeatherForecast/renderWeatherAlerts: both feed the same popover
// and must agree on whether the badge gets a click affordance at all.
function updateWeatherPopoverAffordance() {
  const badge = el("weather-badge");
  const hasContent = weatherPopoverHasContent();
  badge.classList.toggle("has-forecast", hasContent);
  if (!hasContent) {
    badge.removeAttribute("role");
    badge.removeAttribute("tabindex");
    badge.removeAttribute("aria-haspopup");
    badge.removeAttribute("aria-expanded");
    if (weatherPopoverEl) setWeatherPopoverOpen(false);
    return;
  }
  ensureWeatherPopover();
  renderWeatherPopoverBody();
}

function renderWeatherForecast(periods) {
  weatherForecastPeriods = periods || [];
  updateWeatherPopoverAffordance();
}

function renderWeatherAlerts(records) {
  weatherAlertEntries = collectWeatherAlerts(records);
  updateWeatherPopoverAffordance();
}
