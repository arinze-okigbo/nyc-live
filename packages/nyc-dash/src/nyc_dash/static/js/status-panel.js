/*
 * The sidebar: the "Right now" summary, the per-feed layer list (switch + status dot +
 * age + count), and the header's live-status chip. Everything here reads
 * envelope.status and nothing else -- see the degradation rules in data-sync.js.
 *
 * Depends on: utils.js (el, escapeHtml), state.js (state, updatesPaused), map-layers.js (FEEDS,
 * renderLayers, located, subwayTrains, aqiColor, aqiBand, hiddenAtCurrentZoom),
 * alerts-banner.js (lastAlertsEnvelope, totalActiveCount). Calls hero.js's renderHero()
 * when present, so the hero strip and the tiles always agree.
 */

// Pictogram + accent colour for each layer row, matching that layer's map colour (see
// map-layers.js). Continuous ramps and categorical layers pick one representative stop
// from their own palette rather than inventing a new hue.
const LAYER_ICON = {
  subway_arrivals: { icon: "subway", color: "#b0b8c4" }, // ROUTE_FALLBACK_COLOR (amber is reserved for live)
  density: { icon: "density", color: "#f2994a" }, // mid-stop of the heatmap's warm ramp
  nyc_311: { icon: "nyc_311", color: "#d03b3b" }, // STATUS_CRITICAL
  citibike: { icon: "citibike", color: "#72a8e2" }, // mid-stop of the bike ramp
  dot_cameras: { icon: "dot_cameras", color: "#8d99ae" },
  dohmh_inspections: { icon: "dohmh_inspections", color: "#2ecc71" }, // GRADE_A
  mta_bus: { icon: "bus", color: "#2dbeb4" }, // BUS_COLOR in map-layers.js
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
// Layers whose feed is disabled server-side until its key is set (nyc_live.feeds.KEY_PENDING_FEEDS).
const KEY_PENDING_LAYERS = new Set(["ny511_events"]);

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

// -- Status vocabulary ------------------------------------------------------------
//
// One vocabulary for every feed state on the page (docs/design-brief.md, "Status"):
// Live (filled dot), Stale (hollow ring, "last good hh:mm"), Down (cross) and Awaiting
// key (dash) for an envelope or health row whose error kind is `not_configured`. Always
// a word plus a glyph shape, never colour alone. The glyph is drawn in CSS
// (.state-mark in chrome.css) and hidden from assistive tech; the word carries it.
const STATE_WORD = { live: "Live", stale: "Stale", down: "Down", awaiting: "Awaiting key" };

// Times on this page are New York times: the hero clock says "ET", so a visitor in
// another zone never sees "last good 15:42" beside a clock reading 10:42.
const NYC_TZ = "America/New_York";
const NYC_HM = new Intl.DateTimeFormat("en-US", { timeZone: NYC_TZ, hour: "numeric", minute: "2-digit" });

/** "10:42 AM" in New York for an ISO string, Date or epoch ms; "" when unparseable. */
function nycTime(value) {
  if (value == null || value === "") return "";
  const d = value instanceof Date ? value : new Date(value);
  return Number.isNaN(d.getTime()) ? "" : NYC_HM.format(d);
}

function isNotConfigured(error) {
  return Boolean(error && error.kind === "not_configured");
}

/** live | stale | down | awaiting | loading, from envelope.status (and error.kind). */
function feedState(envelope) {
  if (!envelope) return "loading";
  if (envelope.status === "error") return isNotConfigured(envelope.error) ? "awaiting" : "down";
  return envelope.status === "stale" ? "stale" : "live";
}

function stateMarkHtml(stateName) {
  return `<i class="state-mark" data-state="${stateName}" aria-hidden="true"></i>`;
}

/** The freshness words for one envelope: "Live · 12s ago", "Stale · last good 10:42 AM",
 * "Down", "Awaiting key". Plain text; the exact fetched time goes in a title. */
function freshnessLabel(envelope) {
  const st = feedState(envelope);
  if (st === "loading") return "";
  if (st === "down" || st === "awaiting") return STATE_WORD[st];
  if (st === "stale") {
    const at = nycTime(envelope.fetched_at);
    return at ? `Stale · last good ${at}` : "Stale";
  }
  const age = ageLabel(envelope.fetched_at);
  return age === "now" ? "Live · just now" : age ? `Live · ${age} ago` : "Live";
}

/** freshnessLabel with its glyph, as HTML. */
function freshnessHtml(envelope) {
  const text = freshnessLabel(envelope);
  return text ? `${stateMarkHtml(feedState(envelope))}${escapeHtml(text)}` : "";
}

// While updates are paused (WCAG 2.2.2, hero.js) nothing on the page moves, ages
// included: the hero says "Paused at hh:mm", so the frozen ages are read against that.
function refreshAges() {
  if (updatesPaused) return;
  for (const feed of FEEDS) {
    const entry = state.get(feed.key);
    const node = el(`age-${feed.key}`);
    if (!node || !entry || !entry.envelope) continue;
    node.innerHTML = freshnessHtml(entry.envelope);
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
  const st = feedState(envelope);
  pill.dataset.status = envelope.status;
  detail.dataset.status = envelope.status;
  if (row) row.dataset.status = envelope.status;
  // `not_configured` is not "down" (it is waiting for a key): flagged for the CSS so
  // it is drawn muted with a dash, never in the error colour.
  for (const node of [pill, detail, row]) {
    if (!node) continue;
    if (st === "awaiting") node.dataset.kind = "not_configured";
    else delete node.dataset.kind;
  }
  if (age) {
    age.innerHTML = freshnessHtml(envelope);
    age.title = envelope.fetched_at ? `fetched ${nycTime(envelope.fetched_at)} ET` : "";
  }
  if (previousStatus && previousStatus !== "loading" && previousStatus !== envelope.status) {
    flashPill(pill);
  }
  refreshZoomHints();
  // 511NY is disabled while NYSDOT issues its key: no toggle, no row, layer forced off.
  // The row comes back on its own once the key is set and the envelope stops saying
  // not_configured.
  if (row && KEY_PENDING_LAYERS.has(key)) {
    const pending = st === "awaiting";
    row.hidden = pending;
    if (pending) {
      const entry = state.get(key);
      const toggle = el(`toggle-${key}`);
      if (entry) entry.visible = false;
      if (toggle) toggle.checked = false;
      row.classList.remove("is-on");
    }
  }
  // The not_configured message is already plain English and says what is missing (a
  // key for 511NY, the vision pipeline for density), so it is the detail line itself.
  if (st === "awaiting") {
    pill.textContent = STATE_WORD.awaiting;
    detail.textContent = envelope.error.message;
    detail.title = "";
    return;
  }
  if (envelope.status === "error") {
    pill.textContent = STATE_WORD.down;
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
    pill.textContent = STATE_WORD.stale;
    const err = envelope.error;
    const summary = err && ERROR_KIND_SUMMARY[err.kind];
    const why = err ? ` · ${summary || err.message}` : "";
    detail.textContent = `${counted}${why}`;
    detail.title = summary && err ? err.message : "";
    return;
  }
  detail.title = `fetched ${nycTime(envelope.fetched_at)} ET`;
  pill.textContent = STATE_WORD.live;
  detail.textContent = counted;
}

// The header's one status chip: stream mode (connection-badge, data-sync.js) plus an
// honest count of the feeds behind the page. A feed whose key is not on this server yet
// (health `configured: false`, or a last error of kind `not_configured`) is "awaiting
// key", never "down": 511NY is waiting for NYSDOT, not broken. A configured feed nothing
// has asked for yet (never_fetched) is left out of the count rather than called down.
// The per-feed breakdown is the chip's title. hero.js reads `lastHealth` too.
let lastHealth = null;

// Display names for the health rows the chip names out loud (awaiting key, down). The
// two 511NY feeds share one key, so they collapse to one "511NY".
const HEALTH_FEED_NAME = {
  ny511_cameras: "511NY",
  ny511_events: "511NY",
  mta_bus: "MTA Bus Time",
  mta_subway: "Subway",
  mta_subway_alerts: "Subway alerts",
  mta_subway_stops: "Subway stops",
  mta_subway_shapes: "Subway shapes",
  mta_elevator_outages: "Elevators",
  dot_cameras: "DOT cameras",
  citibike: "Citi Bike",
  nyc_311: "311",
  dohmh_inspections: "Restaurant grades",
  weather: "Weather",
  air_quality: "Air quality",
  collisions: "Collisions",
  permitted_events: "Permitted events",
  street_closures: "Street closures",
  lirr: "LIRR",
  metro_north: "Metro-North",
  commuter_rail_alerts: "Rail alerts",
  nyc_ferry: "NYC Ferry",
  boundaries: "Boundaries",
};

function healthFeedName(feed) {
  return HEALTH_FEED_NAME[feed] || feed.replace(/_/g, " ");
}

/** Classify every health row: live / stale / down / awaiting / pending (never fetched). */
function healthSummary(payload) {
  const out = { live: [], stale: [], down: [], awaiting: [], pending: [] };
  for (const f of (payload && payload.feeds) || []) {
    if (f.configured === false || isNotConfigured(f.last_error)) out.awaiting.push(f);
    else if (f.status === "fresh") out.live.push(f);
    else if (f.status === "stale") out.stale.push(f);
    else if (f.status === "error") out.down.push(f);
    else out.pending.push(f);
  }
  return out;
}

function uniqueNames(feeds) {
  return [...new Set(feeds.map((f) => healthFeedName(f.feed)))];
}

/** "20 of 21 feeds current · 1 stale · 1 down (Citi Bike) · 511NY awaiting key". */
function healthSentence(summary) {
  const counted = summary.live.length + summary.stale.length + summary.down.length;
  const parts = [`${summary.live.length} of ${counted} feeds current`];
  if (summary.stale.length) parts.push(`${summary.stale.length} stale`);
  if (summary.down.length) {
    const names = uniqueNames(summary.down);
    parts.push(names.length <= 2 ? `${names.join(", ")} down` : `${summary.down.length} down`);
  }
  if (summary.awaiting.length) {
    const names = uniqueNames(summary.awaiting);
    parts.push(names.length <= 2 ? `${names.join(", ")} awaiting key` : `${names.length} awaiting key`);
  }
  return parts.join(" · ");
}

function healthRowTitle(f) {
  const st =
    f.configured === false || isNotConfigured(f.last_error)
      ? STATE_WORD.awaiting
      : f.status === "fresh"
        ? STATE_WORD.live
        : f.status === "stale"
          ? STATE_WORD.stale
          : f.status === "error"
            ? STATE_WORD.down
            : "not read yet";
  const ok = f.last_ok_at ? ` · last good ${nycTime(f.last_ok_at)} ET` : "";
  const err = f.last_error && st !== STATE_WORD.live ? ` (${f.last_error.message})` : "";
  return `${healthFeedName(f.feed)} [${f.feed}]: ${st}${ok}${err}`;
}

function applyHealth(payload) {
  if (updatesPaused) return;
  lastHealth = payload;
  const summary = healthSummary(payload);
  const badge = el("health-badge");
  // The chip's colour state: error only when something configured is actually down,
  // stale when anything is stale; awaiting key never colours it.
  badge.dataset.status = summary.down.length ? "error" : summary.stale.length ? "stale" : "fresh";
  badge.textContent = healthSentence(summary);
  badge.title = ((payload && payload.feeds) || []).map(healthRowTitle).join("\n");
  if (typeof renderHero === "function") renderHero();
}

// -- "Right now" summary --------------------------------------------------------
//
// Four tiles, each driven by one or two envelopes already in memory (no extra fetch).
// A tile shows its feed's state exactly like a layer row does: fresh (age), stale (age,
// in the stale colour), or error (the message, no number). "–" is the loading state.

let lastWeatherEnvelope = null;

function setNowTile(id, { status, kind, value, meta, age, title }) {
  const tile = el(`now-${id}`) || (id === "weather" ? el("weather-badge") : null);
  if (!tile) return;
  tile.dataset.status = status;
  if (kind) tile.dataset.kind = kind;
  else delete tile.dataset.kind;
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
  ageNode.innerHTML = age || "";
  if (title !== undefined) tile.title = title;
}

function errorText(envelope) {
  const err = envelope && envelope.error;
  if (!err) return "feed unavailable";
  return ERROR_KIND_SUMMARY[err.kind] || err.message;
}

function fetchedTitle(envelope) {
  return envelope && envelope.fetched_at ? `fetched ${nycTime(envelope.fetched_at)} ET` : "";
}

function nowTileFor(id, envelope, render) {
  if (!envelope) return;
  const st = feedState(envelope);
  if (st === "awaiting" || st === "down") {
    setNowTile(id, {
      status: "error",
      kind: st === "awaiting" ? "not_configured" : "",
      value: "–",
      meta: escapeHtml(st === "awaiting" ? envelope.error.message : errorText(envelope)),
      age: freshnessHtml(envelope),
      title: envelope.error ? envelope.error.message : "",
    });
    return;
  }
  const { value, meta } = render(envelope);
  setNowTile(id, {
    status: envelope.status,
    value,
    meta,
    age: freshnessHtml(envelope),
    title: fetchedTitle(envelope),
  });
}

function renderNowSummary() {
  // Paused (hero.js): the tiles and the hero hold the moment the user paused at.
  if (updatesPaused) return;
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
  if (typeof renderHero === "function") renderHero();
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
  const stale = env.status === "stale" ? ` · stale, last good ${nycTime(env.fetched_at)}` : "";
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
      age: freshnessHtml(envelope),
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
      age: freshnessHtml(envelope),
    });
    return;
  }
  const obs = report.observation || {};
  const temp = obs.temperature_c == null ? "–" : `${Math.round(obs.temperature_c)}°C`;
  // NWS sometimes publishes an observation with every value null. Say that, rather than
  // printing the station name where the sky condition belongs.
  const sky = obs.text
    ? escapeHtml(obs.text)
    : obs.temperature_c == null
      ? "no current reading from NWS"
      : "";
  const station = report.station_name
    .replace(/^New York( City)?,\s*/, "")
    .replace(/\s+(International\s+)?Airport$/, "");
  const age = freshnessHtml(envelope);
  setNowTile("weather", {
    status: envelope.status,
    value: `${temp}<span class="now-value-sub">${sky}</span>`,
    meta: aqiSummaryHtml() || escapeHtml(station),
    age: age ? `${age} · ${escapeHtml(station)}` : escapeHtml(station),
  });
}

function applyWeather(envelope) {
  const badge = el("weather-badge");
  if (updatesPaused) return;
  badge.dataset.status = envelope.status;
  lastWeatherEnvelope = envelope;
  // Alert urgency is computed over every configured station's WeatherReport, not just
  // the one below that drives the tile's temperature text -- see
  // applyWeatherAlertSeverity's own comment for why.
  applyWeatherAlertSeverity(envelope.records);
  renderWeatherTile();
  if (typeof renderHero === "function") renderHero();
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
    `${report.station_name} · observed ${nycTime(obs.observed_at)} ET` +
    (envelope.status === "stale" ? ` · last good ${nycTime(envelope.fetched_at)} ET` : "") +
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
