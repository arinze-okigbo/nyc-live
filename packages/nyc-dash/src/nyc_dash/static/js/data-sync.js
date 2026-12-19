/*
 * Data flow: one GET per feed on load (fast first data), then Server-Sent Events
 * on /api/stream for updates without a page refresh, carrying the same per-feed
 * arguments as the initial GETs (feedParams). If the stream errors we poll the same
 * /api/<feed> endpoints on the same cadence only while it is down, retry it with
 * bounded backoff, and stop polling once it is live again. Without EventSource we poll
 * for good. The connection pill says which mode is active.
 *
 * Degradation rules (the whole point of this page):
 *   - every layer's pill is driven by envelope.status and nothing else;
 *   - "stale" keeps the last good records on the map and shows when they were good;
 *   - "error" hides that layer and shows envelope.error.message;
 *   - a layer with no data is absent, never a placeholder shape or a fake value;
 *   - one feed failing changes nothing about any other layer.
 *
 * Pause (WCAG 2.2.2): while `updatesPaused` (state.js) is true, pushed and polled
 * envelopes and health are dropped on arrival -- the page holds the moment the user
 * paused at. Resuming (setUpdatesPaused(false), driven by hero.js) refetches every feed
 * and the health payload at once, so what appears is current data, never the paused
 * snapshot or a replay of what arrived meanwhile.
 *
 * Depends on: utils.js (el, setConnection), state.js (state), map-layers.js
 * (FEEDS, STREAM_KEYS, WEATHER_KEY, SUBWAY_SHAPES_KEY, renderLayers), status-panel.js
 * (setPill, applyHealth, applyWeather), detail-panel.js (refreshOpenDetailPanel).
 */

function applyEnvelope(key, envelope) {
  // The static route shapes are a backdrop, not an update: always accepted.
  if (updatesPaused && key !== SUBWAY_SHAPES_KEY) return;
  if (key === WEATHER_KEY) {
    applyWeather(envelope);
    markUpdated();
    return;
  }
  // Static route-shape backdrop: not a FEEDS entry (no pill, no toggle -- see
  // subwayShapesLayer in map-layers.js), so it gets the same "store the envelope,
  // re-render" treatment as weather above instead of the FEEDS/state.get() path below.
  if (key === SUBWAY_SHAPES_KEY) {
    subwayShapesEnvelope = envelope;
    renderLayers();
    return;
  }
  const entry = state.get(key);
  if (!entry) return;
  entry.envelope = envelope;
  setPill(key, envelope);
  renderLayers();
  // If this feed's currently-open detail panel exists (a clicked train/bus/station/
  // camera/311 request/inspection), re-render it from this fresh envelope instead of
  // leaving it frozen at whatever was true when it was opened (detail-panel.js).
  refreshOpenDetailPanel(key, envelope);
  renderNowSummary();
  markUpdated();
}

// The sidebar foot: when this page last received anything, which is distinct from each
// feed's own fetched_at age shown on its row.
function markUpdated() {
  el("updated").textContent = `Page updated ${new Date().toLocaleTimeString()}`;
}

// The one source of a feed's request arguments. Both transports build from it -- the
// `GET /api/<feed>` URL here and the `<feed_key>.<name>` stream params in streamUrl()
// below -- so the first push can never silently swap the page the initial fetch asked
// for (10,000 subway arrivals within 20 min) for the route default (1000 within 30 min).
function feedParams(key) {
  const feed = FEEDS.find((f) => f.key === key);
  if (feed && feed.query) return new URLSearchParams(feed.query);
  // mta_subway_shapes has a 24h TTL and no per-client reason to page it; fetch the
  // full static set once rather than truncating it the way the generic fallback
  // below (limit=10) would.
  if (key === SUBWAY_SHAPES_KEY) return new URLSearchParams();
  return new URLSearchParams("limit=10");
}

function feedUrl(key) {
  const query = feedParams(key).toString();
  return query ? `/api/${key}?${query}` : `/api/${key}`;
}

// `/api/stream` per-feed arguments (server half: nyc_dash/stream.py, "QUERY
// PARAMETERS"): every name=value from feedParams(key) is sent as `<key>.<name>=value`.
function streamUrl() {
  const params = new URLSearchParams({ feeds: STREAM_KEYS.join(","), interval_s: String(REFRESH_S) });
  for (const key of STREAM_KEYS) {
    for (const [name, value] of feedParams(key)) params.append(`${key}.${name}`, value);
  }
  return `/api/stream?${params.toString()}`;
}

