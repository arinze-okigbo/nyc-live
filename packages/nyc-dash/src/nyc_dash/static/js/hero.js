/*
 * The hero strip (#hero in #topbar): the New York clock, one sentence about the city,
 * the "Paused at" state, and the page's one polite live region.
 *
 * The sentence is built only from envelopes already in memory -- the same ones the map
 * and the "Right now" tiles draw (state.js `state`, alerts-banner.js's
 * lastAlertsEnvelope/alertsBoardSummary, status-panel.js's lastWeatherEnvelope and
 * lastHealth). A segment whose feed is down says so in words; a stale one carries a
 * "stale" marker and its last good time; a feed with no envelope yet, or one awaiting
 * its key, is left out. Never a guessed number.
 *
 * Pause (WCAG 2.2.2): #pause-button and the "p" key call data-sync.js's
 * setUpdatesPaused(). While paused nothing on the page changes but the clock; resuming
 * refetches everything (data-sync.js).
 *
 * Live region: polite, at most one announcement per HERO_ANNOUNCE_MIN_MS, and only on a
 * material change (disrupted-line count, or a feed going down or recovering).
 *
 * Depends on: utils.js (el, escapeHtml), state.js (state, updatesPaused),
 * map-layers.js (subwayTrains, aqiBand), alerts-banner.js (lastAlertsEnvelope,
 * alertsBoardSummary), status-panel.js (feedState, nycTime, stateMarkHtml, STATE_WORD,
 * lastWeatherEnvelope, lastHealth, healthSummary, healthSentence), data-sync.js
 * (setUpdatesPaused). All are read at call time, never at load.
 */

const HERO_ANNOUNCE_MIN_MS = 60_000;
const HERO_TZ = "America/New_York";
const HERO_CLOCK_FORMAT = new Intl.DateTimeFormat("en-US", {
  timeZone: HERO_TZ,
  weekday: "short",
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
  second: "2-digit",
  hour12: true,
});
const HERO_SPOKEN_FORMAT = new Intl.DateTimeFormat("en-US", {
  timeZone: HERO_TZ,
  weekday: "long",
  month: "long",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
});

// Where each sentence segment's numbers come from, for its tooltip.
const HERO_SOURCES = {
  trains: "MTA subway GTFS-realtime (subway_arrivals)",
  disrupted: "MTA subway service alerts (mta_subway_alerts)",
  buses: "MTA Bus Time (mta_bus)",
  bikes: "Citi Bike GBFS (citibike)",
  weather: "National Weather Service (weather)",
  air: "Open-Meteo air quality (air_quality)",
};
// What a down segment is called in the sentence.
const HERO_DOWN_LABEL = {
  trains: "Subway positions",
  disrupted: "Service alerts",
  buses: "Buses",
  bikes: "Citi Bike",
  weather: "Weather",
  air: "Air quality",
};

let heroClockTimer = null;
let heroReducedMotion = null; // MediaQueryList
let heroPausedAt = null; // Date while paused
let heroLastSummaryHtml = "";
let heroLastFreshText = "";
// Live-region bookkeeping: what the last announcement (or the silent baseline) said.
let heroAnnounced = { disrupted: null, states: {} };
let heroLastAnnounceAt = 0;
let heroAnnounceTimer = null;

function heroNum(n) {
  return `<strong class="hero-num">${escapeHtml(Number(n).toLocaleString("en-US"))}</strong>`;
}

// -- Clock ------------------------------------------------------------------------

function heroClockParts(date) {
  const parts = {};
  for (const p of HERO_CLOCK_FORMAT.formatToParts(date)) parts[p.type] = p.value;
  return parts;
}

function heroShowSeconds() {
  return !updatesPaused && !(heroReducedMotion && heroReducedMotion.matches);
}

