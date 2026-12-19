/*
 * Page layout: the sidebar's three tabs, the phone/tablet bottom sheet, and the demo
 * badge. Loaded after insights.js and before data-sync.js/app.js; it owns no data and
 * never fetches a feed. Its one request is a single GET /api, to learn whether the
 * server is replaying a recorded demo snapshot.
 *
 * Globals it reads, all optional:
 *   window.linesNotGood  number of subway lines not in good service (set by the panels
 *                        code). Missing or non-numeric means no count badge on the tab.
 * Globals it defines:
 *   selectSidebarTab(name, opts)   "now" | "alerts" | "layers" | "feeds"
 *   setSheetSnap(snap)             "peek" | "half" | "full"; a no-op on desktop
 */

const SIDEBAR_TABS = ["now", "alerts", "layers", "feeds"];
const DEFAULT_TAB = "now";
// The selected tab lives in the query string (`?tab=alerts`), not in the hash: the hash
// is app.js's `#zoom/lat/lon` map deep link, whose parser is anchored (`^#z/lat/lon$`)
// and whose writer replaces the whole hash on every moveend. A query param survives
// both untouched, because history.replaceState("#...") keeps the current search part.
const TAB_PARAM = "tab";

const SHEET_QUERY = "(max-width: 900px)";
const SHEET_SNAPS = ["peek", "half", "full"];
const SHEET_HALF_RATIO = 0.5;
// Full height stops short of the top bar by this much, so a sliver of map stays visible
// and the sheet still reads as a sheet over the map rather than a new page.
const SHEET_FULL_GAP_PX = 16;
// Used only until the "Right now" row has been measured once.
const SHEET_PEEK_FALLBACK_PX = 220;
// A drag shorter than this is a tap on the handle, not a drag.
const SHEET_DRAG_THRESHOLD_PX = 6;
// Flick speed (px/ms) past which the sheet moves one snap in the flick's direction,
// regardless of where it was released.
const SHEET_FLICK_SPEED = 0.5;
const LINES_NOT_GOOD_POLL_MS = 2000;

let currentTab = DEFAULT_TAB;
const tabScroll = { now: 0, alerts: 0, layers: 0, feeds: 0 };
let sheetSnap = "peek";
let sheetPeekPx = SHEET_PEEK_FALLBACK_PX;
let sheetMedia = null;

function isSheetLayout() {
  return Boolean(sheetMedia && sheetMedia.matches);
}

// --- Tabs -------------------------------------------------------------------------

function tabFromUrl() {
  const value = new URLSearchParams(location.search).get(TAB_PARAM);
  return SIDEBAR_TABS.includes(value) ? value : DEFAULT_TAB;
}

function writeTabToUrl(name) {
  const url = new URL(location.href);
  if (name === DEFAULT_TAB) url.searchParams.delete(TAB_PARAM);
  else url.searchParams.set(TAB_PARAM, name);
  if (url.href !== location.href) history.replaceState(history.state, "", url.href);
}

function selectSidebarTab(name, { focus = false, persist = true } = {}) {
  if (!SIDEBAR_TABS.includes(name)) return false;
  const panel = el("panel");
  if (panel && name !== currentTab) tabScroll[currentTab] = panel.scrollTop;
  for (const tab of SIDEBAR_TABS) {
    const button = el(`tab-${tab}`);
    const tabpanel = el(`tabpanel-${tab}`);
    const selected = tab === name;
    if (button) {
      button.setAttribute("aria-selected", selected ? "true" : "false");
      button.tabIndex = selected ? 0 : -1;
    }
    if (tabpanel) tabpanel.hidden = !selected;
  }
  const changed = name !== currentTab;
  currentTab = name;
  if (panel) {
    panel.dataset.tab = name;
    if (changed) panel.scrollTop = tabScroll[name] || 0;
  }
  if (focus) {
    const button = el(`tab-${name}`);
    if (button) button.focus({ preventScroll: true });
  }
  if (persist) writeTabToUrl(name);
  // On a phone, picking a tab from the peeked sheet means "show me this": open it.
  if (changed && isSheetLayout() && sheetSnap === "peek") setSheetSnap("half");
  return true;
}

