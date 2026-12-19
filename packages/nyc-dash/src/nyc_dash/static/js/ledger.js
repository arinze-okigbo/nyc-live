/*
 * Feed ledger (the "Feeds" tab): every registered feed, its state, record count, age,
 * TTL, source and the refresh history this server process has seen, as one real
 * <table>. It is also the accessible text twin of the map and the printable record of
 * the page (css/print.css shows it in full).
 *
 * Data: GET /api/ledger (state + provenance + in-memory history). While the Feeds tab is
 * hidden the 30 s refresh reads the much smaller GET /api/health instead, which is all
 * the tab badge needs; opening the tab fetches the full ledger at once. Every number
 * shown comes from those responses. Nothing is interpolated: a feed with fewer than two
 * refreshes says "collecting since hh:mm" instead of drawing a line.
 *
 * Honours the global `updatesPaused` (state.js): no refetch and no ticking ages while
 * paused; on resume the current ledger is fetched, never the paused one replayed.
 */

const LEDGER_REFRESH_MS = 30000;
const LEDGER_TICK_MS = 5000;
const LEDGER_TZ = "America/New_York";

// Feeds that are not map layers (or whose map label hides the source) get a label here.
// Everything else reuses the map layer's label from FEEDS (map-layers.js).
const LEDGER_LABELS = {
  dot_cameras: "Traffic cameras (NYC DOT)",
  dot_camera_frames: "Traffic camera frames",
  mta_subway: "Subway trips (GTFS-rt)",
  mta_subway_alerts: "Subway service alerts",
  mta_subway_stops: "Subway stations (static GTFS)",
  mta_subway_shapes: "Subway route lines (static GTFS)",
  mta_bus: "Buses (MTA Bus Time)",
  ny511_cameras: "511NY traffic cameras",
  ny511_events: "511NY traffic events",
  weather: "Weather (NWS)",
  boundaries: "Boundaries",
  collisions: "Motor vehicle collisions",
  permitted_events: "Permitted events",
  street_closures: "Street closures",
  lirr: "LIRR trains",
  metro_north: "Metro-North trains",
  nyc_ferry: "NYC Ferry",
  commuter_rail_alerts: "Commuter rail alerts",
  warehouse: "Warehouse",
};

const LEDGER_STATE_TEXT = {
  live: "Live",
  stale: "Stale",
  down: "Down",
  key: "Awaiting key",
  pending: "Not fetched yet",
};
// Problems first (down, stale, awaiting key), then the rest by name.
const LEDGER_STATE_ORDER = { down: 0, stale: 1, key: 2, pending: 3, live: 4 };

const ledger = {
  data: null, // last /api/ledger body
  dataAt: 0, // Date.now() when it arrived
  offsetMs: 0, // server clock - client clock, from checked_at
  error: null, // message of the last failed fetch, if any
  expanded: new Set(),
  timer: null,
  ticker: null,
  wasPaused: false,
  inflight: false,
};

function ledgerLabel(key) {
  if (LEDGER_LABELS[key]) return LEDGER_LABELS[key];
  if (typeof FEEDS !== "undefined") {
    const layer = FEEDS.find((f) => f.key === key);
    if (layer) return layer.label;
  }
  return key.replace(/_/g, " ");
}

// One vocabulary for the whole page: Live / Stale / Down / Awaiting key. A feed that is
// not configured is awaiting its key, whether or not the registry ever tried it.
function ledgerState(feed) {
  const kind = feed.last_error && feed.last_error.kind;
  if (kind === "not_configured" || feed.configured === false) return "key";
  if (feed.status === "fresh") return "live";
  if (feed.status === "stale") return "stale";
  if (feed.status === "error") return "down";
  return "pending";
}

function ledgerNow() {
  return Date.now() + ledger.offsetMs;
}

