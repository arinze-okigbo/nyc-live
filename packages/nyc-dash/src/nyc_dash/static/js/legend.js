/*
 * Map legend (#map-legend, bottom-left of the map): lists only the layers that are
 * switched on and drawn, and only the encodings visible at the current zoom tier (a
 * hexbin ramp at city zoom, per-dock dots further in). Collapses to a single "Legend"
 * button; the choice is remembered in localStorage.
 *
 * Every colour below is read from the same constants map-layers.js draws with, so the
 * legend cannot drift from the map. refreshLegend() is called at the end of every
 * renderLayersNow (map-layers.js) and re-renders only when its signature changes
 * (tier, visible layers, 311 grid source, collapsed), so a wheel zoom costs a string
 * compare per frame.
 *
 * Depends on: utils.js (escapeHtml), icons.js (icon), state.js (state),
 * map-layers.js (FEEDS, zoomTier, currentZoom, colour constants, contrastInk).
 */

const LEGEND_STORAGE_KEY = "nyc-live.legend.collapsed";
const LEGEND_TIER_LABEL = { city: "City view", neighbourhood: "Neighbourhood", street: "Street" };
// deck.gl 9.0 HeatmapLayer's default colorRange (YlOrRd), which densityLayer keeps.
const LEGEND_HEAT_RAMP = ["#ffffb2", "#fed976", "#feb24c", "#fd8d3c", "#f03b20", "#bd0026"];

let legendCollapsed = false;
let legendSignature = "";

// With no saved choice, start collapsed on phones and tablets, where the open card
// covers much of the map above the bottom sheet; open on desktop.
const LEGEND_DEFAULT_COLLAPSED =
  typeof window.matchMedia === "function" && window.matchMedia("(max-width: 900px)").matches;
try {
  const saved = localStorage.getItem(LEGEND_STORAGE_KEY);
  legendCollapsed = saved === null ? LEGEND_DEFAULT_COLLAPSED : saved === "1";
} catch (err) {
  legendCollapsed = LEGEND_DEFAULT_COLLAPSED; // storage blocked (private mode, file://)
}

const rgbCss = (rgb, alpha) =>
  alpha == null ? `rgb(${rgb[0]},${rgb[1]},${rgb[2]})` : `rgba(${rgb[0]},${rgb[1]},${rgb[2]},${alpha})`;

// --- Swatches -----------------------------------------------------------------------

/** A dot in one colour; at street zoom a disc with the layer's pictogram knocked out,
 * the same shape the map draws there. */
function lgDot(rgb, glyph, extraClass) {
  const cls = `lg-dot${extraClass ? ` ${extraClass}` : ""}`;
  if (glyph) {
    const ink = rgbCss(contrastInk(rgb));
    return `<span class="${cls} lg-disc" style="background:${rgbCss(rgb)};color:${ink}">${icon(glyph)}</span>`;
  }
  return `<span class="${cls}" style="background:${rgbCss(rgb)}"></span>`;
}

/** The hollow-ring form of lgDot: the "not now" state of a status layer (scheduled
 * outage, offline camera, unranked incident), drawn exactly as ringProps draws it. */
function lgRing(rgb, glyph) {
  const inner = glyph ? icon(glyph) : "";
  return `<span class="lg-dot lg-ring${glyph ? " lg-disc" : ""}" style="border-color:${rgbCss(rgb)};color:${rgbCss(rgb)}">${inner}</span>`;
}

/** A disc carrying its value as text (restaurant grade letter, AQI number). */
function lgText(rgb, text) {
  return `<span class="lg-dot lg-disc lg-text" style="background:${rgbCss(rgb)};color:${rgbCss(contrastInk(rgb))}">${escapeHtml(text)}</span>`;
}

function lgRamp(colors) {
  const stops = colors.map((c) => (Array.isArray(c) ? rgbCss(c) : c)).join(",");
  return `<span class="lg-ramp" style="background:linear-gradient(90deg,${stops})"></span>`;
}

/** A cluster bubble with a count, filled or ringed exactly like clusterLayersFrom. */
function lgCluster(rgb, ring) {
  const style = ring
    ? `background:rgba(16,20,26,0.92);border-color:${rgbCss(rgb)};color:${rgbCss(rgb)}`
    : `background:${rgbCss(rgb, 0.82)};border-color:${rgbCss(rgb, 0.25)};color:${rgbCss(contrastInk(rgb))}`;
  return `<span class="lg-cluster" style="${style}">12</span>`;
}

function lgLine(colors) {
  const stops = colors.map((c) => rgbCss(c)).join(",");
  return `<span class="lg-line" style="background:linear-gradient(90deg,${stops})"></span>`;
}

/** "swatch label" pairs, in one row: the keys of a categorical encoding. */
function lgKeys(pairs) {
  return pairs
    .map(([swatch, label]) => `<span class="lg-key">${swatch}<span>${escapeHtml(label)}</span></span>`)
    .join("");
}