function onTablistKeydown(ev) {
  const index = SIDEBAR_TABS.indexOf(currentTab);
  let next = null;
  if (ev.key === "ArrowRight") next = SIDEBAR_TABS[(index + 1) % SIDEBAR_TABS.length];
  else if (ev.key === "ArrowLeft")
    next = SIDEBAR_TABS[(index - 1 + SIDEBAR_TABS.length) % SIDEBAR_TABS.length];
  else if (ev.key === "Home") next = SIDEBAR_TABS[0];
  else if (ev.key === "End") next = SIDEBAR_TABS[SIDEBAR_TABS.length - 1];
  if (!next) return;
  ev.preventDefault();
  selectSidebarTab(next, { focus: true });
}

function isTypingElement(node) {
  if (!node || node.nodeType !== 1) return false;
  if (node.isContentEditable) return true;
  return node.tagName === "INPUT" || node.tagName === "TEXTAREA" || node.tagName === "SELECT";
}

// Shift+1/2/3/4 select a tab. Plain digits already toggle layers (app.js), so the tabs
// take the shifted row; matched on `code`, not `key`, because Shift+1 is "!" on US
// layouts and something else elsewhere. Same guards as app.js's shortcut layer: never
// while typing, never with Ctrl/Cmd/Alt, never while the help dialog is open.
function onGlobalTabShortcut(ev) {
  if (ev.defaultPrevented || ev.isComposing) return;
  if (!ev.shiftKey || ev.ctrlKey || ev.metaKey || ev.altKey) return;
  const match = /^Digit([1-9])$/.exec(ev.code || "");
  if (!match) return;
  const index = Number(match[1]) - 1;
  if (index >= SIDEBAR_TABS.length) return;
  if (isTypingElement(ev.target) || isTypingElement(document.activeElement)) return;
  const help = el("shortcuts-overlay");
  if (help && !help.hidden) return;
  ev.preventDefault();
  selectSidebarTab(SIDEBAR_TABS[index], { focus: true });
}

// --- Alerts count badge -----------------------------------------------------------

function readLinesNotGood() {
  const value = window.linesNotGood;
  return Number.isInteger(value) && value >= 0 ? value : null;
}

// The count is only shown next to the freshness of the feed it came from: the "Service
// alerts" tile's own status. If that feed is in error (or not loaded yet) there is no
// trustworthy count, so no badge; stale shows the badge in the stale colour.
function renderAlertsCount() {
  const badge = el("tab-alerts-count");
  const tab = el("tab-alerts");
  if (!badge || !tab) return;
  const count = readLinesNotGood();
  const tile = el("now-alerts");
  const status = tile ? tile.dataset.status : "loading";
  const usable = count !== null && count > 0 && (status === "fresh" || status === "stale");
  if (!usable) {
    badge.hidden = true;
    badge.textContent = "";
    tab.removeAttribute("title");
    tab.setAttribute("aria-label", "Alerts");
    return;
  }
  const ageNode = tile ? tile.querySelector(".now-age") : null;
  const age = ageNode && ageNode.textContent ? ageNode.textContent : status;
  const phrase = `${count} ${count === 1 ? "line" : "lines"} not in good service`;
  badge.hidden = false;
  badge.textContent = String(count);
  badge.dataset.status = status;
  tab.title = `${phrase} · ${age}`;
  tab.setAttribute("aria-label", `Alerts, ${phrase}${status === "stale" ? ", stale" : ""}`);
}

// --- Bottom sheet -----------------------------------------------------------------

function sheetAvailablePx() {
  const main = document.querySelector("main");
  return main ? main.clientHeight : window.innerHeight;
}

