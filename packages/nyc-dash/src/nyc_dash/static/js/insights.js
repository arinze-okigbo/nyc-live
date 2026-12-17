/*
 * "Anything unusual?" card and the "Right now" sparklines. Both read the semantic layer
 * over HTTP (phase7-contract.md section 1), never a feed directly:
 *
 *   GET /api/semantic/is_it_unusual   -> SemanticAnswer (tool "is_it_unusual")
 *   GET /api/semantic/history?...     -> SemanticAnswer (tool "history_query")
 *
 * A SemanticAnswer's `sections` hold either a Section {kind:"section", data, provenance,
 * notes} or a Missing {kind:"missing", feed, reason, message}. Missing is shown as
 * missing, with its reason, and a failed or absent endpoint says "unavailable". Nothing
 * here is ever drawn from placeholder numbers: no history means no sparkline.
 *
 * Depends on: utils.js (el, escapeHtml) only. Exposes
 * initInsights(), which starts itself on DOMContentLoaded (classic defer script).
 */

const INSIGHTS_ENDPOINT = "/api/semantic/is_it_unusual";
const HISTORY_ENDPOINT = "/api/semantic/history";
const INSIGHTS_REFRESH_MS = 5 * 60 * 1000;
const INSIGHTS_MAX_COMPARISONS = 4;

// Rider-facing names for the metric catalog (nyc_live/services/semantic/metrics.py).
// A metric missing here falls back to its catalog name rather than a guess.
const METRIC_LABELS = {
  "subway.trains_active": "Trains running",
  "subway.alerts_active": "Subway alerts",
  "subway.headway_s_median": "Median gap between trains",
  "subway.headway_s_max": "Longest gap between trains",
  "rail.trips_active": "Commuter rail trips",
  "rail.delay_s_median": "Commuter rail delay",
  "rail.alerts_active": "Commuter rail alerts",
  "ferry.trips_active": "Ferry trips",
  "nyc311.requests": "311 requests",
  "collisions.crashes": "Crashes",
  "collisions.injured": "People injured in crashes",
  "citibike.bikes_available": "Bikes available",
  "citibike.docks_available": "Empty docks",
  "weather.temperature_c": "Temperature",
  "air.us_aqi": "Air quality (AQI)",
  "elevator.outages_active": "Elevator outages",
  "events.permitted_active": "Permitted events",
  "closures.active": "Street closures",
  "density.persons": "People on camera",
  "density.vehicles": "Vehicles on camera",
};

const UNIT_LABELS = { degC: "°C", aqi: "", seconds: "s" };

const MISSING_REASON_TEXT = {
  no_store: "No history store is open, so there is nothing to compare against.",
  insufficient_history: "Not enough history yet: collectors are building it.",
  not_configured: "not configured",
  upstream_http: "upstream rejected the request",
  upstream_timeout: "upstream is slow to respond",
  upstream_parse: "upstream data looks wrong",
  rate_limited: "rate-limited upstream",
  not_found: "upstream endpoint not found",
  internal: "internal error",
};

function metricLabel(metric) {
  return METRIC_LABELS[metric] || metric;
}