// One line per layer: name on the left, its keys on the right. The longer reading note
// ("brighter = more bikes") is the row's hover title, so the card stays one line a layer.
function lgRow(name, keysHtml, note) {
  const title = note ? ` title="${escapeHtml(`${name}: ${note}`)}"` : "";
  return `<li class="lg-row"${title}><span class="lg-name">${escapeHtml(name)}</span><span class="lg-keys">${keysHtml}</span></li>`;
}

// --- Per-layer entries ----------------------------------------------------------------
//
// Each returns the rows for its layer at `tier`, or "" when the layer draws nothing at
// that tier (cameras and restaurant grades at city zoom: those go in the footnote).

const SAMPLE_ROUTES = () => [ROUTE_COLORS["1"], ROUTE_COLORS["4"], ROUTE_COLORS.A, ROUTE_COLORS.N];

const LEGEND_ENTRIES = {
  subway_arrivals(tier) {
    const glyph = tier === "street" ? "subway" : null;
    const dots = SAMPLE_ROUTES()
      .slice(0, glyph ? 2 : 4)
      .map((c) => lgDot(c, glyph))
      .join("");
    const line = subwayShapesEnvelope && subwayShapesEnvelope.status !== "error"
      ? lgKeys([[lgLine(SAMPLE_ROUTES()), "line"]])
      : "";
    return lgRow(
      "Trains",
      `<span class="lg-key">${dots}<span>next stop</span></span>${line}`,
      "MTA line colours"
    );
  },
  air_quality(tier) {
    const street = tier === "street";
    const key = (rgb, sample) => (street ? lgText(rgb, sample) : lgDot(rgb, null));
    return lgRow(
      "Air (AQI)",
      lgKeys([
        [key(GRADE_A, "42"), "good"],
        [key(GRADE_B, "67"), "moderate"],
        [key(STATUS_CRITICAL, "120"), "unhealthy"],
      ]),
      street ? "US EPA AQI; the number in the disc is the reading" : "US EPA AQI"
    );
  },
  citibike(tier) {
    if (tier === "city") {
      return lgRow(
        "Citi Bike",
        `<span class="lg-key"><span class="lg-scale">few</span>${lgRamp(BIKE_HEX_RANGE)}<span class="lg-scale">many bikes</span></span>`,
        "hexagon = bikes available in the area"
      );
    }
    const glyph = tier === "street" && currentZoom >= STREET_FULL_MARKER_ZOOM.citibike ? "citibike" : null;
    return lgRow(
      "Citi Bike",
      `<span class="lg-key"><span class="lg-scale">empty</span>${lgRamp([BIKE_EMPTY, BIKE_FULL])}<span class="lg-scale">full</span></span>${
        glyph ? lgKeys([[lgDot(BIKE_FULL, glyph), ""]]) : ""
      }`,
      "brighter = more bikes"
    );
  },
  nyc_311(tier) {
    if (tier === "city") {
      const info = window.nyc311GridInfo;
      const note =
        info && info.source === "grid"
          ? "number = requests in the area, full feed"
          : "number = requests in the area";
      return lgRow("311", lgKeys([[lgCluster(STATUS_CRITICAL, false), "requests"]]), note);
    }
    const glyph = tier === "street" ? "nyc_311" : null;
    return lgRow("311", lgKeys([[lgDot(STATUS_CRITICAL, glyph), "request"]]));
  },
  density() {
    return lgRow(
      "Crowds",
      `<span class="lg-key"><span class="lg-scale">low</span>${lgRamp(LEGEND_HEAT_RAMP)}<span class="lg-scale">high</span></span>`,
      "people + vehicles seen by cameras"
    );
  },
  dot_cameras(tier) {
    if (tier === "city") return "";
    const glyph = tier === "street" && currentZoom >= STREET_FULL_MARKER_ZOOM.cameras ? "dot_cameras" : null;
    return lgRow(
      "Cameras",
      lgKeys([
        [lgDot(CAMERA_COLOR, glyph), "online"],
        [lgRing(CAMERA_COLOR, glyph), "offline"],
      ]),
      "hollow = offline"
    );
  },
  mta_elevator_outages(tier) {
    if (tier === "city") {
      return lgRow("Elevators", lgKeys([[lgCluster(STATUS_CRITICAL, true), "outages"]]), "ringed number = elevator / escalator outages at stations in the area");
    }
    const glyph = tier === "street" ? "elevator" : null;
    return lgRow(
      "Elevators",
      lgKeys([
        [lgDot(STATUS_CRITICAL, glyph), "out now"],
        [lgRing(GRADE_B, glyph), "scheduled"],
      ]),
      "filled = out of service now, hollow = scheduled"
    );
  },
  mta_bus(tier) {
    const glyph = tier === "street" ? "bus" : null;
    return lgRow("Buses", lgKeys([[lgDot(BUS_COLOR, glyph), "live position"]]), "one colour for every route; search a route to highlight it");
  },
  ny511_events(tier) {
    if (tier === "city") {
      return lgRow("Traffic", lgKeys([[lgCluster(GRADE_B, false), "incidents"]]), "number = traffic incidents in the area");
    }
    const glyph = tier === "street" ? "incident" : null;
    return lgRow(
      "Traffic",
      lgKeys([
        [lgDot(STATUS_CRITICAL, glyph), "major"],
        [lgDot(GRADE_B, glyph), "minor"],
        [lgRing(MUTED_INK, glyph), "unranked"],
      ]),
      "hollow = the publisher did not rank it"
    );
  },
  dohmh_inspections(tier) {
    if (tier === "city") return "";
    const letters = tier === "street" && currentZoom >= STREET_FULL_MARKER_ZOOM.dohmh;
    const key = (rgb, letter) => (letters ? lgText(rgb, letter) : lgDot(rgb, null));
    return lgRow(
      "Restaurants",
      lgKeys([
        [key(GRADE_A, "A"), "A"],
        [key(GRADE_B, "B"), "B"],
        [key(GRADE_C, "C"), "C"],
        [key(MUTED_INK, "-"), "none"],
      ]),
      letters ? "the grade letter is in the disc" : "zoom in further to read the letter"
    );
  },
};