// Peek shows the handle, the search box, the tab bar and the first lines of the Now tab:
// the first row of the 2x2 "Right now" grid (trains and disruptions). Measured from the
// live layout whenever the Now tab is showing (the row's height depends on the font and
// on what the tiles say), remembered for the other tabs, and never more than
// SHEET_PEEK_MAX_RATIO of the screen so the map stays the first thing people see.
const SHEET_PEEK_MAX_RATIO = 0.45;
function measureSheetPeek() {
  const panel = el("panel");
  const tile = document.querySelector("#tabpanel-now .now-grid > .now-tile");
  if (!panel || !tile || tile.offsetParent === null) return sheetPeekPx;
  const panelTop = panel.getBoundingClientRect().top;
  const bottom = tile.getBoundingClientRect().bottom - panelTop + panel.scrollTop;
  if (bottom > 0) {
    sheetPeekPx = Math.round(Math.min(bottom + 12, sheetAvailablePx() * SHEET_PEEK_MAX_RATIO));
  }
  return sheetPeekPx;
}

function sheetHeightFor(snap) {
  const available = sheetAvailablePx();
  const full = Math.max(available - SHEET_FULL_GAP_PX, 0);
  if (snap === "full") return full;
  const peek = Math.min(measureSheetPeek(), full);
  if (snap === "half") {
    // Half the screen, but always a real step between peek and full: on a 390x844 phone
    // the peek content (search, tabs, the now-grid) was within 28 px of half, so the middle
    // snap did nothing. Never less than halfway from peek to full.
    const ratio = Math.round(available * SHEET_HALF_RATIO);
    return Math.min(Math.max(ratio, Math.round((peek + full) / 2)), full);
  }
  return peek;
}

function applySheetHeight(px) {
  const main = document.querySelector("main");
  if (main) main.style.setProperty("--sheet-h", `${Math.round(px)}px`);
}

const SHEET_NEXT_LABEL = { peek: "expand", half: "expand to full height", full: "collapse" };

function setSheetSnap(snap) {
  if (!SHEET_SNAPS.includes(snap)) return false;
  sheetSnap = snap;
  const panel = el("panel");
  const handle = el("sheet-handle");
  if (panel) panel.dataset.snap = snap;
  if (!isSheetLayout()) return false;
  applySheetHeight(sheetHeightFor(snap));
  if (handle) {
    handle.setAttribute("aria-expanded", snap === "peek" ? "false" : "true");
    handle.setAttribute(
      "aria-label",
      `Panel height: ${snap}. Press to ${SHEET_NEXT_LABEL[snap]}; arrow keys step up or down.`
    );
  }
  if (snap === "peek" && panel) panel.scrollTop = 0;
  return true;
}

function cycleSheet() {
  const next = { peek: "half", half: "full", full: "peek" }[sheetSnap];
  setSheetSnap(next);
}

function stepSheet(direction) {
  const index = SHEET_SNAPS.indexOf(sheetSnap);
  const next = SHEET_SNAPS[Math.min(Math.max(index + direction, 0), SHEET_SNAPS.length - 1)];
  setSheetSnap(next);
}

function nearestSnap(px, velocity) {
  const heights = SHEET_SNAPS.map((snap) => sheetHeightFor(snap));
  if (Math.abs(velocity) > SHEET_FLICK_SPEED) {
    // Upward flick (negative pointer velocity) grows the sheet one step.
    const above = heights.findIndex((h) => h > px + 1);
    const below = heights.map((h, i) => (h < px - 1 ? i : -1)).filter((i) => i >= 0).pop();
    if (velocity < 0 && above !== -1) return SHEET_SNAPS[above];
    if (velocity > 0 && below !== undefined) return SHEET_SNAPS[below];
  }
  let best = 0;
  for (let i = 1; i < heights.length; i++) {
    if (Math.abs(heights[i] - px) < Math.abs(heights[best] - px)) best = i;
  }
  return SHEET_SNAPS[best];
}