function renderHeroClock() {
  const node = el("hero-clock");
  if (!node) return;
  const now = new Date();
  const p = heroClockParts(now);
  const seconds = heroShowSeconds()
    ? `<span class="hero-clock-sec" aria-hidden="true">:${p.second}</span>`
    : "";
  node.dateTime = now.toISOString();
  node.innerHTML =
    `<span class="hero-sr">Time in New York: ${escapeHtml(HERO_SPOKEN_FORMAT.format(now))}</span>` +
    `<span class="hero-clock-date" aria-hidden="true">${p.weekday} ${p.month} ${p.day}</span>` +
    `<span class="hero-clock-time" aria-hidden="true"><strong>${p.hour}:${p.minute}</strong>${seconds}` +
    ` <span class="hero-clock-zone">${p.dayPeriod} ET</span></span>`;
}

// Ticks on the second boundary when seconds show, else on the minute boundary.
function scheduleHeroClock() {
  clearTimeout(heroClockTimer);
  renderHeroClock();
  const now = Date.now();
  const step = heroShowSeconds() ? 1000 : 60_000;
  heroClockTimer = setTimeout(scheduleHeroClock, step - (now % step) + 20);
}

// -- Sentence ---------------------------------------------------------------------

function heroEnvelope(key) {
  const entry = state.get(key);
  return entry ? entry.envelope : null;
}

function heroSegmentTitle(key, envelope, observedIso) {
  const bits = [`Source: ${HERO_SOURCES[key]}`];
  if (observedIso) bits.push(`observed ${nycTime(observedIso)} ET`);
  if (envelope && envelope.fetched_at) {
    const st = feedState(envelope);
    bits.push(
      st === "stale"
        ? `stale, last good ${nycTime(envelope.fetched_at)} ET`
        : `fetched ${nycTime(envelope.fetched_at)} ET`
    );
  }
  if (envelope && envelope.error) bits.push(envelope.error.message);
  return bits.join(" · ");
}

// One segment: {key, state, html, text}. `null` when the feed has nothing to say yet
// (no envelope) or is awaiting its key (the freshness line names that instead).
function heroSegment(key, envelope, body) {
  if (!envelope) return null;
  const st = feedState(envelope);
  if (st === "awaiting") return null;
  if (st === "down") {
    const label = HERO_DOWN_LABEL[key];
    return {
      key,
      state: "down",
      text: `${label} down`,
      html: `${stateMarkHtml("down")}${escapeHtml(label)} <span class="hero-flag">down</span>`,
      title: heroSegmentTitle(key, envelope),
    };
  }
  const content = body(envelope);
  if (!content) return null;
  // A number never wraps away from its unit ("1,977 / buses"): no-break space after it.
  const glued = content.html.replace(/<\/strong>(\+?) /g, "</strong>$1\u00a0").replace(/^AQI /, "AQI\u00a0");
  const asOf = envelope.fetched_at ? nycTime(envelope.fetched_at) : "";
  const staleFlag =
    st === "stale"
      ? ` ${stateMarkHtml("stale")}<span class="hero-flag">stale${asOf ? `, last good ${escapeHtml(asOf)}` : ""}</span>`
      : "";
  const sr = st !== "stale" && asOf ? `<span class="hero-sr"> (as of ${escapeHtml(asOf)})</span>` : "";
  return {
    key,
    state: st,
    text: content.text + (st === "stale" ? " (stale)" : ""),
    html: glued + staleFlag + sr,
    title: heroSegmentTitle(key, envelope, content.observed),
  };
}

function heroTrains(env) {
  const trains = subwayTrains(env.records);
  if (!trains.length) return null;
  const lines = new Set(trains.map((t) => t.route_id)).size;
  const floor = env.truncated ? "+" : "";
  return {
    text: `${trains.length.toLocaleString("en-US")}${floor} trains on ${lines} lines`,
    html: `${heroNum(trains.length)}${floor} trains on ${heroNum(lines)} lines`,
  };
}

function heroDisrupted(env) {
  const counts = typeof alertsBoardSummary === "function" ? alertsBoardSummary() : null;
  if (!counts) return null;
  const n = counts.suspended + counts.delays + counts.change;
  const floor = env.truncated ? "+" : "";
  const noun = n === 1 && !floor ? "line" : "lines";
  return {
    n,
    text: `${n}${floor} ${noun} disrupted`,
    html: `${heroNum(n)}${floor} ${noun} disrupted`,
  };
}

