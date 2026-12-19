/*
 * The Now tab's answers (#insights-section) and the "Right now" sparklines. Four
 * questions, each answered with a one-line verdict, a few supporting lines and a
 * provenance line (source, time, state as text and glyph):
 *
 *   Happening now            GET /api/semantic/city_now  + the alerts feed alerts-banner.js
 *                            already holds (verbatim MTA headlines, no second fetch)
 *   Changed in the last hour the alerts feed's active periods, and GET /api/ledger (per-feed
 *                            record counts this server has seen since it started; the
 *                            window is labelled with what it really is)
 *   Unusual vs baseline      GET /api/semantic/is_it_unusual
 *   Near me                  opt-in only: geolocation is requested on a click, never on
 *                            load, and the point goes nowhere but this dashboard's own API
 *                            as lat/lon query parameters (/api/subway_arrivals, /api/citibike,
 *                            /api/dot_cameras). It is not stored, logged here or put in the URL.
 *
 * A SemanticAnswer's `sections` hold either a Section {kind:"section", data, provenance,
 * notes} or a Missing {kind:"missing", feed, reason, message}. Missing is shown as
 * missing, with its reason, and a failed endpoint says "unavailable". Nothing here is
 * ever drawn from placeholder numbers: no history means no sparkline and no "normal".
 *
 * Depends on: utils.js (el, escapeHtml, nyClock, feedStateMarkHtml), alerts-banner.js
 * (alertsAnswerSnapshot, routeBulletHtml, alertHeaderHtml, alertStatusTag; read at call
 * time), state.js (updatesPaused, map). Starts itself on DOMContentLoaded.
 */

const INSIGHTS_ENDPOINT = "/api/semantic/is_it_unusual";
const HISTORY_ENDPOINT = "/api/semantic/history";
const CITY_NOW_ENDPOINT = "/api/semantic/city_now";
const ANSWER_LEDGER_ENDPOINT = "/api/ledger";
const INSIGHTS_REFRESH_MS = 5 * 60 * 1000;
const CITY_NOW_REFRESH_MS = 60 * 1000;
const ANSWER_LEDGER_REFRESH_MS = 2 * 60 * 1000;
const HAPPENING_MAX_ALERTS = 3;
const CHANGE_WINDOW_MS = 60 * 60 * 1000;
// Count rows shown; the rest are named in one "unchanged"/"also" line.
const CHANGE_MAX_ROWS = 3;
// A count change this large (relative) leads the verdict; smaller ones are listed only.
const CHANGE_NOTABLE_RATIO = 0.1;
// A window shorter than this is not a change, it is two looks at the same moment.
const CHANGE_MIN_WINDOW_MS = 2 * 60 * 1000;
// Counted over an hour-ish window, a ledger feed's record count is a real figure: trips
// with predictions, alerts in the feed, vehicles reporting. Feeds whose count is a fixed
// catalogue (stops, docks, cameras) or a page cap (311's 20,000) are left out on purpose.
const CHANGE_FEEDS = [
  { feed: "mta_subway", label: "Subway trips", long: "subway trips with predictions" },
  { feed: "mta_subway_alerts", label: "Subway alerts", long: "subway alerts in the feed" },
  { feed: "mta_bus", label: "Buses", long: "buses reporting" },
  { feed: "lirr", label: "LIRR trips", long: "LIRR trips" },
  { feed: "metro_north", label: "Metro-North trips", long: "Metro-North trips" },
  { feed: "nyc_ferry", label: "Ferry trips", long: "ferry trips" },
  { feed: "mta_elevator_outages", label: "Elevator notices", long: "elevator and escalator outage notices" },
];

function insightsPaused() {
  return typeof updatesPaused !== "undefined" && updatesPaused;
}

/** One provenance line. When every source is live it reads "● Live · Source: A 10:14:03,
 * B 10:13:58"; a source that is stale, down or awaiting key carries its own mark and
 * words, so a degraded state is never hidden behind a shared "Live". */
function sourceLineHtml(parts) {
  const list = parts.filter(Boolean);
  if (!list.length) return "";
  const live = (p) => !p.status || feedStateKey(p.status, p.errorKind) === "live";
  const timeOf = (p) => {
    if (p.when) return p.when;
    if (p.status === "stale") return `last good ${nyClock(p.at) || "time unknown"}`;
    if (p.status && feedStateKey(p.status, p.errorKind) === "key") return "";
    if (p.status && p.status !== "fresh") return p.error || "unavailable";
    return nyClock(p.at) || "time unknown";
  };
  const allLive = list.every(live);
  const lead = allLive && list.some((p) => p.status) ? `${feedStateMarkHtml("fresh")}<span class="answer-src-sep" aria-hidden="true">·</span>` : "";
  const items = list.map((p, i) => {
    const mark = !allLive && p.status ? feedStateMarkHtml(p.status, p.errorKind) : "";
    const when = timeOf(p);
    const comma = i < list.length - 1 ? "," : "";
    return `<span class="answer-src">${mark}<span>${escapeHtml(p.label)}${when ? ` ${escapeHtml(when)}` : ""}${comma}</span></span>`;
  });
  return `${lead}<span class="answer-src-lead">Source:</span>${items.join("")}`;
}