// Where a drag may start: the handle always; the tab bar always (it never scrolls); and
// anywhere on the sheet while it is peeked, because a peeked sheet has nothing to scroll.
// Half and full sheets scroll their content, so a drag there starts only from the handle
// or the tab bar: the content's own scroll never fights the sheet.
function canStartSheetDrag(target) {
  if (!target || !target.closest) return false;
  if (target.closest("#sheet-handle") || target.closest("#panel-tabs")) return true;
  if (sheetSnap !== "peek") return false;
  // Text entry keeps its own gestures (caret placement, selection).
  return !target.closest("input, textarea, select");
}

function initSheetDrag(handle) {
  const panel = el("panel");
  let drag = null;
  let suppressClickUntil = 0;
  panel.addEventListener("pointerdown", (ev) => {
    if (!isSheetLayout() || (ev.pointerType === "mouse" && ev.button !== 0)) return;
    if (!canStartSheetDrag(ev.target)) return;
    drag = {
      id: ev.pointerId,
      startY: ev.clientY,
      startH: panel.getBoundingClientRect().height,
      lastY: ev.clientY,
      lastT: ev.timeStamp,
      velocity: 0,
      moved: false,
      scrollTop: panel.scrollTop,
    };
  });
  panel.addEventListener("pointermove", (ev) => {
    if (!drag || ev.pointerId !== drag.id) return;
    const dy = ev.clientY - drag.startY;
    if (!drag.moved && Math.abs(dy) < SHEET_DRAG_THRESHOLD_PX) return;
    if (!drag.moved) {
      drag.moved = true;
      panel.classList.add("is-dragging");
      // Capture only once it is a drag, so a plain tap still clicks what it landed on.
      try {
        panel.setPointerCapture(ev.pointerId);
      } catch (_err) {
        /* the pointer may already be gone */
      }
    }
    const dt = Math.max(ev.timeStamp - drag.lastT, 1);
    drag.velocity = (ev.clientY - drag.lastY) / dt;
    drag.lastY = ev.clientY;
    drag.lastT = ev.timeStamp;
    const height = Math.min(Math.max(drag.startH - dy, sheetHeightFor("peek")), sheetHeightFor("full"));
    applySheetHeight(height);
    // A drag moves the sheet, never its content (no selection autoscroll either).
    if (panel.scrollTop !== drag.scrollTop) panel.scrollTop = drag.scrollTop;
    ev.preventDefault();
  });
  const finish = (ev) => {
    if (!drag || ev.pointerId !== drag.id) return;
    const wasDrag = drag.moved;
    const velocity = drag.velocity;
    drag = null;
    panel.classList.remove("is-dragging");
    if (!wasDrag) return; // a tap: the click handler (handle) or the control itself acts
    suppressClickUntil = performance.now() + 400;
    setSheetSnap(nearestSnap(panel.getBoundingClientRect().height, velocity));
  };
  panel.addEventListener("pointerup", finish);
  panel.addEventListener("pointercancel", finish);
  // The click that ends a drag is not a tap on whatever was under the finger.
  panel.addEventListener(
    "click",
    (ev) => {
      if (performance.now() < suppressClickUntil) {
        suppressClickUntil = 0;
        ev.preventDefault();
        ev.stopPropagation();
      }
    },
    true
  );
  handle.addEventListener("click", () => cycleSheet());
  handle.addEventListener("keydown", (ev) => {
    if (ev.key === "ArrowUp") stepSheet(1);
    else if (ev.key === "ArrowDown") stepSheet(-1);
    else if (ev.key === "Home") setSheetSnap("full");
    else if (ev.key === "End") setSheetSnap("peek");
    else return;
    ev.preventDefault();
  });
}

// The MapLibre attribution is created by app.js once the map loads, and its height
// changes when it expands, collapses or wraps. Its measured height goes into
// --map-attrib-h on <main>, so layout.css keeps the legend above it on a phone.
function watchAttribution() {
  const main = document.querySelector("main");
  const mapNode = el("map");
  if (!main || !mapNode || typeof ResizeObserver !== "function") return;
  let observed = null;
  const measure = () => {
    const ctrl = mapNode.querySelector(".maplibregl-ctrl-bottom-right");
    if (!ctrl) return;
    const h = Math.ceil(ctrl.getBoundingClientRect().height);
    main.style.setProperty("--map-attrib-h", `${h}px`);
  };
  const attach = () => {
    const ctrl = mapNode.querySelector(".maplibregl-ctrl-bottom-right");
    if (!ctrl || ctrl === observed) return false;
    observed = ctrl;
    new ResizeObserver(measure).observe(ctrl);
    measure();
    return true;
  };
  if (attach()) return;
  const mo = new MutationObserver(() => {
    if (attach()) mo.disconnect();
  });
  mo.observe(mapNode, { childList: true, subtree: true });
}