function heroBuses(env) {
  if (!env.records.length) return null;
  const floor = env.truncated ? "+" : "";
  return {
    text: `${env.records.length.toLocaleString("en-US")}${floor} buses`,
    html: `${heroNum(env.records.length)}${floor} buses`,
  };
}

function heroBikes(env) {
  if (!env.records.length) return null;
  const total = env.records.reduce((sum, r) => sum + (r.bikes_available || 0), 0);
  const floor = env.truncated ? "+" : "";
  return {
    text: `${total.toLocaleString("en-US")}${floor} bikes available`,
    html: `${heroNum(total)}${floor} bikes available`,
  };
}

function heroWeather(env) {
  const report =
    env.records.find((r) => r.observation && r.observation.temperature_c != null) ||
    env.records.find((r) => r.observation && r.observation.text);
  if (!report) return null;
  const obs = report.observation;
  const sky = obs.text ? obs.text.toLowerCase() : "";
  if (obs.temperature_c == null) {
    return sky ? { text: sky, html: escapeHtml(sky), observed: obs.observed_at } : null;
  }
  const t = Math.round(obs.temperature_c);
  return {
    text: `${t}°C${sky ? ` ${sky}` : ""}`,
    html: `<strong class="hero-num">${t}</strong>°C${sky ? ` ${escapeHtml(sky)}` : ""}`,
    observed: obs.observed_at,
  };
}

function heroAir(env) {
  const values = env.records.map((r) => r.us_aqi).filter((v) => v != null);
  if (!values.length) return null;
  // The worst reading in the city, as the tile shows it: an average would be a number
  // no grid cell measured.
  const worst = Math.max(...values);
  const band = aqiBand(worst).toLowerCase();
  return {
    text: `AQI ${worst} ${band}`,
    html: `AQI ${heroNum(worst)} ${escapeHtml(band)}`,
    observed: env.records.find((r) => r.us_aqi === worst).observed_at,
  };
}

function heroSegments() {
  const alertsEnv = typeof lastAlertsEnvelope !== "undefined" ? lastAlertsEnvelope : null;
  const weatherEnv = typeof lastWeatherEnvelope !== "undefined" ? lastWeatherEnvelope : null;
  let disruptedN = null;
  const segs = [
    heroSegment("trains", heroEnvelope("subway_arrivals"), heroTrains),
    heroSegment("disrupted", alertsEnv, (env) => {
      const c = heroDisrupted(env);
      if (c) disruptedN = c.n;
      return c;
    }),
    // Weather and air before buses and bikes: on a phone the sentence clamps to two
    // lines, and the conditions outside matter to more readers than fleet counts.
    heroSegment("weather", weatherEnv, heroWeather),
    heroSegment("air", heroEnvelope("air_quality"), heroAir),
    heroSegment("buses", heroEnvelope("mta_bus"), heroBuses),
    heroSegment("bikes", heroEnvelope("citibike"), heroBikes),
  ].filter(Boolean);
  return { segs, disruptedN };
}

function heroSummaryHtml(segs) {
  return segs
    .map(
      (s) =>
        `<span class="hero-seg" data-key="${s.key}" data-state="${s.state}" title="${escapeHtml(
          s.title
        )}">${s.html}</span>`
    )
    // A no-break space before the dot: a wrapped line never starts with a separator.
    .join(`<span class="hero-dot" aria-hidden="true">\u00a0· </span>`);
}

function renderHero() {
  if (updatesPaused) return;
  const summary = el("hero-summary");
  if (!summary) return;
  const { segs, disruptedN } = heroSegments();
  if (segs.length) {
    const html = heroSummaryHtml(segs);
    if (html !== heroLastSummaryHtml) {
      summary.innerHTML = html;
      heroLastSummaryHtml = html;
    }
    summary.dataset.state = "ready";
  }
  renderHeroFresh();
  heroConsiderAnnouncing(segs, disruptedN);
}