async function fetchFeed(key) {
  try {
    const response = await fetch(feedUrl(key), { headers: { accept: "application/json" } });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
    applyEnvelope(key, payload);
  } catch (err) {
    // The API itself is unreachable. Say so on that layer; do not invent records.
    applyEnvelope(key, {
      feed: key,
      status: "error",
      fetched_at: null,
      stale_after: null,
      records: [],
      error: { kind: "internal", message: `dashboard API unreachable: ${err.message}` },
    });
  }
}

async function refreshAll() {
  // A polling tick while paused fetches nothing (resume clears the flag first).
  if (updatesPaused) return;
  await Promise.all(STREAM_KEYS.map(fetchFeed));
  fetchHealth();
}

async function fetchHealth() {
  try {
    const response = await fetch("/api/health");
    applyHealth(await response.json());
  } catch (err) {
    if (updatesPaused) return;
    const badge = el("health-badge");
    badge.dataset.status = "error";
    badge.textContent = "health unavailable";
    badge.title = err.message;
  }
}

// While paused the connection pill says "Paused", never "Live" over held data. The
// transport's real mode is remembered and put back on resume.
let connectionWhilePaused = null; // {mode, text} the transport reached while paused

function showConnection(mode, text) {
  if (updatesPaused) {
    connectionWhilePaused = { mode, text };
    return;
  }
  setConnection(mode, text);
}

// The one write site for `updatesPaused`. Broadcasts `nyc:updates-paused` /
// `nyc:updates-resumed` on document (detail: {at}) so scripts with their own pollers
// (alerts, ledger, insights) can hold and refetch the same way. Returns the promise of
// the resume refetch (resolved immediately on pause).
function setUpdatesPaused(paused) {
  const next = Boolean(paused);
  if (next === updatesPaused) return Promise.resolve();
  const badge = el("connection-badge");
  if (next) {
    connectionWhilePaused = { mode: badge.dataset.mode, text: badge.textContent };
    setConnection("paused", "Paused");
  }
  updatesPaused = next;
  if (!next && connectionWhilePaused) {
    setConnection(connectionWhilePaused.mode, connectionWhilePaused.text);
    connectionWhilePaused = null;
  }
  const at = new Date();
  document.dispatchEvent(
    new CustomEvent(next ? "nyc:updates-paused" : "nyc:updates-resumed", { detail: { at } })
  );
  if (next) return Promise.resolve();
  // Resume: fetch now, everything. The alerts board has its own fetcher
  // (alerts-banner.js); ask it too when it exists.
  if (typeof fetchAlerts === "function") fetchAlerts();
  return refreshAll();
}

// ---------------------------------------------------------------------------
// 311 city grid (`GET /api/nyc_311/grid`, contract §2; drawn by layer311 in
// map-layers.js). Requested when the integer zoom, the borough or the 311 envelope
// changes while 311 is drawn at city zoom; debounced so a wheel spin through three
// zoom levels asks once per level it settles on, not once per frame.
//
// The endpoint is feature-detected once from the app's own OpenAPI document instead of
// being probed: a probe on a server without it would log a 404 to the console on every
// load. If the OpenAPI document itself is unavailable, the endpoint is tried directly.
// ---------------------------------------------------------------------------
const GRID_311_PATH = "/api/nyc_311/grid";
const GRID_311_DEBOUNCE_MS = 250;
let grid311Requested = null; // "<zoom>|<borough>|<311 fetched_at>" last asked for
let grid311Timer = null;
let grid311Seq = 0;
let grid311Applied = 0;
let grid311Available = null; // Promise<boolean>, resolved once per page load

function grid311EndpointAvailable() {
  if (!grid311Available) {
    grid311Available = fetch("/openapi.json", { headers: { accept: "application/json" } })
      .then((response) => (response.ok ? response.json() : null))
      .then((doc) => (doc && doc.paths ? GRID_311_PATH in doc.paths : true))
      .catch(() => true);
  }
  return grid311Available;
}

function sync311Grid() {
  const entry = state.get("nyc_311");
  const env = entry && entry.envelope;
  if (!env || env.status === "error") return;
  const zoom = grid311Zoom();
  const borough = selectedBorough;
  const key = `${zoom}|${borough}|${env.fetched_at}`;
  if (key === grid311Requested) return;
  grid311Requested = key;
  clearTimeout(grid311Timer);
  grid311Timer = setTimeout(() => fetch311Grid(zoom, borough), GRID_311_DEBOUNCE_MS);
}