// Keyboard and screen-reader users can reach every control in the sheet: moving focus
// to something the peeked sheet cuts off opens it to half (or full, if half would still
// hide it), then scrolls it into view.
function onPanelFocusIn(ev) {
  if (!isSheetLayout() || sheetSnap === "full") return;
  const panel = el("panel");
  const target = ev.target;
  if (!panel || !target || target === el("sheet-handle")) return;
  // The results dropdown opens below the search box, which peek would clip.
  if (target === el("search-input")) {
    if (sheetSnap === "peek") setSheetSnap("half");
    return;
  }
  // Peek clips everything in the tab panels below the Right-now row, and the browser
  // may already have scrolled the (overflow: hidden) sheet to show the target, so any
  // focus inside a tab panel opens the sheet rather than trusting the target's rect.
  const inTabpanel = Boolean(target.closest && target.closest('[role="tabpanel"]'));
  if (sheetSnap === "peek" && inTabpanel && target.id !== "tabpanel-now") {
    setSheetSnap("half");
  } else {
    const panelRect = panel.getBoundingClientRect();
    const rect = target.getBoundingClientRect();
    if (rect.bottom <= panelRect.bottom && rect.top >= panelRect.top) return;
    if (sheetSnap === "peek") setSheetSnap("half");
  }
  requestAnimationFrame(() => {
    const r = target.getBoundingClientRect();
    const p = panel.getBoundingClientRect();
    if (r.bottom > p.bottom || r.top < p.top) target.scrollIntoView({ block: "nearest" });
  });
}

function onSheetMediaChange() {
  const main = document.querySelector("main");
  if (isSheetLayout()) {
    setSheetSnap(sheetSnap);
  } else if (main) {
    main.style.removeProperty("--sheet-h");
  }
}

function initSheet() {
  sheetMedia = window.matchMedia(SHEET_QUERY);
  if (typeof sheetMedia.addEventListener === "function") {
    sheetMedia.addEventListener("change", onSheetMediaChange);
  }
  const handle = el("sheet-handle");
  if (handle && el("panel")) initSheetDrag(handle);
  watchAttribution();
  const panel = el("panel");
  if (panel) panel.addEventListener("focusin", onPanelFocusIn);
  window.addEventListener("resize", () => {
    if (isSheetLayout() && !(panel && panel.classList.contains("is-dragging"))) {
      setSheetSnap(sheetSnap);
    }
  });
  setSheetSnap("peek");
  // The Right-now tiles grow once their numbers land; re-measure peek when they do.
  const grid = document.querySelector("#tabpanel-now .now-grid");
  if (grid && typeof ResizeObserver === "function") {
    new ResizeObserver(() => {
      if (isSheetLayout() && sheetSnap === "peek") setSheetSnap("peek");
    }).observe(grid);
  }
}

// --- Demo badge -------------------------------------------------------------------

const NY_TIME = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
});
const NY_TIME_FULL = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  weekday: "short",
  year: "numeric",
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
  timeZoneName: "short",
});

function formatNyTime(iso, formatter) {
  const date = iso ? new Date(iso) : null;
  if (!date || Number.isNaN(date.getTime())) return null;
  return formatter.format(date);
}