// The phone header hides the status chip's words, so the hero carries the freshness
// line itself there (CSS shows #hero-fresh only under 600px).
function renderHeroFresh() {
  const node = el("hero-fresh");
  if (!node || typeof lastHealth === "undefined" || !lastHealth) return;
  const summary = healthSummary(lastHealth);
  const text = healthSentence(summary);
  // On a phone the collapsed header shows this line only when something is wrong (stale,
  // down or still loading); "all current" is carried by the status dot. Never hidden then.
  const degraded = summary.stale.length + summary.down.length + summary.pending.length > 0;
  node.dataset.state = degraded ? "degraded" : "ok";
  if (text === heroLastFreshText) return;
  heroLastFreshText = text;
  node.textContent = text;
}

// -- Polite live region -------------------------------------------------------------

function heroLiveRegion() {
  let node = el("hero-live");
  if (!node) {
    node = document.createElement("p");
    node.id = "hero-live";
    node.className = "hero-sr";
    node.setAttribute("role", "status");
    node.setAttribute("aria-live", "polite");
    node.setAttribute("aria-atomic", "true");
    document.body.appendChild(node);
  }
  return node;
}

function heroSay(message) {
  const node = heroLiveRegion();
  // Clear first so an identical message is still spoken after a later change.
  node.textContent = "";
  setTimeout(() => {
    node.textContent = message;
  }, 50);
}

// Material = the disrupted-line count moved between two known values, or a segment went
// down or came back. A feed's first appearance only extends the baseline, silently.
function heroMaterialChange(segs, disruptedN) {
  let changed = false;
  if (heroAnnounced.disrupted !== null && disruptedN !== null && disruptedN !== heroAnnounced.disrupted) {
    changed = true;
  }
  for (const s of segs) {
    const up = s.state === "down" ? "down" : "up";
    const before = heroAnnounced.states[s.key];
    if (before && before !== up) changed = true;
  }
  return changed;
}

function heroAbsorbBaseline(segs, disruptedN) {
  if (disruptedN !== null && heroAnnounced.disrupted === null) heroAnnounced.disrupted = disruptedN;
  for (const s of segs) {
    if (!heroAnnounced.states[s.key]) heroAnnounced.states[s.key] = s.state === "down" ? "down" : "up";
  }
}

function heroConsiderAnnouncing(segs, disruptedN) {
  if (!heroMaterialChange(segs, disruptedN)) {
    heroAbsorbBaseline(segs, disruptedN);
    return;
  }
  const wait = heroLastAnnounceAt + HERO_ANNOUNCE_MIN_MS - Date.now();
  if (wait > 0) {
    // Too soon: look again when the window opens, with whatever is current then.
    if (!heroAnnounceTimer) {
      heroAnnounceTimer = setTimeout(() => {
        heroAnnounceTimer = null;
        if (!updatesPaused) renderHero();
      }, wait + 50);
    }
    return;
  }
  heroLastAnnounceAt = Date.now();
  heroAnnounced = { disrupted: disruptedN, states: {} };
  for (const s of segs) heroAnnounced.states[s.key] = s.state === "down" ? "down" : "up";
  heroSay(`New York now: ${segs.map((s) => s.text).join(", ")}.`);
}

// -- Pause ------------------------------------------------------------------------------

function renderHeroPaused() {
  const hero = el("hero");
  const button = el("pause-button");
  const note = el("hero-paused");
  const paused = Boolean(updatesPaused);
  if (hero) hero.dataset.paused = paused ? "true" : "false";
  if (button) {
    button.setAttribute("aria-pressed", paused ? "true" : "false");
    const label = button.querySelector(".pause-button-label");
    if (label) label.textContent = paused ? "Resume updates" : "Pause updates";
    button.title = paused ? "Resume live updates and fetch current data (P)" : "Pause all live updates (P)";
  }
  if (note) {
    note.hidden = !paused;
    note.textContent = paused && heroPausedAt ? `Paused at ${nycTime(heroPausedAt)}` : "";
  }
}