function ledgerTime(iso, withSeconds = false) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleTimeString("en-US", {
    timeZone: LEDGER_TZ,
    hour: "2-digit",
    minute: "2-digit",
    second: withSeconds ? "2-digit" : undefined,
    hourCycle: "h23",
  });
}

function ledgerDateTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toLocaleString("en-US", {
    timeZone: LEDGER_TZ,
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hourCycle: "h23",
  });
}

function ledgerDuration(seconds) {
  if (seconds == null || !Number.isFinite(seconds)) return "";
  const s = Math.max(0, Math.round(seconds));
  if (s < 90) return `${s} s`;
  const m = Math.round(s / 60);
  if (m < 90) return `${m} min`;
  const h = Math.round(s / 3600);
  if (h < 48) return `${h} h`;
  return `${Math.round(s / 86400)} d`;
}

// TTLs are declared constants, so show them exactly ("30 s", "5 min", "24 h", "7 d").
function ledgerTtl(seconds) {
  if (seconds == null || !Number.isFinite(seconds)) return "";
  if (seconds < 60) return `${seconds} s`;
  if (seconds < 3600) return `${+(seconds / 60).toFixed(1)} min`;
  if (seconds < 172800) return `${+(seconds / 3600).toFixed(1)} h`;
  return `${+(seconds / 86400).toFixed(1)} d`;
}

function ledgerAge(iso) {
  if (!iso) return "";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return "";
  return `${ledgerDuration((ledgerNow() - t) / 1000)} ago`;
}

function ledgerNumber(n) {
  return n == null ? "" : Number(n).toLocaleString("en-US");
}

// --- Sparkline -------------------------------------------------------------------

const SPARK_W = 88;
const SPARK_H = 22;
const SPARK_BASE = 16; // y of the baseline; failure ticks hang below it

function sparkSummary(history) {
  const ok = history.filter((h) => h.ok && h.count != null);
  const failed = history.length - history.filter((h) => h.ok).length;
  const parts = [
    `${history.length} ${history.length === 1 ? "refresh" : "refreshes"} since ${ledgerTime(history[0].at)}`,
    `${failed} failed`,
  ];
  if (ok.length) {
    const counts = ok.map((h) => h.count);
    const lo = Math.min(...counts);
    const hi = Math.max(...counts);
    parts.push(
      lo === hi ? `count ${ledgerNumber(lo)}` : `count ${ledgerNumber(lo)}–${ledgerNumber(hi)}`,
    );
  }
  return parts.join(", ");
}

// Returns {svg, text}. svg is "" when there is not enough history to draw honestly.
function sparkline(history) {
  if (!Array.isArray(history)) return { svg: "", text: "history not recorded" };
  if (history.length === 0) return { svg: "", text: "no refreshes yet" };
  if (history.length < 2) {
    return { svg: "", text: `collecting since ${ledgerTime(history[0].at)}` };
  }
  const times = history.map((h) => Date.parse(h.at));
  const t0 = times[0];
  const span = Math.max(1, times[times.length - 1] - t0);
  const x = (t) => 1 + ((t - t0) / span) * (SPARK_W - 2);
  const ok = history.map((h, i) => ({ h, t: times[i] })).filter((p) => p.h.ok && p.h.count != null);
  let line = "";
  if (ok.length >= 2) {
    const counts = ok.map((p) => p.h.count);
    const lo = Math.min(...counts);
    const hi = Math.max(...counts);
    const y = (c) => (hi === lo ? SPARK_BASE / 2 : SPARK_BASE - 1 - ((c - lo) / (hi - lo)) * (SPARK_BASE - 3));
    const pts = ok.map((p) => `${x(p.t).toFixed(1)},${y(p.h.count).toFixed(1)}`).join(" ");
    line = `<polyline class="spark-line" points="${pts}" />`;
  } else if (ok.length === 1) {
    line = `<circle class="spark-dot" cx="${x(ok[0].t).toFixed(1)}" cy="${SPARK_BASE / 2}" r="1.6" />`;
  }
  const ticks = history
    .map((h, i) => (h.ok ? "" : `<line class="spark-fail" x1="${x(times[i]).toFixed(1)}" x2="${x(times[i]).toFixed(1)}" y1="${SPARK_BASE + 2}" y2="${SPARK_H}" />`))
    .join("");
  const svg =
    `<svg class="spark" viewBox="0 0 ${SPARK_W} ${SPARK_H}" height="${SPARK_H}" preserveAspectRatio="none" aria-hidden="true" focusable="false">` +
    (ticks
      ? `<line class="spark-base" x1="0" x2="${SPARK_W}" y1="${SPARK_BASE + 0.5}" y2="${SPARK_BASE + 0.5}" />`
      : "") +
    line +
    ticks +
    `</svg>`;
  return { svg, text: sparkSummary(history) };
}