function titleCase(text) {
  return String(text)
    .toLowerCase()
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

function scopeLabel(scopeType, scopeId) {
  if (scopeType === "city") return "Citywide";
  if (scopeType === "borough") return titleCase(scopeId);
  if (scopeType === "route") return `${scopeId} line`;
  if (scopeType === "agency") return String(scopeId).toUpperCase();
  if (scopeType === "borough_category") {
    const [borough, category] = String(scopeId).split("|");
    return `${titleCase(borough)} · ${category || ""}`;
  }
  return `${scopeType} ${scopeId}`;
}

function formatNumber(value) {
  if (value == null || !Number.isFinite(Number(value))) return "–";
  const n = Number(value);
  const abs = Math.abs(n);
  const digits = abs >= 100 ? 0 : abs >= 10 ? 1 : 2;
  return n.toLocaleString(undefined, { maximumFractionDigits: digits });
}

function unitSuffix(unit) {
  if (unit == null) return "";
  const label = unit in UNIT_LABELS ? UNIT_LABELS[unit] : ` ${unit}`;
  return label;
}

/** "9:00 PM", or "Tue 9:00 PM" when not today; date only for daily metrics. */
function insightClock(iso, { dateOnly = false } = {}) {
  if (!iso) return "–";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return escapeHtml(iso);
  if (dateOnly) return d.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
  const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  if (d.toDateString() === new Date().toDateString()) return time;
  return `${d.toLocaleDateString([], { weekday: "short" })} ${time}`;
}

/** How a baseline was sampled, from its slot ("Thu 21:00 America/New_York" or "Thu ..."). */
function baselineSampleText(baseline) {
  const n = baseline.n_samples;
  const hourly = /\d{1,2}:\d{2}/.test(baseline.slot || "");
  return { text: `${n} same-weekday sample${n === 1 ? "" : "s"}`, hourly };
}

// -- Fetching ---------------------------------------------------------------------

/** GET a SemanticAnswer. Resolves {answer} or {error: "<why>"}; never throws. */
async function fetchSemantic(url) {
  try {
    const response = await fetch(url, { headers: { accept: "application/json" } });
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    if (!response.ok) {
      const detail = payload && typeof payload.detail === "string" ? `: ${payload.detail}` : "";
      return { error: `HTTP ${response.status}${response.status === 404 ? " (endpoint not available)" : detail}` };
    }
    if (!payload || typeof payload !== "object" || !payload.sections) {
      return { error: "unexpected response shape" };
    }
    return { answer: payload };
  } catch (err) {
    return { error: `dashboard API unreachable: ${err.message}` };
  }
}

// -- "Anything unusual?" card -----------------------------------------------------

/** Pure: turn an is_it_unusual answer into what the card shows. */
function summarizeUnusual(answer) {
  const sections = Object.entries(answer.sections || {});
  const comparisons = [];
  const missingByReason = {};
  const missingFeeds = [];
  let usual = 0;
  for (const [key, section] of sections) {
    if (!section || typeof section !== "object") continue;
    if (section.kind === "missing") {
      if (key.includes("@feed:")) {
        missingFeeds.push({ feed: section.feed, reason: section.reason, message: section.message });
      } else {
        missingByReason[section.reason] = (missingByReason[section.reason] || 0) + 1;
      }
      continue;
    }
    if (key === "current") continue; // no-store answers: current values, nothing compared
    const data = section.data || {};
    if (!data.verdict || !data.baseline) continue;
    if (data.verdict === "usual") {
      usual += 1;
      continue;
    }
    const stale = (section.provenance || []).some((p) => p.status === "stale" || p.status === "error");
    comparisons.push({ key, data, stale });
  }
  // Summary lines that restate one comparison are dropped: the comparison row says it,
  // better. The rest (the verdict line, the caveats) are shown verbatim.
  const restated = comparisons.map((c) => `${c.data.metric} @ ${c.data.scope_type}:${c.data.scope_id}:`);
  const summary = (answer.summary || []).filter((line) => !restated.some((p) => line.startsWith(p)));
  return {
    asked_at: answer.asked_at,
    summary,
    comparisons: comparisons.slice(0, INSIGHTS_MAX_COMPARISONS),
    more: Math.max(0, comparisons.length - INSIGHTS_MAX_COMPARISONS),
    usual,
    missingByReason,
    missingFeeds,
    counts: answer.counts || {},
  };
}

/** The one plain sentence for a card with nothing unusual to list. */
function insightsStateLine(view) {
  if (view.missingByReason.no_store) return MISSING_REASON_TEXT.no_store;
  if (!view.comparisons.length && !view.usual && view.missingByReason.insufficient_history) {
    return MISSING_REASON_TEXT.insufficient_history;
  }
  if (!view.comparisons.length && view.usual) {
    return `Nothing looks unusual: ${view.usual} comparison${view.usual === 1 ? "" : "s"} within the usual range.`;
  }
  if (!view.comparisons.length) return "Nothing could be compared right now.";
  return "";
}

function insightsStateKind(view) {
  if (view.missingByReason.no_store) return "no_store";
  if (view.comparisons.length || view.usual) return "ok";
  if (view.missingByReason.insufficient_history) return "insufficient_history";
  return "none";
}

function comparisonHtml(item) {
  const d = item.data;
  const b = d.baseline;
  const unit = unitSuffix(d.unit);
  const daily = !/\d{1,2}:\d{2}/.test(b.slot || "");
  const direction = d.verdict === "above usual" ? "above" : "below";
  const stale = item.stale ? `<span class="insight-stale">stale</span>` : "";
  return `<li class="insight-item" data-verdict="${direction}">
    <div class="insight-head">
      <span class="insight-metric">${escapeHtml(metricLabel(d.metric))}</span>
      <span class="insight-scope">${escapeHtml(scopeLabel(d.scope_type, d.scope_id))}</span>
      <span class="insight-verdict">${direction === "above" ? "▲" : "▼"} ${escapeHtml(d.verdict)}</span>
    </div>
    <div class="insight-value">
      <span class="insight-now">${formatNumber(d.value)}${escapeHtml(unit)}</span>
      <span class="insight-range">usual ${formatNumber(b.p10)}–${formatNumber(b.p90)}${escapeHtml(unit)}</span>
    </div>
    <div class="insight-meta" title="${escapeHtml(
      `baseline: ${baselineSampleText(b).hourly ? "same weekday and hour" : "same weekday"} (${b.slot}), median ${formatNumber(b.median)}`
    )}">
      ${escapeHtml(baselineSampleText(b).text)} · as of ${escapeHtml(insightClock(d.ts, { dateOnly: daily }))}${stale}
    </div>
  </li>`;
}

function missingFeedsHtml(view) {
  if (!view.missingFeeds.length) return "";
  // One feed can be missing for several metrics; name each feed and reason once.
  const names = [
    ...new Set(
      view.missingFeeds.map(
        (m) => `${m.feed || "a feed"} (${MISSING_REASON_TEXT[m.reason] || m.reason})`
      )
    ),
  ].join(", ");
  return `<p class="insights-note" title="${escapeHtml(view.missingFeeds.map((m) => m.message).join("\n"))}">
    Not checked: ${escapeHtml(names)}.</p>`;
}

function insightsBodyHtml(view) {
  const stateLine = insightsStateLine(view);
  const lacking = view.missingByReason.insufficient_history || 0;
  const lackingNote =
    lacking && (view.comparisons.length || view.usual)
      ? `<p class="insights-note">${lacking} more metric${lacking === 1 ? "" : "s"} still building history.</p>`
      : "";
  const list = view.comparisons.length
    ? `<ul class="insights-list">${view.comparisons.map(comparisonHtml).join("")}</ul>`
    : "";
  const more = view.more ? `<p class="insights-note">+${view.more} more unusual.</p>` : "";
  const summary = view.summary.length
    ? `<ul class="insights-summary">${view.summary.map((l) => `<li>${escapeHtml(l)}</li>`).join("")}</ul>`
    : "";
  const lead = stateLine
    ? `<p class="insights-state" data-kind="${insightsStateKind(view)}">${escapeHtml(stateLine)}</p>`
    : "";
  return lead + list + more + summary + lackingNote + missingFeedsHtml(view);
}

function setInsightsMeta(text, status) {
  const node = el("insights-meta");
  if (!node) return;
  node.textContent = text;
  node.dataset.status = status;
}

function renderInsights(result) {
  const body = el("insights-body");
  if (!body) return;
  if (result.error) {
    setInsightsMeta("unavailable", "error");
    body.innerHTML = `<p class="insights-state" data-kind="error">Insights unavailable: ${escapeHtml(result.error)}</p>`;
    return;
  }
  const view = summarizeUnusual(result.answer);
  setInsightsMeta(view.asked_at ? `as of ${insightClock(view.asked_at)}` : "", "fresh");
  el("insights-meta").title = view.asked_at ? `asked ${new Date(view.asked_at).toLocaleString()}` : "";
  body.innerHTML = insightsBodyHtml(view);
}

async function refreshInsights() {
  renderInsights(await fetchSemantic(INSIGHTS_ENDPOINT));
}

function buildInsightsSection() {
  const host = el("insights-section");
  if (!host || el("insights-body")) return;
  host.setAttribute("aria-labelledby", "insights-heading");
  host.innerHTML = `
    <div class="insights-headrow">
      <h2 id="insights-heading">Anything unusual?</h2>
      <span class="insights-meta" id="insights-meta" data-status="loading">checking…</span>
    </div>
    <div class="insights-body" id="insights-body" aria-live="polite"></div>`;
}

// -- Sparklines -------------------------------------------------------------------

const SPARK_WIDTH = 120;
const SPARK_HEIGHT = 24;
const SPARK_PAD = 3;

// Which tile shows which metric. The 311 one gets its own row (no tile exists for it).
const SPARKS = [
  { id: "trains", metric: "subway.trains_active", bucket: "hour", agg: "avg", hours: 24, span: "24 h" },
  { id: "bikes", metric: "citibike.bikes_available", bucket: "hour", agg: "avg", hours: 24, span: "24 h" },
  // A daily metric's samples are re-written as the day fills in; max is that day's count.
  { id: "nyc311", metric: "nyc311.requests", bucket: "day", agg: "max", hours: 24 * 14, span: "14 days" },
];

const BUCKET_MS = { hour: 3600 * 1000, day: 24 * 3600 * 1000 };

function historyUrl(spec, nowMs) {
  const params = new URLSearchParams({
    metric: spec.metric,
    scope_type: "city",
    scope_id: "nyc",
    bucket: spec.bucket,
    agg: spec.agg,
    start: new Date(nowMs - spec.hours * 3600 * 1000).toISOString(),
    end: new Date(nowMs).toISOString(),
    limit: "500",
  });
  return `${HISTORY_ENDPOINT}?${params}`;
}

/** Pure: the points to draw from a history answer, or {missing: "<why>"}. */
function historySeries(answer) {
  const section = answer && answer.sections ? answer.sections.history : null;
  if (!section) return { missing: "no history section in the answer" };
  if (section.kind === "missing") return { missing: section.message || section.reason, reason: section.reason };
  const series = ((section.data && section.data.series) || [])
    .map((p) => ({ t: Date.parse(p.ts), v: Number(p.value), ts: p.ts }))
    .filter((p) => Number.isFinite(p.t) && Number.isFinite(p.v))
    .sort((a, b) => a.t - b.t);
  if (series.length < 2) {
    return { missing: series.length ? "only one point so far" : "no points in the window", reason: "insufficient_history" };
  }
  return { series, unit: section.data.unit, bucket: section.data.bucket };
}

/** Inline SVG: one line (broken across missing buckets), no axes, a dot on the last value. */
function sparklineSvg(points, bucket, title) {
  const w = SPARK_WIDTH;
  const h = SPARK_HEIGHT;
  const pad = SPARK_PAD;
  const t0 = points[0].t;
  const t1 = points[points.length - 1].t;
  const values = points.map((p) => p.v);
  const lo = Math.min(...values);
  const hi = Math.max(...values);
  const x = (t) => (t1 === t0 ? w / 2 : pad + ((t - t0) / (t1 - t0)) * (w - pad * 2));
  const y = (v) => (hi === lo ? h / 2 : h - pad - ((v - lo) / (hi - lo)) * (h - pad * 2));
  const gap = (BUCKET_MS[bucket] || BUCKET_MS.hour) * 1.5;
  const runs = [];
  let run = [];
  points.forEach((p, i) => {
    if (i && p.t - points[i - 1].t > gap) {
      runs.push(run);
      run = [];
    }
    run.push(`${x(p.t).toFixed(1)},${y(p.v).toFixed(1)}`);
  });
  runs.push(run);
  const lines = runs
    .filter((r) => r.length > 1)
    .map((r) => `<polyline points="${r.join(" ")}"/>`)
    .join("");
  const last = points[points.length - 1];
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" role="img" aria-label="${escapeHtml(
    title
  )}"><title>${escapeHtml(title)}</title><g class="spark-line">${lines}</g><circle class="spark-dot" cx="${x(
    last.t
  ).toFixed(1)}" cy="${y(last.v).toFixed(1)}" r="2"/></svg>`;
}

function sparkTitle(spec, data) {
  const values = data.series.map((p) => p.v);
  const unit = unitSuffix(data.unit);
  const last = data.series[data.series.length - 1];
  const when = insightClock(last.ts, { dateOnly: spec.bucket === "day" });
  return `${spec.span}: ${formatNumber(Math.min(...values))}–${formatNumber(Math.max(...values))}${unit}; latest ${formatNumber(
    last.v
  )}${unit} (${spec.bucket === "day" ? "" : "hour of "}${when})`;
}

function sparkSlot(spec) {
  if (spec.id === "nyc311") return el("now-311-spark");
  const tile = el(`now-${spec.id}`);
  if (!tile) return null;
  let slot = tile.querySelector(".now-spark");
  if (!slot) {
    slot = document.createElement("span");
    slot.className = "now-spark";
    // Above the tile's age line when that already exists (status-panel.js adds it on
    // the first envelope), so the tile always reads label, value, meta, trend, age.
    const age = tile.querySelector(".now-age");
    if (age) tile.insertBefore(slot, age);
    else tile.appendChild(slot);
  }
  return slot;
}

function renderSpark(spec, result) {
  const slot = sparkSlot(spec);
  if (!slot) return;
  if (result.error) {
    slot.dataset.state = "missing";
    slot.innerHTML = `<span class="spark-missing">trend unavailable</span>`;
    slot.title = result.error;
    return;
  }
  const data = historySeries(result.answer);
  if (data.missing) {
    slot.dataset.state = "missing";
    slot.innerHTML = `<span class="spark-missing">no history yet</span>`;
    slot.title = data.missing;
    return;
  }
  const title = sparkTitle(spec, data);
  slot.dataset.state = "ok";
  slot.title = title;
  slot.innerHTML = sparklineSvg(data.series, data.bucket || spec.bucket, title);
  if (spec.id === "nyc311") {
    const last = data.series[data.series.length - 1];
    const value = el("now-311-value");
    if (value) {
      const day = new Date(last.ts).toLocaleDateString([], { weekday: "short" });
      value.textContent = `${formatNumber(last.v)} · ${day}`;
    }
  }
}

// The 311 trend has no tile of its own: a slim row under the tiles.
function build311TrendRow() {
  if (el("now-311-trend")) return;
  const anchor = el("now-trains");
  const grid = anchor ? anchor.parentElement : null;
  if (!grid || !grid.parentElement) return;
  const row = document.createElement("div");
  row.id = "now-311-trend";
  row.className = "now-trend";
  row.innerHTML = `
    <span class="now-trend-label">311 requests/day</span>
    <span class="now-trend-value" id="now-311-value"></span>
    <span class="now-spark" id="now-311-spark"></span>`;
  grid.insertAdjacentElement("afterend", row);
}

async function refreshSparklines() {
  const nowMs = Date.now();
  await Promise.all(SPARKS.map(async (spec) => renderSpark(spec, await fetchSemantic(historyUrl(spec, nowMs)))));
}

// -- Boot ---------------------------------------------------------------------------

let insightsTimer = null;

function initInsights() {
  if (insightsTimer) return;
  buildInsightsSection();
  build311TrendRow();
  refreshInsights();
  refreshSparklines();
  insightsTimer = setInterval(() => {
    refreshInsights();
    refreshSparklines();
  }, INSIGHTS_REFRESH_MS);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initInsights);
} else {
  initInsights();
}