// `fromKey`: the "p" shortcut speaks the new state; a button press does not, because
// the button's own aria-pressed change is already announced with it.
function toggleHeroPause(fromKey) {
  if (typeof setUpdatesPaused !== "function") return;
  const pausing = !updatesPaused;
  heroPausedAt = pausing ? new Date() : null;
  const done = setUpdatesPaused(pausing);
  renderHeroPaused();
  scheduleHeroClock(); // seconds stop while paused
  if (pausing) {
    if (fromKey === true) heroSay(`Updates paused at ${nycTime(heroPausedAt)}.`);
    return;
  }
  // Unfreeze ages and the hero right away; the refetch then lands real numbers.
  if (typeof refreshAges === "function") refreshAges();
  if (fromKey === true) heroSay("Updates resumed.");
  Promise.resolve(done).then(() => renderHero());
}

function heroIsTyping(ev) {
  const typing = (node) =>
    Boolean(node) &&
    node.nodeType === 1 &&
    (node.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(node.tagName));
  return typing(ev.target) || typing(document.activeElement);
}

// "p" toggles pause, with app.js's guards: not mid-IME, not with Ctrl/Cmd/Alt, not
// while typing, not while the help dialog is open, not if someone already handled it.
function heroKeydown(ev) {
  if (ev.defaultPrevented || ev.isComposing || ev.keyCode === 229) return;
  if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
  if (heroIsTyping(ev)) return;
  if (typeof isShortcutsOpen === "function" && isShortcutsOpen()) return;
  if (!ev.key || ev.key.toLowerCase() !== "p") return;
  ev.preventDefault();
  toggleHeroPause(true);
}

// -- Boot ------------------------------------------------------------------------------

function initHero() {
  const hero = el("hero");
  if (!hero) return;
  // The paused note and the phone freshness line live in the hero; created here so
  // index.html stays untouched.
  if (!el("hero-paused")) {
    const note = document.createElement("span");
    note.id = "hero-paused";
    note.className = "hero-paused";
    note.hidden = true;
    hero.insertBefore(note, el("hero-summary"));
  }
  if (!el("hero-fresh")) {
    const fresh = document.createElement("p");
    fresh.id = "hero-fresh";
    fresh.className = "hero-fresh";
    hero.appendChild(fresh);
  }
  // Phone only (CSS hides it above 600px): the header collapses to one line, clock and
  // the start of the sentence; this expands the whole sentence and the freshness line.
  // Screen readers always get the full sentence, collapsed or not.
  if (!el("hero-more")) {
    const more = document.createElement("button");
    more.type = "button";
    more.id = "hero-more";
    more.className = "hero-more";
    more.setAttribute("aria-expanded", "false");
    more.setAttribute("aria-controls", "hero-summary");
    more.textContent = "More";
    more.addEventListener("click", () => {
      const open = hero.dataset.expanded !== "true";
      hero.dataset.expanded = open ? "true" : "false";
      more.setAttribute("aria-expanded", open ? "true" : "false");
      more.textContent = open ? "Less" : "More";
    });
    hero.insertBefore(more, el("hero-fresh"));
  }
  // The clock's spoken form lives in its own visually hidden text, refreshed with it.
  const clock = el("hero-clock");
  if (clock) clock.removeAttribute("aria-label");
  // One polite region for the page's data: the status chip used to be a live region
  // too, which spoke on every health tick. Its text stays visible and in the title.
  const chip = el("status-chip");
  if (chip) {
    chip.removeAttribute("aria-live");
    chip.removeAttribute("role");
  }
  heroLiveRegion();

  heroReducedMotion = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;
  if (heroReducedMotion && heroReducedMotion.addEventListener) {
    heroReducedMotion.addEventListener("change", scheduleHeroClock);
  }
  scheduleHeroClock();

  const button = el("pause-button");
  if (button) {
    if (!button.querySelector(".pause-glyph")) {
      const glyph = document.createElement("i");
      glyph.className = "pause-glyph";
      glyph.setAttribute("aria-hidden", "true");
      button.insertBefore(glyph, button.firstChild);
    }
    button.addEventListener("click", () => toggleHeroPause(false));
  }
  document.addEventListener("keydown", heroKeydown);
  renderHeroPaused();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initHero);
} else {
  initHero();
}