// --- Rendering -------------------------------------------------------------------

function ledgerSection() {
  return el("ledger-section");
}

function ensureLedgerShell() {
  const section = ledgerSection();
  if (!section) return null;
  let wrap = section.querySelector(".ledger");
  if (wrap) return wrap;
  wrap = document.createElement("div");
  wrap.className = "ledger";
  // role attributes restate the native semantics so they survive the CSS that turns
  // rows into a two-line grid on narrow panels (some engines drop table semantics on
  // display changes).
  wrap.innerHTML = `
    <p class="ledger-summary" id="ledger-summary">Loading feed ledger…</p>
    <p class="ledger-error" id="ledger-error" role="status" hidden></p>
    <table class="ledger-table" id="ledger-table" role="table" aria-describedby="ledger-summary" hidden>
      <caption class="ledger-caption">Every feed this dashboard reads, with records in the last good snapshot, its age, the declared refresh interval (TTL) and refresh history. Select a name for source and errors.</caption>
      <thead role="rowgroup">
        <tr role="row">
          <th scope="col" role="columnheader">Feed</th>
          <th scope="col" role="columnheader">State</th>
          <th scope="col" role="columnheader" class="num">Records</th>
          <th scope="col" role="columnheader">Age</th>
          <th scope="col" role="columnheader">TTL</th>
          <th scope="col" role="columnheader">History</th>
        </tr>
      </thead>
      <tbody role="rowgroup" id="ledger-body"></tbody>
    </table>`;
  section.appendChild(wrap);
  wrap.querySelector("#ledger-body").addEventListener("click", onLedgerRowClick);
  return wrap;
}

function statusCell(feed, st) {
  const err = feed.last_error;
  let extra = "";
  if (st === "stale" && feed.last_ok_at) {
    extra = `<span class="ledger-note">last good ${escapeHtml(ledgerTime(feed.last_ok_at))}</span>`;
  } else if (st === "down" && err) {
    extra = `<span class="ledger-note ledger-reason" title="${escapeHtml(err.message)}">${escapeHtml(err.message)}</span>`;
  }
  return `<span class="ledger-state" data-state="${st}"><span class="ledger-glyph" aria-hidden="true"></span>${LEDGER_STATE_TEXT[st]}</span>${extra}`;
}

function linkOrText(url) {
  if (!url) return "<span class=\"ledger-dim\">not recorded</span>";
  // Templated URLs ("…/{lat},{lon}", "{a,b}") are several requests, not one address:
  // show them verbatim rather than as a link that would 404.
  if (/^https?:\/\//.test(url) && !/[{}]/.test(url)) {
    return `<a class="ledger-url" href="${escapeHtml(url)}" rel="noopener noreferrer external" target="_blank">${escapeHtml(url)}</a>`;
  }
  return `<code>${escapeHtml(url)}</code>`;
}

function timeWithIso(iso) {
  if (!iso) return "<span class=\"ledger-dim\">not recorded</span>";
  return `<time datetime="${escapeHtml(iso)}" title="${escapeHtml(iso)}">${escapeHtml(ledgerDateTime(iso))}</time>`;
}