function provenanceStatus(prov) {
  if (!prov) return { status: "error" };
  const kind = prov.status === "not_configured" ? "not_configured" : null;
  return { status: prov.status, at: prov.fetched_at, error: prov.error, errorKind: kind };
}

function ansPlural(n, one, many) {
  return `${n} ${n === 1 ? one : many || `${one}s`}`;
}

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
  return n.toLocaleString("en-US", { maximumFractionDigits: digits });
}

function unitSuffix(unit) {
  if (unit == null) return "";
  const label = unit in UNIT_LABELS ? UNIT_LABELS[unit] : ` ${unit}`;
  return label;
}

/** "9:00 PM", or "Tue 9:00 PM" when not today, New York time; date only for daily metrics. */
function insightClock(iso, { dateOnly = false } = {}) {
  if (!iso) return "–";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return escapeHtml(iso);
  if (dateOnly) {
    return d.toLocaleDateString("en-US", { timeZone: "America/New_York", weekday: "short", month: "short", day: "numeric" });
  }
  return nyClock(d, { seconds: false });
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

// -- Unusual vs baseline ----------------------------------------------------------

// "only 0 same-slot sample(s) in metric_samples; need at least 6 for a baseline"
const SAMPLES_RE = /only (\d+) same-slot sample/;
const NEED_RE = /need at least (\d+)/;

/** Pure: turn an is_it_unusual answer into what the answer shows. */
function summarizeUnusual(answer) {
  const sections = Object.entries(answer.sections || {});
  const comparisons = [];
  const missingByReason = {};
  const missingFeeds = [];
  const history = { waiting: 0, maxHas: null, need: null };
  let usual = 0;
  for (const [key, section] of sections) {
    if (!section || typeof section !== "object") continue;
    if (section.kind === "missing") {
      if (key.includes("@feed:")) {
        missingFeeds.push({ feed: section.feed, reason: section.reason, message: section.message });
      } else {
        missingByReason[section.reason] = (missingByReason[section.reason] || 0) + 1;
        if (section.reason === "insufficient_history") {
          history.waiting += 1;
          const has = SAMPLES_RE.exec(section.message || "");
          const need = NEED_RE.exec(section.message || "");
          if (has) history.maxHas = Math.max(history.maxHas ?? 0, Number(has[1]));
          if (need) history.need = Math.max(history.need ?? 0, Number(need[1]));
        }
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
    history,
    counts: answer.counts || {},
  };
}

/** The one-line verdict. */
function insightsStateLine(view) {
  const n = view.comparisons.length + view.more;
  if (n) return `${ansPlural(n, "figure")} outside the usual range now.`;
  if (view.usual) {
    return `Nothing unusual: ${ansPlural(view.usual, "figure")} within the usual range.`;
  }
  if (view.missingByReason.no_store) return "Can't tell: this server has no history store open.";
  if (view.missingByReason.insufficient_history) return "Can't tell yet: no figure has a baseline.";
  return "Nothing could be compared right now.";
}

function insightsStateKind(view) {
  if (view.comparisons.length || view.usual) return "ok";
  if (view.missingByReason.no_store) return "no_store";
  if (view.missingByReason.insufficient_history) return "insufficient_history";
  return "none";
}

/** Exactly what is missing for a baseline, in plain words, from the service's own message. */
function historyNeedLine(view) {
  const h = view.history;
  if (!h.waiting) return "";
  const need = h.need != null ? `needs ${h.need} same-slot samples (same weekday and hour)` : "needs more same-slot samples";
  const has = h.maxHas != null ? `; the most any figure has is ${h.maxHas}` : "";
  return `Baseline ${need}${has}. ${ansPlural(h.waiting, "figure")} waiting; collectors write a sample per slot.`;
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
      <span class="insight-verdict"><span aria-hidden="true">${direction === "above" ? "▲" : "▼"}</span> ${escapeHtml(d.verdict)}</span>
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
      view.missingFeeds.map((m) => `${m.feed || "a feed"} (${MISSING_REASON_TEXT[m.reason] || m.reason})`)
    ),
  ].join(", ");
  return `<li class="insights-note" title="${escapeHtml(view.missingFeeds.map((m) => m.message).join("\n"))}">
    Not checked: ${escapeHtml(names)}.</li>`;
}

function insightsBodyHtml(view) {
  const kind = insightsStateKind(view);
  const verdict = `<p class="answer-verdict insights-state" data-kind="${kind}">${escapeHtml(insightsStateLine(view))}</p>`;
  const list = view.comparisons.length
    ? `<ul class="insights-list">${view.comparisons.map(comparisonHtml).join("")}</ul>`
    : "";
  const lines = [];
  if (view.more) lines.push(`<li>+${view.more} more unusual.</li>`);
  if (kind === "ok") view.summary.forEach((l) => lines.push(`<li>${escapeHtml(l)}</li>`));
  if (kind === "no_store") {
    lines.push(
      "<li>Baselines are built from samples the collectors write to that store; without it there is no usual range to show.</li>"
    );
  }
  const need = historyNeedLine(view);
  if (need) lines.push(`<li>${escapeHtml(need)}</li>`);
  const feeds = missingFeedsHtml(view);
  return `${verdict}${list}${lines.length || feeds ? `<ul class="answer-lines">${lines.join("")}${feeds}</ul>` : ""}`;
}

function setInsightsMeta(text, status) {
  const node = el("insights-meta");
  if (!node) return;
  node.innerHTML = text;
  node.dataset.status = status;
}

function renderInsights(result) {
  const body = el("insights-body");
  if (!body) return;
  if (result.error) {
    setInsightsMeta(sourceLineHtml([{ label: "nyc-live baselines", status: "error", error: result.error }]), "error");
    body.innerHTML = `<p class="answer-verdict insights-state" data-kind="error">Baseline check unavailable: ${escapeHtml(
      result.error
    )}</p>`;
    return;
  }
  const view = summarizeUnusual(result.answer);
  setInsightsMeta(
    sourceLineHtml([{ label: "nyc-live warehouse baselines", when: `asked ${nyClock(view.asked_at) || "time unknown"}` }]),
    "fresh"
  );
  body.innerHTML = insightsBodyHtml(view);
}

async function refreshInsights() {
  if (insightsPaused()) return;
  renderInsights(await fetchSemantic(INSIGHTS_ENDPOINT));
}

// -- Happening now ----------------------------------------------------------------

let cityNowResult = null;

function ansSection(answer, key) {
  const s = answer && answer.sections ? answer.sections[key] : null;
  return s && typeof s === "object" ? s : null;
}

function ansFirstProv(section) {
  if (!section) return null;
  if (section.kind === "missing") return section.provenance || { status: "error", error: section.message };
  return (section.provenance || [])[0] || null;
}

function ansShortDay(isoDate) {
  const d = new Date(`${isoDate}T12:00:00`);
  return Number.isNaN(d.getTime()) ? isoDate : d.toLocaleDateString("en-US", { month: "short", day: "numeric" });
}

function disruptionLineHtml(item) {
  const r = item.record;
  const routes = (r.routes || []).filter((x) => !(r.header || "").includes(`[${x}]`));
  const bullets = routes.map((x) => routeBulletHtml(x)).join("");
  const since = r.active_from ? nyClock(r.active_from, { seconds: false }) : null;
  return `<li class="answer-alert">${alertStatusTag(item.c)} ${bullets}<span class="answer-alert-text">${alertHeaderHtml(
    r.header
  )}</span>${since ? `<span class="answer-alert-when"> since ${escapeHtml(since)}</span>` : ""}</li>`;
}

/** Pure-ish: the Happening-now answer from the alerts snapshot and a city_now result. */
function happeningNowView(alerts, cityResult) {
  const verdict = [];
  const lines = [];
  const sources = [];
  if (alerts) {
    const env = alerts.envelope;
    if (env.status === "error") {
      lines.push(`<li>Subway alerts unavailable: ${escapeHtml(env.error ? env.error.message : "feed down")}.</li>`);
    } else {
      const n = alerts.lines.length;
      verdict.push(n ? `${ansPlural(n, "subway line")} disrupted` : "No unplanned subway disruptions");
      alerts.disruptions.slice(0, HAPPENING_MAX_ALERTS).forEach((item) => lines.push(disruptionLineHtml(item)));
      const more = alerts.disruptions.length - HAPPENING_MAX_ALERTS;
      if (more > 0) lines.push(`<li class="answer-more">+${more} more in the Alerts tab.</li>`);
    }
    sources.push({
      label: "MTA subway alerts",
      status: env.status,
      at: env.fetched_at,
      error: env.error && env.error.message,
      errorKind: env.error && env.error.kind,
    });
  }
  if (cityResult && cityResult.error) {
    lines.push(`<li>City summary unavailable: ${escapeHtml(cityResult.error)}.</li>`);
  } else if (cityResult) {
    const a = cityResult.answer;
    const weather = ansSection(a, "weather");
    if (weather && weather.kind === "section") {
      const d = weather.data || {};
      const alertsN = d.alerts_active || 0;
      verdict.push(alertsN ? ansPlural(alertsN, "NWS weather alert") : "no NWS weather alerts");
      (d.alerts || []).forEach((w) => {
        lines.push(`<li><span class="answer-tag">NWS ${escapeHtml(w.severity || "")}</span> ${escapeHtml(w.headline || w.event)}</li>`);
      });
    }
    const n311 = ansSection(a, "nyc311");
    if (n311 && n311.kind === "section" && n311.data && n311.data.requests_24h != null) {
      const d = n311.data;
      const top = (d.top_complaint_types || [])[0];
      const lag = d.lag_hours != null ? ` Published data runs ${formatNumber(d.lag_hours)} h behind.` : "";
      lines.push(
        `<li>311: ${Number(d.requests_24h).toLocaleString("en-US")} requests in the newest 24 h of published data${
          top ? `; most common ${escapeHtml(top.complaint_type)} (${Number(top.count).toLocaleString("en-US")})` : ""
        }.${escapeHtml(lag)}</li>`
      );
    }
    const crashes = ansSection(a, "collisions");
    if (crashes && crashes.kind === "section" && crashes.data && crashes.data.newest_day) {
      const d = crashes.data;
      lines.push(
        `<li>Crashes: ${Number(d.crashes).toLocaleString("en-US")} on ${escapeHtml(ansShortDay(d.newest_day))}, the newest day NYPD has published; ${Number(
          d.injured
        ).toLocaleString("en-US")} injured, ${Number(d.killed).toLocaleString("en-US")} killed.</li>`
      );
    }
    const elev = ansSection(a, "elevators");
    if (elev && elev.kind === "section" && elev.data && elev.data.outages_active != null) {
      lines.push(`<li>Subway elevators and escalators: ${ansPlural(elev.data.outages_active, "outage")} now.</li>`);
    }
    for (const [key, label] of [
      ["weather", "NWS"],
      ["nyc311", "NYC 311"],
      ["collisions", "NYPD collisions"],
      ["elevators", "MTA elevators"],
    ]) {
      const section = ansSection(a, key);
      if (!section) continue;
      const prov = provenanceStatus(ansFirstProv(section));
      if (section.kind === "missing") prov.error = MISSING_REASON_TEXT[section.reason] || section.message;
      sources.push({ label, ...prov });
    }
  }
  let verdictText = verdict.join("; ");
  if (verdictText) verdictText = `${verdictText.charAt(0).toUpperCase()}${verdictText.slice(1)}.`;
  return { verdict: verdictText, lines, sources };
}

function renderHappeningNow() {
  const node = el("answer-now-body");
  if (!node) return;
  const alerts = typeof alertsAnswerSnapshot === "function" ? alertsAnswerSnapshot() : null;
  if (!alerts && !cityNowResult) return; // still the loading line
  const view = happeningNowView(alerts, cityNowResult);
  node.innerHTML = `
    <p class="answer-verdict">${escapeHtml(view.verdict || "Not enough live data to say.")}</p>
    ${view.lines.length ? `<ul class="answer-lines">${view.lines.join("")}</ul>` : ""}
    <p class="answer-source">${sourceLineHtml(view.sources)}</p>`;
}

async function refreshCityNow() {
  if (insightsPaused() && cityNowResult) return;
  cityNowResult = await fetchSemantic(CITY_NOW_ENDPOINT);
  renderHappeningNow();
}

// -- Changed in the last hour -----------------------------------------------------

let answerLedgerResult = null;

async function fetchAnswerLedger() {
  try {
    const response = await fetch(ANSWER_LEDGER_ENDPOINT, { headers: { accept: "application/json" } });
    if (!response.ok) return { error: `HTTP ${response.status}${response.status === 404 ? " (endpoint not available)" : ""}` };
    const body = await response.json();
    if (!body || !Array.isArray(body.feeds)) return { error: "unexpected response shape" };
    return { ledger: body };
  } catch (err) {
    return { error: `dashboard API unreachable: ${err.message}` };
  }
}

/** Pure: one feed's count now vs the start of the window, or why there is none.
 * The reference is the last good refresh at least an hour old; if the server has not
 * been up that long, the first good refresh it saw, and the window says so. */
function feedCountChange(entry, nowMs) {
  const oks = (entry.history || [])
    .filter((h) => h.ok && Number.isFinite(h.count))
    .map((h) => ({ t: Date.parse(h.at), count: h.count }))
    .filter((h) => Number.isFinite(h.t))
    .sort((a, b) => a.t - b.t);
  if (oks.length < 2) return { missing: `${ansPlural(oks.length, "good refresh", "good refreshes")} so far; needs 2` };
  const latest = oks[oks.length - 1];
  const target = nowMs - CHANGE_WINDOW_MS;
  let ref = null;
  for (const h of oks) if (h.t <= target) ref = h;
  const fullHour = Boolean(ref);
  if (!ref) ref = oks[0];
  if (latest.t - ref.t < CHANGE_MIN_WINDOW_MS) return { missing: "refreshes too close together to compare" };
  return { from: ref.count, to: latest.count, fromT: ref.t, toT: latest.t, fullHour };
}

function ansDeltaWords(change) {
  const d = change.to - change.from;
  if (!d) return "no change";
  return `${d > 0 ? "up" : "down"} ${Math.abs(d).toLocaleString("en-US")}`;
}

function changedView(alerts, result, nowMs) {
  const lines = [];
  const sources = [];
  const verdict = [];
  // 1. Alerts whose active period began in the last hour: straight from the feed.
  if (alerts && alerts.envelope.status !== "error") {
    const started = alerts.startedWithin(CHANGE_WINDOW_MS);
    if (started.length) {
      verdict.push(`${ansPlural(started.length, "subway alert")} began in the last hour`);
      const newest = [...started].sort((a, b) => Date.parse(b.active_from) - Date.parse(a.active_from))[0];
      lines.push(
        `<li class="answer-alert">Newest, since ${escapeHtml(nyClock(newest.active_from, { seconds: false }) || "")}: <span class="answer-alert-text">${alertHeaderHtml(
          newest.header
        )}</span></li>`
      );
    } else {
      verdict.push("No new subway alerts in the last hour");
    }
  }
  // 2. Record counts this server has seen, window labelled with what it really is.
  if (result && result.error) {
    lines.push(`<li>Refresh ledger unavailable: ${escapeHtml(result.error)}.</li>`);
    sources.push({ label: "dashboard refresh ledger", status: "error", error: result.error });
  } else if (result) {
    const ledger = result.ledger;
    const byFeed = new Map(ledger.feeds.map((f) => [f.feed, f]));
    const rows = [];
    let waiting = 0;
    for (const spec of CHANGE_FEEDS) {
      const entry = byFeed.get(spec.feed);
      if (!entry || !entry.configured) continue;
      const change = feedCountChange(entry, nowMs);
      if (change.missing) {
        waiting += 1;
        continue;
      }
      rows.push({ spec, change });
    }
    const windowStart = rows.length ? Math.min(...rows.map((r) => r.change.fromT)) : null;
    const allFullHour = rows.length && rows.every((r) => r.change.fullHour);
    const started = nyClock(ledger.process_started_at, { seconds: false });
    const windowText = allFullHour
      ? "vs about an hour ago"
      : windowStart
      ? `since ${nyClock(new Date(windowStart), { seconds: false })}`
      : "";
    const rel = (r) => Math.abs(r.change.to - r.change.from) / Math.max(r.change.from, 1);
    const moved = rows.filter((r) => r.change.to !== r.change.from).sort((a, b) => rel(b) - rel(a));
    const still = rows.filter((r) => r.change.to === r.change.from);
    if (moved.length && rel(moved[0]) >= CHANGE_NOTABLE_RATIO) {
      const top = moved[0];
      verdict.push(`${top.spec.long} ${ansDeltaWords(top.change)} ${windowText}`);
    } else if (moved.length) {
      const pct = Math.max(1, Math.ceil(rel(moved[0]) * 100));
      verdict.push(`record counts steady ${windowText}, all within ${pct}%`);
    } else if (rows.length) {
      verdict.push(`record counts unchanged ${windowText}`);
    }
    if (rows.length) {
      lines.push(
        `<li class="answer-window">Record counts ${escapeHtml(windowText)}${
          allFullHour ? "" : windowStart && Math.abs(windowStart - Date.parse(ledger.process_started_at)) < 5 * 60000 ? ", when this server started" : ""
        }:</li>`
      );
    }
    moved.slice(0, CHANGE_MAX_ROWS).forEach(({ spec, change }) => {
      const d = change.to - change.from;
      lines.push(
        `<li class="answer-delta" data-dir="${d > 0 ? "up" : "down"}"><span class="answer-delta-label">${escapeHtml(
          spec.label
        )}</span><span class="answer-delta-fig">${change.from.toLocaleString("en-US")} → ${change.to.toLocaleString("en-US")}</span><span class="answer-delta-words"><span aria-hidden="true">${
          d > 0 ? "▲" : "▼"
        }</span> ${escapeHtml(ansDeltaWords(change))}</span></li>`
      );
    });
    const rest = [...moved.slice(CHANGE_MAX_ROWS).map((r) => `${r.spec.label} ${ansDeltaWords(r.change)}`), ...(still.length ? [`unchanged: ${still.map((r) => r.spec.label).join(", ")}`] : [])];
    if (rest.length) lines.push(`<li class="answer-more">${escapeHtml(rest.join("; "))}.</li>`);
    const upMs = nowMs - Date.parse(ledger.process_started_at);
    if (!rows.length) {
      lines.push(
        `<li>Counts need two good refreshes at least ${CHANGE_MIN_WINDOW_MS / 60000} minutes apart; this server started at ${escapeHtml(
          started || "an unknown time"
        )}${waiting ? ` and ${ansPlural(waiting, "feed")} ${waiting === 1 ? "is" : "are"} still waiting` : ""}.</li>`
      );
    }
    if (!allFullHour && Number.isFinite(upMs) && upMs < CHANGE_WINDOW_MS) {
      lines.push(
        `<li class="answer-note">Not a full hour yet. These counts live in this server's memory only; hour-over-hour figures for bikes, 311 and weather need the collectors' history store.</li>`
      );
    }
    sources.push({ label: "this dashboard's refresh ledger", status: "fresh", at: ledger.checked_at });
  }
  if (alerts) {
    const env = alerts.envelope;
    sources.unshift({
      label: "MTA subway alerts",
      status: env.status,
      at: env.fetched_at,
      error: env.error && env.error.message,
      errorKind: env.error && env.error.kind,
    });
  }
  let verdictText = verdict.join("; ");
  if (verdictText) verdictText = `${verdictText.charAt(0).toUpperCase()}${verdictText.slice(1)}.`;
  return { verdict: verdictText, lines, sources };
}

function renderChanged() {
  const node = el("answer-changed-body");
  if (!node) return;
  const alerts = typeof alertsAnswerSnapshot === "function" ? alertsAnswerSnapshot() : null;
  if (!alerts && !answerLedgerResult) return;
  const view = changedView(alerts, answerLedgerResult, Date.now());
  node.innerHTML = `
    <p class="answer-verdict">${escapeHtml(view.verdict || "Nothing measurable yet.")}</p>
    ${view.lines.length ? `<ul class="answer-lines">${view.lines.join("")}</ul>` : ""}
    <p class="answer-source">${sourceLineHtml(view.sources)}</p>`;
}

async function refreshLedgerAnswer() {
  if (insightsPaused() && answerLedgerResult) return;
  answerLedgerResult = await fetchAnswerLedger();
  renderChanged();
}

// -- Near me ------------------------------------------------------------------------

// The five boroughs' bounding box (same extent the adapters keep records in). A point
// outside it gets no query: nothing near it is in these feeds.
const ANS_NYC_BOUNDS = { south: 40.477, north: 40.918, west: -74.26, east: -73.7 };
const NEAR_SUBWAY_RADIUS_M = 800;
const NEAR_BIKE_RADIUS_M = 500;
const NEAR_CAMERA_RADIUS_M = 800;
const NEAR_STATIONS = 2;
const NEAR_DOCKS = 3;
const NEAR_CAMERAS = 2;

let nearBusy = false;

function ansInNyc(lat, lon) {
  return lat >= ANS_NYC_BOUNDS.south && lat <= ANS_NYC_BOUNDS.north && lon >= ANS_NYC_BOUNDS.west && lon <= ANS_NYC_BOUNDS.east;
}

function ansMetres(m) {
  if (!Number.isFinite(m)) return "";
  return m < 1000 ? `${Math.round(m / 10) * 10} m` : `${(m / 1000).toFixed(1)} km`;
}

async function ansFetchEnvelope(url) {
  try {
    const response = await fetch(url, { headers: { accept: "application/json" } });
    const body = await response.json().catch(() => null);
    if (!response.ok || !body || !Array.isArray(body.records)) {
      const detail = body && typeof body.detail === "string" ? `: ${body.detail}` : "";
      return { status: "error", records: [], error: { kind: "internal", message: `HTTP ${response.status}${detail}` } };
    }
    return body;
  } catch (err) {
    return { status: "error", records: [], error: { kind: "internal", message: `dashboard API unreachable: ${err.message}` } };
  }
}

function nearUrl(path, lat, lon, radius, limit) {
  const params = new URLSearchParams({ lat: lat.toFixed(5), lon: lon.toFixed(5), radius_m: String(radius), limit: String(limit) });
  return `${path}?${params}`;
}

function ansEtaText(iso, nowMs) {
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return "";
  const min = Math.round((t - nowMs) / 60000);
  return min <= 0 ? "now" : `${min} min`;
}

const ANS_DIRECTION_WORDS = { N: "northbound", S: "southbound" };

/** Pure: nearest stations, each with the next train per route and direction. */
function nearStations(records, nowMs) {
  const stations = new Map();
  for (const r of records) {
    if (!r.stop_name || Date.parse(r.arrival) < nowMs - 30000) continue;
    const key = r.stop_name;
    if (!stations.has(key)) stations.set(key, { name: key, distance: r.distance_m, next: new Map() });
    const s = stations.get(key);
    if (Number.isFinite(r.distance_m) && (!Number.isFinite(s.distance) || r.distance_m < s.distance)) s.distance = r.distance_m;
    const k = `${r.route_id}|${r.direction || ""}`;
    const prev = s.next.get(k);
    if (!prev || Date.parse(r.arrival) < Date.parse(prev.arrival)) s.next.set(k, r);
  }
  return [...stations.values()]
    .sort((a, b) => (a.distance ?? Infinity) - (b.distance ?? Infinity))
    .slice(0, NEAR_STATIONS)
    .map((s) => ({
      ...s,
      next: [...s.next.values()].sort((a, b) => Date.parse(a.arrival) - Date.parse(b.arrival)),
    }));
}

function ansEnvSource(label, env) {
  return {
    label,
    status: env.status,
    at: env.fetched_at,
    error: env.error && env.error.message,
    errorKind: env.error && env.error.kind,
  };
}

function nearGroupHtml(title, env, bodyHtml, emptyText) {
  if (env.status === "error") {
    const kind = env.error && env.error.kind;
    const why = kind === "not_configured" ? "awaiting key" : `down: ${env.error ? env.error.message : "unavailable"}`;
    return `<div class="near-group"><h4 class="near-title">${escapeHtml(title)}</h4><p class="near-empty">${escapeHtml(why)}</p></div>`;
  }
  return `<div class="near-group"><h4 class="near-title">${escapeHtml(title)}</h4>${bodyHtml || `<p class="near-empty">${escapeHtml(emptyText)}</p>`}</div>`;
}

function nearResultHtml(where, subway, bikes, cameras, nowMs) {
  const stations = subway.status === "error" ? [] : nearStations(subway.records, nowMs);
  const stationHtml = stations
    .map((s) => {
      const trains = s.next
        .slice(0, 6)
        .map(
          (r) =>
            `<li>${routeBulletHtml(r.route_id)}<span class="near-dir">${escapeHtml(ANS_DIRECTION_WORDS[r.direction] || "")}</span><span class="near-eta">${escapeHtml(
              ansEtaText(r.arrival, nowMs)
            )}</span></li>`
        )
        .join("");
      return `<div class="near-row"><div class="near-head"><span class="near-name">${escapeHtml(s.name)}</span><span class="near-dist">${escapeHtml(
        ansMetres(s.distance)
      )}</span></div><ul class="near-trains">${trains}</ul></div>`;
    })
    .join("");
  const docks = bikes.status === "error" ? [] : bikes.records.slice(0, NEAR_DOCKS);
  const dockHtml = docks
    .map((d) => {
      const e = Number.isFinite(d.ebikes_available) && d.ebikes_available ? ` (${d.ebikes_available} e-bike${d.ebikes_available === 1 ? "" : "s"})` : "";
      const state = d.is_renting ? `${ansPlural(d.bikes_available, "bike")}${e}, ${ansPlural(d.docks_available, "free dock")}` : "not renting now";
      return `<div class="near-row"><div class="near-head"><span class="near-name">${escapeHtml(d.name)}</span><span class="near-dist">${escapeHtml(
        ansMetres(d.distance_m)
      )}</span></div><p class="near-sub">${escapeHtml(state)}</p></div>`;
    })
    .join("");
  const cams = cameras.status === "error" ? [] : cameras.records.slice(0, NEAR_CAMERAS);
  const camHtml = cams
    .map(
      (c) =>
        `<div class="near-row"><div class="near-head"><span class="near-name">${escapeHtml(c.name)}</span><span class="near-dist">${escapeHtml(
          ansMetres(c.distance_m)
        )}</span></div><p class="near-sub">${c.is_online ? "online" : "offline"}</p></div>`
    )
    .join("");
  const nStations = stations.length;
  const nearest = stations[0];
  const verdict = nearest
    ? `Nearest trains at ${nearest.name}, ${ansMetres(nearest.distance)} away.`
    : subway.status === "error"
    ? "Subway arrivals are unavailable right now."
    : `No subway arrivals within ${ansMetres(NEAR_SUBWAY_RADIUS_M)} in the next 30 min.`;
  return `
    <p class="answer-verdict">${escapeHtml(verdict)}</p>
    <p class="near-where">${escapeHtml(where)}</p>
    ${nearGroupHtml("Subway", subway, stationHtml, `No arrivals within ${ansMetres(NEAR_SUBWAY_RADIUS_M)}.`)}
    ${nearGroupHtml("Citi Bike", bikes, dockHtml, `No docks within ${ansMetres(NEAR_BIKE_RADIUS_M)}.`)}
    ${nearGroupHtml("DOT cameras", cameras, camHtml, `No cameras within ${ansMetres(NEAR_CAMERA_RADIUS_M)}.`)}
    <p class="answer-source">${sourceLineHtml([
      ansEnvSource("MTA GTFS-rt", subway),
      ansEnvSource("Citi Bike GBFS", bikes),
      ansEnvSource("NYC DOT cameras", cameras),
    ])}</p>`;
}

function setNearResult(html) {
  const node = el("near-result");
  if (node) node.innerHTML = html;
}

async function answerNear(lat, lon, where) {
  if (!ansInNyc(lat, lon)) {
    setNearResult(
      `<p class="answer-verdict">That point is outside the five boroughs.</p><p class="near-where">These feeds only cover New York City, so nothing was looked up. Move the map over the city and use the map centre instead.</p>`
    );
    return;
  }
  setNearResult(`<p class="near-where">Looking up what is near ${escapeHtml(where)}…</p>`);
  const [subway, bikes, cameras] = await Promise.all([
    ansFetchEnvelope(nearUrl("/api/subway_arrivals", lat, lon, NEAR_SUBWAY_RADIUS_M, 200)),
    ansFetchEnvelope(nearUrl("/api/citibike", lat, lon, NEAR_BIKE_RADIUS_M, NEAR_DOCKS)),
    ansFetchEnvelope(nearUrl("/api/dot_cameras", lat, lon, NEAR_CAMERA_RADIUS_M, NEAR_CAMERAS)),
  ]);
  setNearResult(nearResultHtml(`Near ${where}.`, subway, bikes, cameras, Date.now()));
}

const GEO_ERRORS = {
  1: "Location permission was denied, so nothing was looked up. You can use the map centre instead.",
  2: "Your device could not determine a location. You can use the map centre instead.",
  3: "Finding your location took too long. Try again, or use the map centre instead.",
};

function setNearBusy(busy) {
  nearBusy = busy;
  for (const id of ["near-locate", "near-centre"]) {
    const b = el(id);
    if (b) b.setAttribute("aria-busy", busy ? "true" : "false");
  }
}

// Only ever called from a click on "Use my location".
function onUseMyLocation() {
  if (nearBusy) return;
  if (!("geolocation" in navigator)) {
    setNearResult(`<p class="near-where">This browser does not offer location. Use the map centre instead.</p>`);
    return;
  }
  setNearBusy(true);
  setNearResult(`<p class="near-where">Asking your browser for your location…</p>`);
  navigator.geolocation.getCurrentPosition(
    async (pos) => {
      const { latitude, longitude, accuracy } = pos.coords;
      const acc = Number.isFinite(accuracy) ? ` (accurate to about ${ansMetres(accuracy)})` : "";
      try {
        await answerNear(latitude, longitude, `your location${acc}`);
      } finally {
        setNearBusy(false);
      }
    },
    (err) => {
      setNearBusy(false);
      setNearResult(`<p class="near-where" data-kind="error">${escapeHtml(GEO_ERRORS[err.code] || `Location failed: ${err.message}`)}</p>`);
    },
    { enableHighAccuracy: false, timeout: 15000, maximumAge: 60000 }
  );
}

async function onUseMapCentre() {
  if (nearBusy) return;
  if (typeof map === "undefined" || !map || typeof map.getCenter !== "function") {
    setNearResult(`<p class="near-where" data-kind="error">The map has not loaded, so it has no centre to use.</p>`);
    return;
  }
  const c = map.getCenter();
  setNearBusy(true);
  try {
    await answerNear(c.lat, c.lng, "the map centre");
  } finally {
    setNearBusy(false);
  }
}

// -- The section ------------------------------------------------------------------

const ANSWERS = [
  { id: "now", q: "Happening now" },
  { id: "changed", q: "Changed in the last hour" },
  { id: "unusual", q: "Unusual vs baseline" },
  { id: "near", q: "Near me" },
];

function answerShellHtml(a) {
  let body = `<div class="answer-body" id="answer-${a.id}-body"><p class="answer-loading">Checking…</p></div>`;
  if (a.id === "unusual") {
    body = `<div class="answer-body insights-body" id="insights-body"><p class="answer-loading">Checking…</p></div>
      <p class="answer-source insights-meta" id="insights-meta" data-status="loading"></p>`;
  }
  if (a.id === "near") {
    body = `<div class="answer-body" id="answer-near-body">
        <p class="near-intro">Nearest trains, Citi Bike docks and cameras. Your location is only asked for when you press the button, and is sent only to this dashboard's own API.</p>
        <div class="near-actions">
          <button type="button" class="near-button" id="near-locate">Use my location</button>
          <button type="button" class="near-button near-button--quiet" id="near-centre">Use map centre</button>
        </div>
        <div class="near-result" id="near-result" aria-live="polite"></div>
      </div>`;
  }
  return `<article class="answer" id="answer-${a.id}" aria-labelledby="answer-${a.id}-q">
    <h3 class="answer-q" id="answer-${a.id}-q">${escapeHtml(a.q)}</h3>
    ${body}
  </article>`;
}

function buildInsightsSection() {
  const host = el("insights-section");
  if (!host || el("insights-body")) return;
  host.setAttribute("aria-labelledby", "insights-heading");
  host.innerHTML = `<h2 id="insights-heading">Answers</h2>${ANSWERS.map(answerShellHtml).join("")}`;
  el("near-locate").addEventListener("click", onUseMyLocation);
  el("near-centre").addEventListener("click", onUseMapCentre);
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
      const day = new Date(last.ts).toLocaleDateString("en-US", { timeZone: "America/New_York", weekday: "short" });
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
  refreshCityNow();
  refreshLedgerAnswer();
  refreshSparklines();
  // The alerts feed (alerts-banner.js) feeds two answers; re-render when it lands.
  document.addEventListener("alerts-updated", () => {
    renderHappeningNow();
    renderChanged();
  });
  // WCAG 2.2.2: timers skip work while paused (data-sync.js owns the flag); resuming
  // fetches the current answers rather than showing the paused ones.
  document.addEventListener("nyc:updates-resumed", () => {
    refreshInsights();
    refreshCityNow();
    refreshLedgerAnswer();
    refreshSparklines();
  });
  insightsTimer = setInterval(() => {
    refreshInsights();
    if (!insightsPaused()) refreshSparklines();
  }, INSIGHTS_REFRESH_MS);
  setInterval(refreshCityNow, CITY_NOW_REFRESH_MS);
  setInterval(refreshLedgerAnswer, ANSWER_LEDGER_REFRESH_MS);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initInsights);
} else {
  initInsights();
}