/** Feeds that are switched on and have data to draw (an errored feed is hidden on the
 * map, so it is not in the legend either; its row in the sidebar says why). */
function legendFeeds() {
  return FEEDS.filter((feed) => {
    const entry = state.get(feed.key);
    return entry && entry.visible && entry.envelope && entry.envelope.status !== "error";
  });
}

function legendBody(tier, feeds) {
  const rows = [];
  const heldBack = [];
  for (const feed of feeds) {
    const build = LEGEND_ENTRIES[feed.key];
    if (!build) continue;
    const html = build(tier);
    if (html) rows.push(html);
    else heldBack.push(feed.label.toLowerCase());
  }
  const foot = [];
  if (heldBack.length) foot.push(`Zoom in to see ${heldBack.join(" and ")}.`);
  if (tier === "city" && rows.length) foot.push("Click a cluster to zoom in.");
  if (tier === "street") foot.push("Small dots are overlapping markers; zoom in to expand.");
  const footHtml = foot.length ? `<p class="lg-foot">${escapeHtml(foot.join(" "))}</p>` : "";
  return `<ul class="lg-list">${rows.join("")}</ul>${footHtml}`;
}

function setLegendCollapsed(collapsed) {
  legendCollapsed = collapsed;
  try {
    localStorage.setItem(LEGEND_STORAGE_KEY, collapsed ? "1" : "0");
  } catch (err) {
    // storage blocked: the choice lasts for this page only
  }
  legendSignature = "";
  refreshLegend();
  const node = document.getElementById("map-legend");
  const toggle = node && node.querySelector(".lg-toggle");
  if (toggle) toggle.focus({ preventScroll: true });
}

function refreshLegend() {
  const node = document.getElementById("map-legend");
  if (!node || typeof FEEDS === "undefined") return;
  const tier = zoomTier(currentZoom);
  const feeds = legendFeeds();
  const info = window.nyc311GridInfo;
  // The few zoom thresholds inside the street tier where a background layer grows from
  // a dot into a full marker also change its swatch.
  const streetStep =
    tier === "street"
      ? Object.values(STREET_FULL_MARKER_ZOOM).filter((z) => currentZoom >= z).length
      : 0;
  const signature = [
    tier,
    streetStep,
    legendCollapsed ? 1 : 0,
    feeds.map((f) => f.key).join(","),
    info ? info.source : "",
    subwayShapesEnvelope && subwayShapesEnvelope.status !== "error" ? 1 : 0,
  ].join("|");
  if (signature === legendSignature) return;
  legendSignature = signature;
  if (!feeds.length) {
    node.hidden = true;
    node.innerHTML = "";
    return;
  }
  node.hidden = false;
  node.classList.toggle("is-collapsed", legendCollapsed);
  if (legendCollapsed) {
    node.innerHTML = `<button type="button" class="lg-toggle lg-open" aria-expanded="false" aria-controls="map-legend" title="Show the map legend">Legend</button>`;
    return;
  }
  node.innerHTML = `
    <div class="lg-head">
      <span class="lg-title">Legend</span>
      <span class="lg-tier">${escapeHtml(LEGEND_TIER_LABEL[tier])}</span>
      <button type="button" class="lg-toggle lg-close" aria-expanded="true" aria-controls="map-legend"
        title="Collapse the legend" aria-label="Collapse the legend"><svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
    </div>
    ${legendBody(tier, feeds)}`;
}

function initLegend() {
  const node = document.getElementById("map-legend");
  if (!node) return;
  node.setAttribute("role", "region");
  node.setAttribute("aria-label", "Map legend");
  node.addEventListener("click", (ev) => {
    if (ev.target.closest(".lg-open")) setLegendCollapsed(false);
    else if (ev.target.closest(".lg-close")) setLegendCollapsed(true);
  });
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initLegend);
} else {
  initLegend();
}