function detailHtml(feed) {
  const rows = [];
  const add = (k, v) => rows.push(`<div class="ledger-kv"><dt>${k}</dt><dd>${v}</dd></div>`);
  const err = feed.last_error;
  if (!feed.source_url && err && err.url) add("Last tried", linkOrText(err.url));
  else add("Source", linkOrText(feed.source_url));
  const never = '<span class="ledger-dim">no successful fetch</span>';
  add("Fetched at", feed.last_ok_at ? timeWithIso(feed.last_ok_at) : never);
  add("Stale after", feed.stale_after ? timeWithIso(feed.stale_after) : never);
  if (feed.upstream_generated_at) {
    add("Upstream generated", timeWithIso(feed.upstream_generated_at));
    if (feed.last_ok_at) {
      const lag = (Date.parse(feed.last_ok_at) - Date.parse(feed.upstream_generated_at)) / 1000;
      if (Number.isFinite(lag)) add("Publish lag", escapeHtml(ledgerDuration(lag)));
    }
  }
  add(
    "Last error",
    err
      ? `<span class="ledger-errkind">${escapeHtml(err.kind)}</span> <span class="ledger-errmsg">${escapeHtml(err.message)}</span>`
      : "none",
  );
  if (err && err.upstream_status != null) add("HTTP status", escapeHtml(String(err.upstream_status)));
  add("Consecutive failures", escapeHtml(ledgerNumber(feed.consecutive_failures ?? 0)));
  const hist = Array.isArray(feed.history) ? feed.history : [];
  const lat = hist.map((h) => h.latency_ms).filter((v) => typeof v === "number");
  add(
    "Mean latency",
    lat.length
      ? `${escapeHtml(ledgerNumber(Math.round(lat.reduce((a, b) => a + b, 0) / lat.length)))} ms <span class="ledger-dim">over ${lat.length} ${lat.length === 1 ? "attempt" : "attempts"}, retries included</span>`
      : "<span class=\"ledger-dim\">no refreshes yet</span>",
  );
  return `<dl class="ledger-dl">${rows.join("")}</dl>`;
}

function rowHtml(feed) {
  const st = ledgerState(feed);
  const id = `ledger-detail-${feed.feed}`;
  const open = ledger.expanded.has(feed.feed);
  const spark = sparkline(feed.history);
  const age = feed.last_ok_at
    ? `<span class="ledger-age" data-at="${escapeHtml(feed.last_ok_at)}">${escapeHtml(ledgerAge(feed.last_ok_at))}</span>`
    : "<span class=\"ledger-dim\">not fetched</span>";
  const count =
    feed.record_count == null
      ? "<span class=\"ledger-dim\">no snapshot</span>"
      : `${escapeHtml(ledgerNumber(feed.record_count))}<span class="ledger-unit"> records</span>`;
  const notPolled = st === "key" && !(Array.isArray(feed.history) && feed.history.length);
  const histKind = spark.svg ? "spark" : notPolled ? "none" : "text";
  const history = notPolled
    ? '<span class="ledger-sr">not polled without a key</span>'
    : spark.svg
    ? `${spark.svg}<span class="ledger-sr">${escapeHtml(spark.text)}</span>`
    : `<span class="ledger-collecting">${escapeHtml(spark.text)}</span>`;
  return `
    <tr class="ledger-row" role="row" data-feed="${escapeHtml(feed.feed)}" data-state="${st}" data-hist="${histKind}">
      <th scope="row" role="rowheader" class="ledger-name">
        <button type="button" class="ledger-toggle" aria-expanded="${open}" aria-controls="${id}"><span class="ledger-chev" aria-hidden="true"></span>${escapeHtml(ledgerLabel(feed.feed))}</button>
      </th>
      <td role="cell" class="ledger-status">${statusCell(feed, st)}</td>
      <td role="cell" class="ledger-count num">${count}</td>
      <td role="cell" class="ledger-agecell">${age}</td>
      <td role="cell" class="ledger-ttl"><span class="ledger-unit">TTL </span>${escapeHtml(ledgerTtl(feed.ttl_s))}</td>
      <td role="cell" class="ledger-hist" title="${escapeHtml(spark.text)}">${history}</td>
    </tr>
    <tr class="ledger-detail" role="row" id="${id}" data-feed="${escapeHtml(feed.feed)}"${open ? "" : " hidden"}>
      <td role="cell" colspan="6">${detailHtml(feed)}</td>
    </tr>`;
}

