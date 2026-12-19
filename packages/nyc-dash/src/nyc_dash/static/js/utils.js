/*
 * Shared, dependency-free utilities. Every other script on this page loads after this
 * one and may use anything here; this file must never depend on anything else.
 */

function el(id) {
  return document.getElementById(id);
}

function hhmmss(iso) {
  if (!iso) return "unknown time";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleTimeString();
}

const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };

// Upstream text (restaurant names, 311 descriptors, camera names, GTFS stop names) is
// never trusted as markup: every detail panel and tooltip runs interpolated values
// through this before landing in innerHTML.
function escapeHtml(value) {
  if (value == null) return "";
  return String(value).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
}

function banner(message) {
  const node = el("banner");
  node.textContent = message;
  node.hidden = false;
}

function setConnection(mode, text) {
  const node = el("connection-badge");
  // A replayed demo snapshot is never "Live" (layout.js sets body.is-demo).
  const demo = document.body.classList.contains("is-demo");
  node.dataset.mode = demo && mode === "live" ? "demo" : mode;
  node.textContent = demo && mode === "live" ? "Replay" : text;
}

// -- Appended by the answer/mobile lane ----------------------------------------------
// Clock text in New York time, whatever the reader's own zone: every timestamp on the
// page reads against the hero's NYC clock. "10:14:03 AM" (or "10:14 AM" without seconds),
// prefixed with the weekday when it is not today in New York. null for a missing or
// unparseable time, so callers say "time unknown" instead of printing "Invalid Date".
const NY_CLOCK_SECONDS = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  hour: "numeric",
  minute: "2-digit",
  second: "2-digit",
});
const NY_CLOCK_MINUTES = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  hour: "numeric",
  minute: "2-digit",
});
const NY_DAY_KEY = new Intl.DateTimeFormat("en-CA", { timeZone: "America/New_York" });
const NY_WEEKDAY = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", weekday: "short" });

function nyClock(iso, { seconds = true } = {}) {
  if (!iso) return null;
  const d = iso instanceof Date ? iso : new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  const time = (seconds ? NY_CLOCK_SECONDS : NY_CLOCK_MINUTES).format(d);
  if (NY_DAY_KEY.format(d) === NY_DAY_KEY.format(new Date())) return time;
  return `${NY_WEEKDAY.format(d)} ${time}`;
}

// The page's status vocabulary as text plus a glyph shape, never colour alone:
// Live (filled dot), Stale (hollow ring), Down (cross), Awaiting key (dash). `state` is an
// envelope/provenance status ("fresh" | "stale" | "error" | "not_configured"), or an
// error kind of "not_configured", which is never "down". Styled in tokens.css (.st-mark).
const FEED_STATE_WORDS = { live: "Live", stale: "Stale", down: "Down", key: "Awaiting key" };

function feedStateKey(status, errorKind) {
  if (status === "not_configured" || errorKind === "not_configured") return "key";
  if (status === "fresh" || status === "live" || status === "ok") return "live";
  if (status === "stale") return "stale";
  return "down";
}

function feedStateMarkHtml(status, errorKind) {
  const key = feedStateKey(status, errorKind);
  return `<span class="st-mark" data-st="${key}"><span class="st-glyph" aria-hidden="true"></span>${FEED_STATE_WORDS[key]}</span>`;
}