function demoAgeText(iso) {
  const ms = Date.now() - new Date(iso).getTime();
  if (!Number.isFinite(ms) || ms < 0) return "";
  const minutes = Math.round(ms / 60000);
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours} h ago`;
  return `${Math.round(hours / 24)} days ago`;
}

function setDemoPopoverOpen(open) {
  const badge = el("demo-badge");
  const popover = el("demo-popover");
  if (!badge || !popover) return;
  popover.hidden = !open;
  badge.setAttribute("aria-expanded", open ? "true" : "false");
  if (open) {
    const rect = badge.getBoundingClientRect();
    const width = Math.min(320, window.innerWidth - 16);
    const left = Math.min(Math.max(rect.left, 8), window.innerWidth - width - 8);
    popover.style.left = `${Math.round(left)}px`;
    popover.style.top = `${Math.round(rect.bottom + 8)}px`;
    popover.style.width = `${Math.round(width)}px`;
  }
}

function showDemoBadge(demo) {
  const badge = el("demo-badge");
  if (!badge) return;
  const short = formatNyTime(demo.recorded_at, NY_TIME);
  const full = formatNyTime(demo.recorded_at, NY_TIME_FULL);
  badge.innerHTML =
    '<span class="demo-badge-tag">Demo</span>' +
    '<span class="demo-badge-text"><span class="demo-badge-long">recorded </span>' +
    `${escapeHtml(short ? `${short} ET` : "at an unknown time")}</span>`;
  badge.title = "Recorded data, not live. Click for details.";
  badge.hidden = false;
  document.body.classList.add("is-demo");
  const chip = el("connection-badge");
  if (chip && chip.dataset.mode === "live") setConnection("live", "Live"); // re-labels as Replay
  const recorded = el("demo-popover-recorded");
  if (recorded) {
    recorded.textContent = full
      ? `Recorded ${full}${demoAgeText(demo.recorded_at) ? ` (${demoAgeText(demo.recorded_at)})` : ""}.`
      : "Recording time unknown: the server did not report a valid recorded_at.";
  }
  const note = el("demo-popover-note");
  if (note) {
    note.textContent = demo.note || "";
    note.hidden = !demo.note;
  }
}

async function loadDemoState() {
  let body = null;
  try {
    const response = await fetch("/api", { cache: "no-store" });
    if (!response.ok) return; // unknown: say nothing rather than guess "demo" or "live"
    body = await response.json();
  } catch (_err) {
    return;
  }
  const demo = body && body.demo;
  if (demo && demo.enabled) showDemoBadge(demo);
}

function initDemoBadge() {
  const badge = el("demo-badge");
  const popover = el("demo-popover");
  if (!badge || !popover) return;
  badge.addEventListener("click", () => setDemoPopoverOpen(popover.hidden));
  document.addEventListener("click", (ev) => {
    if (popover.hidden) return;
    if (badge.contains(ev.target) || popover.contains(ev.target)) return;
    setDemoPopoverOpen(false);
  });
  // Capture phase on window: runs before app.js's document-level Escape handling, so
  // one Escape closes this popover and nothing else.
  window.addEventListener(
    "keydown",
    (ev) => {
      if (ev.key !== "Escape" || popover.hidden) return;
      ev.preventDefault();
      setDemoPopoverOpen(false);
      badge.focus({ preventScroll: true });
    },
    true
  );
  window.addEventListener("resize", () => {
    if (!popover.hidden) setDemoPopoverOpen(true);
  });
  loadDemoState();
}

// --- Boot -------------------------------------------------------------------------

function initLayout() {
  const tablist = el("panel-tabs");
  if (tablist) {
    tablist.addEventListener("keydown", onTablistKeydown);
    for (const name of SIDEBAR_TABS) {
      const button = el(`tab-${name}`);
      if (button) button.addEventListener("click", () => selectSidebarTab(name));
    }
  }
  document.addEventListener("keydown", onGlobalTabShortcut);
  selectSidebarTab(tabFromUrl(), { persist: false });
  initSheet();
  initDemoBadge();
  renderAlertsCount();
  document.addEventListener("lines-not-good", renderAlertsCount);
  setInterval(renderAlertsCount, LINES_NOT_GOOD_POLL_MS);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initLayout);
} else {
  initLayout();
}