function summaryText(feeds, body) {
  const n = { live: 0, stale: 0, down: 0, key: 0, pending: 0 };
  for (const f of feeds) n[ledgerState(f)] += 1;
  const parts = [
    `${feeds.length} feeds`,
    `${n.live} live`,
    `${n.stale} stale`,
    `${n.down} down`,
    `${n.key} awaiting key`,
  ];
  if (n.pending) parts.push(`${n.pending} not fetched yet`);
  const firsts = feeds
    .map((f) => (Array.isArray(f.history) && f.history.length ? Date.parse(f.history[0].at) : NaN))
    .filter(Number.isFinite);
  if (firsts.length) {
    parts.push(
      `history since ${ledgerTime(new Date(Math.min(...firsts)).toISOString())} (this server process; kept in memory)`,
    );
  } else if (body.process_started_at) {
    parts.push(`server up since ${ledgerTime(body.process_started_at)}; no refreshes recorded yet`);
  } else {
    parts.push("no refresh history in this response");
  }
  return { text: parts.join(" · "), counts: n };
}

function renderLedgerBadge(feeds) {
  const badge = el("tab-feeds-count");
  const tab = el("tab-feeds");
  if (!badge || !tab) return;
  let down = 0;
  let stale = 0;
  for (const f of feeds) {
    const st = ledgerState(f);
    if (st === "down") down += 1;
    else if (st === "stale") stale += 1;
  }
  const problems = down + stale; // awaiting a key is not a problem
  if (!problems) {
    badge.hidden = true;
    badge.textContent = "";
    tab.removeAttribute("title");
    tab.setAttribute("aria-label", "Feeds");
    return;
  }
  const phrase = [down ? `${down} down` : "", stale ? `${stale} stale` : ""].filter(Boolean).join(", ");
  badge.hidden = false;
  badge.textContent = String(problems);
  badge.dataset.status = down ? "error" : "stale";
  tab.title = `Feeds: ${phrase}`;
  tab.setAttribute("aria-label", `Feeds, ${phrase}`);
}

function renderLedger() {
  const wrap = ensureLedgerShell();
  if (!wrap) return;
  const body = ledger.data;
  const errNode = wrap.querySelector("#ledger-error");
  if (ledger.error) {
    errNode.hidden = false;
    errNode.textContent = body
      ? `Could not refresh the ledger (${ledger.error}). Showing the copy from ${ledgerTime(new Date(ledger.dataAt + ledger.offsetMs).toISOString(), true)}.`
      : `Feed ledger unavailable: ${ledger.error}`;
  } else {
    errNode.hidden = true;
    errNode.textContent = "";
  }
  if (!body) {
    wrap.querySelector("#ledger-summary").textContent = ledger.error ? "" : "Loading feed ledger…";
    return;
  }
  const feeds = [...(body.feeds || [])].sort((a, b) => {
    const d = LEDGER_STATE_ORDER[ledgerState(a)] - LEDGER_STATE_ORDER[ledgerState(b)];
    return d || ledgerLabel(a.feed).localeCompare(ledgerLabel(b.feed));
  });
  wrap.querySelector("#ledger-summary").textContent = summaryText(feeds, body).text;
  const tbody = wrap.querySelector("#ledger-body");
  // Keep focus on the same feed's disclosure button across a re-render.
  const active = document.activeElement;
  const focusFeed =
    active && active.classList && active.classList.contains("ledger-toggle")
      ? active.closest("tr").dataset.feed
      : null;
  tbody.innerHTML = feeds.map(rowHtml).join("");
  wrap.querySelector("#ledger-table").hidden = false;
  if (focusFeed) {
    const btn = tbody.querySelector(`tr.ledger-row[data-feed="${CSS.escape(focusFeed)}"] .ledger-toggle`);
    if (btn) btn.focus({ preventScroll: true });
  }
  renderLedgerBadge(feeds);
}