async function fetch311Grid(zoom, borough) {
  const seq = ++grid311Seq;
  const apply = (fn) => {
    if (seq < grid311Applied) return; // a newer answer already landed
    grid311Applied = seq;
    fn();
    renderLayers();
  };
  if (!(await grid311EndpointAvailable())) {
    apply(() => set311GridProblem(`this server has no ${GRID_311_PATH} endpoint`));
    return;
  }
  const params = new URLSearchParams({ zoom: String(zoom) });
  if (borough !== "all") params.set("borough", borough);
  try {
    const response = await fetch(`${GRID_311_PATH}?${params}`, {
      headers: { accept: "application/json" },
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || `HTTP ${response.status}`);
    if (payload.status === "error" || !Array.isArray(payload.cells)) {
      const message = (payload.error && payload.error.message) || "grid unavailable";
      apply(() => set311GridProblem(message));
      return;
    }
    apply(() => set311Grid(zoom, borough, payload));
  } catch (err) {
    apply(() => set311GridProblem(`grid unavailable: ${err.message}`));
  }
}

// Stream recovery. One error used to close the EventSource and poll forever; now the
// page polls only while the stream is down and keeps retrying it with bounded
// exponential backoff (STREAM_RETRY_MIN_S doubling up to STREAM_RETRY_MAX_S, plus up
// to 20% jitter so many tabs do not reconnect in lockstep after a server restart).
// Invariants: at most one EventSource (`source`), one poll interval (`pollTimer`) and
// one pending reconnect (`streamRetryTimer`) exist at any moment.
const STREAM_RETRY_MIN_S = 1;
const STREAM_RETRY_MAX_S = 60;
let streamRetryTimer = null;
let streamFailures = 0;

function startPolling(reason) {
  el("connection-badge").title = reason;
  if (pollTimer) return;
  showConnection("polling", `Polling · ${REFRESH_S}s`);
  pollTimer = setInterval(refreshAll, REFRESH_S * 1000);
}

function stopPolling() {
  if (!pollTimer) return;
  clearInterval(pollTimer);
  pollTimer = null;
}

function streamRetryDelayS(failures) {
  const base = Math.min(STREAM_RETRY_MAX_S, STREAM_RETRY_MIN_S * 2 ** Math.max(0, failures - 1));
  return base * (1 + Math.random() * 0.2);
}

function scheduleStreamRetry() {
  if (streamRetryTimer) return;
  streamFailures += 1;
  const delayS = streamRetryDelayS(streamFailures);
  startPolling(
    `the SSE stream dropped; polling until it reconnects (attempt ${streamFailures}, ` +
      `next try in ${delayS.toFixed(1)}s)`
  );
  streamRetryTimer = setTimeout(() => {
    streamRetryTimer = null;
    connectStream();
  }, delayS * 1000);
}

function connectStream() {
  if (!("EventSource" in window)) {
    startPolling("EventSource is not supported by this browser");
    return;
  }
  if (source) return;
  if (streamRetryTimer) {
    clearTimeout(streamRetryTimer);
    streamRetryTimer = null;
  }
  const url = streamUrl();
  const stream = new EventSource(url);
  source = stream;
  stream.addEventListener("ready", () => {
    stopPolling();
    showConnection("live", "Live");
    el("connection-badge").title = "";
  });
  stream.addEventListener("health", (ev) => {
    // A full cycle arrived, so the stream is genuinely healthy: only now forget past
    // failures. Resetting on "ready" alone would let a server that accepts and then
    // dies mid-cycle drive a reconnect loop at the minimum delay.
    streamFailures = 0;
    // Paused: the stream stays open (so resuming needs no reconnect) but its frames
    // are dropped unparsed.
    if (updatesPaused) return;
    applyHealth(JSON.parse(ev.data));
  });
  for (const key of STREAM_KEYS) {
    stream.addEventListener(key, (ev) => {
      if (updatesPaused) return;
      applyEnvelope(key, JSON.parse(ev.data));
    });
  }
  stream.onerror = () => {
    // Ignore a late error from a stream we have already replaced.
    if (source !== stream) return;
    // Close it ourselves rather than relying on EventSource's built-in retry: that one
    // gives up for good on an HTTP error status and has no backoff we control.
    stream.close();
    source = null;
    scheduleStreamRetry();
  };
}