function onLedgerRowClick(ev) {
  if (ev.target.closest("a")) return; // links open, they do not toggle
  const row = ev.target.closest("tr.ledger-row");
  if (!row) return;
  const feed = row.dataset.feed;
  const btn = row.querySelector(".ledger-toggle");
  const detail = el(`ledger-detail-${feed}`);
  if (!btn || !detail) return;
  const open = btn.getAttribute("aria-expanded") !== "true";
  btn.setAttribute("aria-expanded", String(open));
  detail.hidden = !open;
  if (open) ledger.expanded.add(feed);
  else ledger.expanded.delete(feed);
}

function tickLedgerAges() {
  const paused = typeof updatesPaused !== "undefined" && updatesPaused;
  if (ledger.wasPaused && !paused) {
    ledger.wasPaused = false;
    refreshLedger({ full: true }); // resume: fetch now, do not replay the paused copy
    return;
  }
  ledger.wasPaused = paused;
  if (paused) return;
  for (const node of document.querySelectorAll("#ledger-body .ledger-age")) {
    node.textContent = ledgerAge(node.dataset.at);
  }
}

// --- Fetching --------------------------------------------------------------------

function feedsTabVisible() {
  const panel = el("tabpanel-feeds");
  return !!panel && !panel.hidden;
}

async function refreshLedger({ full = false } = {}) {
  if (ledger.inflight) return;
  const wantLedger = full || feedsTabVisible() || !ledger.data;
  ledger.inflight = true;
  try {
    const res = await fetch(wantLedger ? "/api/ledger" : "/api/health", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status} from ${wantLedger ? "/api/ledger" : "/api/health"}`);
    const body = await res.json();
    if (!body || !Array.isArray(body.feeds)) throw new Error("response has no feeds list");
    if (body.checked_at) {
      const server = Date.parse(body.checked_at);
      if (Number.isFinite(server)) ledger.offsetMs = server - Date.now();
    }
    ledger.error = null;
    if (wantLedger) {
      ledger.data = body;
      ledger.dataAt = Date.now();
      renderLedger();
    } else {
      // Health only: the badge follows current state; the hidden table refreshes when
      // the tab opens.
      renderLedgerBadge(body.feeds);
    }
  } catch (err) {
    ledger.error = err && err.message ? err.message : String(err);
    renderLedger();
  } finally {
    ledger.inflight = false;
  }
}

function scheduledLedgerRefresh() {
  if (typeof updatesPaused !== "undefined" && updatesPaused) {
    ledger.wasPaused = true;
    return;
  }
  refreshLedger();
}

function initLedger() {
  if (!ledgerSection()) return;
  ensureLedgerShell();
  refreshLedger({ full: true });
  ledger.timer = setInterval(scheduledLedgerRefresh, LEDGER_REFRESH_MS);
  ledger.ticker = setInterval(tickLedgerAges, LEDGER_TICK_MS);
  // Opening the tab shows the current ledger, not the copy from page load.
  const panel = el("tabpanel-feeds");
  if (panel && typeof MutationObserver !== "undefined") {
    new MutationObserver(() => {
      if (!panel.hidden && !(typeof updatesPaused !== "undefined" && updatesPaused)) {
        refreshLedger({ full: true });
      }
    }).observe(panel, { attributes: true, attributeFilter: ["hidden"] });
  }
}

initLedger();
