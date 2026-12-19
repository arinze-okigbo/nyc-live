/*
 * Boot: map init and page wiring. This is the last script loaded -- every function it
 * calls (buildPanel, refreshAll, connectStream, closeDetailPanel, handleMapClick,
 * tooltip) is defined in an earlier-loaded file.
 *
 * MapLibre GL and deck.gl come from pinned CDN URLs (see index.html). If they fail
 * to load, the banner says so and the feed pills keep working without a map.
 */

// Deep-linkable map view: URL hash format `#zoom/lat/lon` (2-decimal zoom, 5-decimal
// lat/lon), e.g. "#12.40/40.73570/-73.99110" -- the same convention Leaflet's `hash`
// plugin and openstreetmap.org's own permalinks use, so a copied URL is compact and
// human-readable, not a base64 blob. Written with `history.replaceState`, never
// `pushState`, so panning/zooming doesn't spam the browser's back-button history.
const HASH_UPDATE_DEBOUNCE_MS = 200;
let hashUpdateTimer = null;

// Parses `location.hash` into a validated { zoom, lat, lon }, or null if it's absent
// or malformed -- callers fall back to the default NYC view rather than crash on a
// hand-edited or corrupted URL.
function parseHashView() {
  const match = /^#(-?\d+(?:\.\d+)?)\/(-?\d+(?:\.\d+)?)\/(-?\d+(?:\.\d+)?)$/.exec(location.hash);
  if (!match) return null;
  const zoom = Number(match[1]);
  const lat = Number(match[2]);
  const lon = Number(match[3]);
  if (!Number.isFinite(zoom) || !(zoom >= 0 && zoom <= 22)) return null;
  if (!Number.isFinite(lat) || !(lat >= -90 && lat <= 90)) return null;
  if (!Number.isFinite(lon) || !(lon >= -180 && lon <= 180)) return null;
  return { zoom, lat, lon };
}

// Writes the map's current center/zoom into the URL hash. Called only from
// scheduleHashUpdate's debounce (or copyShareLink flushing a pending one), never
// directly off a raw "move" event.
function writeHashView() {
  hashUpdateTimer = null;
  if (!map) return;
  const center = map.getCenter();
  const zoom = map.getZoom();
  const hash = `#${zoom.toFixed(2)}/${center.lat.toFixed(5)}/${center.lng.toFixed(5)}`;
  history.replaceState(null, "", hash);
}

// MapLibre's "moveend" already fires once per gesture (drag release, scroll-zoom
// settle, or a flyTo animation's end) rather than once per animation frame like
// "move" does, but a short debounce is still added as a safety net against bursts of
// closely-spaced moveend events (e.g. momentum scrolling settling in steps).
// True while MapLibre is handling a container resize: map.resize() fires its own
// movestart/move/resize/moveend, which is not a view anyone chose either.
let mapResizing = false;

function isDefaultMove(ev) {
  return Boolean((ev && ev.nycDefaultFrame) || mapResizing);
}

function scheduleHashUpdate(ev) {
  // A default re-fit (frameNyc on resize) is not a view anyone chose; leave the URL bare.
  if (isDefaultMove(ev)) return;
  clearTimeout(hashUpdateTimer);
  hashUpdateTimer = setTimeout(writeHashView, HASH_UPDATE_DEBOUNCE_MS);
}

// ---------------------------------------------------------------------------
// Framing: the five boroughs, not New Jersey.
// ---------------------------------------------------------------------------
//
// The old default (a centre point and a zoom) put half the viewport over New Jersey on a
// wide screen and cut off Queens and Staten Island on a phone. The page now opens on the
// city's land extent, Tottenville to Riverdale and Rossville to Glen Oaks, fitted to
// whatever part of the map the person can actually see: the left padding clears the map
// controls, and wherever the sidebar or the phone's bottom sheet overlaps the map it is
// measured at runtime and padded out. The `#zoom/lat/lon` hash still wins when present.
const NYC_BOUNDS = [
  [-74.26, 40.49],
  [-73.7, 40.92],
];
const FRAME_EDGE_PX = 20;
// Smallest visible box worth fitting into. If the sheet or sidebar leave less than this
// (a short landscape phone), the padding is scaled back rather than producing a zoom-0
// world view.
const FRAME_MIN_VISIBLE_PX = 120;
// Set once the person moves the map themselves; until then a resize (or the sheet
// settling at its measured height) re-frames, so the default view always fits.
let mapMovedByUser = false;
let mapFramedByDefault = false;

function rectsOverlap(a, b) {
  return a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
}

/** fitBounds padding: what of the map is covered by the controls, the sidebar or the
 * bottom sheet, measured now. */
function nycFramePadding() {
  const mapNode = el("map");
  const pad = { top: FRAME_EDGE_PX, right: FRAME_EDGE_PX, bottom: FRAME_EDGE_PX, left: FRAME_EDGE_PX };
  if (!mapNode) return pad;
  const mapRect = mapNode.getBoundingClientRect();
  // The control column (zoom, home, link) is not padded for: it sits in the top-left
  // corner of the frame, which is New Jersey (Fort Lee, Edgewater), not city land. On a
  // phone, padding for its 44 px targets cost a fifth of the width.
  const panel = el("panel");
  if (panel && panel.getClientRects().length) {
    const r = panel.getBoundingClientRect();
    if (rectsOverlap(r, mapRect)) {
      // A sheet comes up from the bottom; a sidebar covers one side.
      if (r.top > mapRect.top + 8 && r.width >= mapRect.width * 0.9) {
        pad.bottom = Math.max(pad.bottom, Math.round(mapRect.bottom - r.top) + 8);
      } else if (r.left > mapRect.left) {
        pad.right = Math.max(pad.right, Math.round(mapRect.right - r.left) + 8);
      }
    }
  }
  clearLegend(pad, mapRect);
  const spareX = mapRect.width - pad.left - pad.right;
  const spareY = mapRect.height - pad.top - pad.bottom;
  if (spareX < FRAME_MIN_VISIBLE_PX) {
    const k = Math.max(0, mapRect.width - FRAME_MIN_VISIBLE_PX) / (pad.left + pad.right);
    pad.left = Math.floor(pad.left * k);
    pad.right = Math.floor(pad.right * k);
  }
  if (spareY < FRAME_MIN_VISIBLE_PX) {
    const k = Math.max(0, mapRect.height - FRAME_MIN_VISIBLE_PX) / (pad.top + pad.bottom);
    pad.top = Math.floor(pad.top * k);
    pad.bottom = Math.floor(pad.bottom * k);
  }
  return pad;
}

// The legend card sits in the map's bottom-left corner, which is exactly where Staten
// Island's south shore lands. Clear it by padding either the left or the bottom edge,
// whichever leaves the city larger (cameraForBounds tells us the resulting zoom).
function clearLegend(pad, mapRect) {
  const legend = el("map-legend");
  if (!legend || legend.hidden || !map || typeof map.cameraForBounds !== "function") return;
  const r = legend.getBoundingClientRect();
  if (!r.width || !rectsOverlap(r, mapRect)) return;
  const byLeft = { ...pad, left: Math.max(pad.left, Math.round(r.right - mapRect.left) + 8) };
  const byBottom = { ...pad, bottom: Math.max(pad.bottom, Math.round(mapRect.bottom - r.top) + 8) };
  const zoomFor = (padding) => {
    try {
      const camera = map.cameraForBounds(NYC_BOUNDS, { padding });
      return camera && Number.isFinite(camera.zoom) ? camera.zoom : -Infinity;
    } catch (err) {
      return -Infinity;
    }
  };
  Object.assign(pad, zoomFor(byLeft) >= zoomFor(byBottom) ? byLeft : byBottom);
}

function prefersReducedMotionNow() {
  return typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/** Fit the five boroughs into the visible part of the map. `animate` is ignored under
 * prefers-reduced-motion. Used by the initial view, the home button and `H`. */
function frameNyc({ animate = false, isDefault = false } = {}) {
  if (!map) return false;
  const duration = animate && !prefersReducedMotionNow() ? 700 : 0;
  map.fitBounds(
    NYC_BOUNDS,
    { padding: nycFramePadding(), duration, maxZoom: 13 },
    isDefault ? { nycDefaultFrame: true } : undefined
  );
  return true;
}

// Re-fit the default view while the person has not moved the map: the window was resized
// or the phone sheet settled at its measured peek height. A deep-linked or hand-moved
// view is never touched.
function reframeIfDefault() {
  if (!map || mapMovedByUser || !mapFramedByDefault) return;
  frameNyc({ isDefault: true });
}

// The default view is re-fitted while the page settles: on window resize, and while the
// sidebar / sheet changes size during the first seconds (the phone sheet starts at a
// fallback height and grows to its measured peek once the "Right now" row has data).
const REFRAME_SETTLE_MS = 10000;
const REFRAME_DEBOUNCE_MS = 150;
let reframeTimer = null;

function scheduleReframe() {
  clearTimeout(reframeTimer);
  reframeTimer = setTimeout(reframeIfDefault, REFRAME_DEBOUNCE_MS);
}

function watchFrameInputs() {
  window.addEventListener("resize", scheduleReframe);
  const panel = el("panel");
  if (!panel || typeof ResizeObserver !== "function") return;
  const observer = new ResizeObserver(scheduleReframe);
  observer.observe(panel);
  setTimeout(() => observer.disconnect(), REFRAME_SETTLE_MS);
}

// ---------------------------------------------------------------------------
// Keep the selection visible beside the drawer.
// ---------------------------------------------------------------------------
//
// The detail drawer floats over the map (bottom-right on desktop, docked above the sheet
// on a phone). While it is open, the map's camera padding covers the drawer, so "centre
// on this record" means the visible part of the map, and the selected marker is never
// hidden underneath the drawer describing it. Cleared (eased back) when the drawer closes.
const DRAWER_PAD_EASE_MS = 300;

function padMapForDrawer(open, record) {
  if (!map || typeof map.easeTo !== "function") return;
  const zero = { top: 0, right: 0, bottom: 0, left: 0 };
  const duration = prefersReducedMotionNow() ? 0 : DRAWER_PAD_EASE_MS;
  if (!open) {
    map.easeTo({ padding: zero, duration });
    return;
  }
  const drawer = el("detail-panel");
  const mapNode = el("map");
  if (!drawer || !mapNode) return;
  const d = drawer.getBoundingClientRect();
  const m = mapNode.getBoundingClientRect();
  const padding = { ...zero };
  if (d.width >= m.width * 0.8) padding.bottom = Math.max(0, Math.round(m.bottom - d.top));
  else padding.right = Math.max(0, Math.round(m.right - d.left));
  const options = { padding, duration };
  if (record && record.lat != null && record.lon != null) {
    // Only move the map if the marker is actually covered (or off screen).
    const p = map.project([record.lon, record.lat]);
    const x = m.left + p.x;
    const y = m.top + p.y;
    const covered = x >= d.left && x <= d.right && y >= d.top && y <= d.bottom;
    const offscreen = p.x < 0 || p.y < 0 || p.x > m.width || p.y > m.height;
    if (covered || offscreen) options.center = [record.lon, record.lat];
  }
  map.easeTo(options);
}

// ---------------------------------------------------------------------------
// Shareable URL state.
// ---------------------------------------------------------------------------
//
//   ?tab=alerts            layout.js (left alone here)
//   &layers=subway,bus     the layers that are on, when they differ from the defaults
//                          ("none" when every layer is off)
//   &sel=citibike:72       the entity whose detail panel is open, as <layer>:<id>
//   #12.40/40.73570/-73.99110   the map view (writeHashView above)
//
// Always history.replaceState, never pushState: toggling a layer is not a navigation.
// Short layer names keep a shared link readable; full feed keys are accepted on read too.
const LAYER_URL_NAMES = {
  subway_arrivals: "subway",
  air_quality: "air",
  citibike: "citibike",
  nyc_311: "311",
  density: "density",
  dot_cameras: "cameras",
  mta_elevator_outages: "elevators",
  mta_bus: "bus",
  ny511_events: "incidents",
  dohmh_inspections: "restaurants",
};
const LAYERS_PARAM = "layers";
const SELECTION_PARAM = "sel";
const LAYERS_NONE = "none";

function feedKeyFromUrlName(name) {
  const wanted = String(name || "").trim().toLowerCase();
  if (!wanted) return null;
  for (const [key, short] of Object.entries(LAYER_URL_NAMES)) {
    if (short === wanted || key === wanted) return key;
  }
  return null;
}

function urlNameForFeed(key) {
  return LAYER_URL_NAMES[key] || key;
}

/** The set of feed keys the URL asks to show, or null when it does not say. */
function layersFromUrl() {
  const raw = new URLSearchParams(location.search).get(LAYERS_PARAM);
  if (raw === null) return null;
  if (raw.trim().toLowerCase() === LAYERS_NONE) return new Set();
  const keys = new Set();
  for (const part of raw.split(",")) {
    const key = feedKeyFromUrlName(part);
    if (key) keys.add(key);
  }
  return keys;
}

/** `{ feedKey, id }` from `?sel=`, `{ invalid: raw }` for one we cannot read, or null. */
function selectionFromUrl() {
  const raw = new URLSearchParams(location.search).get(SELECTION_PARAM);
  if (!raw) return null;
  const cut = raw.indexOf(":");
  const feedKey = cut > 0 ? feedKeyFromUrlName(raw.slice(0, cut)) : null;
  const id = cut > 0 ? raw.slice(cut + 1) : "";
  if (!feedKey || !id || typeof DETAIL_IDENTITY === "undefined" || !DETAIL_IDENTITY[feedKey]) {
    return { invalid: raw };
  }
  return { feedKey, id };
}

/** Switch layers to what the URL asks for, through the real checkboxes (buildPanel's
 * change listener stays the single write site for `visible`). */
function applyLayersFromUrl() {
  const wanted = layersFromUrl();
  if (!wanted || typeof FEEDS === "undefined") return;
  for (const feed of FEEDS) {
    const checkbox = el(`toggle-${feed.key}`);
    if (checkbox && checkbox.checked !== wanted.has(feed.key)) checkbox.click();
  }
}

function currentLayersParam() {
  if (typeof FEEDS === "undefined") return null;
  const on = FEEDS.filter((feed) => {
    const entry = state.get(feed.key);
    return entry && entry.visible;
  });
  const isDefault = FEEDS.every((feed) => {
    const entry = state.get(feed.key);
    return Boolean(entry && entry.visible) === Boolean(feed.defaultVisible);
  });
  if (isDefault) return null;
  return on.length ? on.map((feed) => urlNameForFeed(feed.key)).join(",") : LAYERS_NONE;
}

/** Rewrites `layers` and `sel` from the page's current state, keeping every other
 * query parameter (layout.js's `tab`) and the hash exactly as they are. */
function writeUrlState() {
  const url = new URL(location.href);
  const layers = currentLayersParam();
  if (layers === null) url.searchParams.delete(LAYERS_PARAM);
  else url.searchParams.set(LAYERS_PARAM, layers);
  // An open panel, or a linked one still waiting for its feed (kept so the URL does not
  // lose it during the first second of the page).
  const selection =
    (typeof currentDetailSelection === "function" ? currentDetailSelection() : null) ||
    (typeof pendingSelection !== "undefined" && pendingSelection ? pendingSelection : null);
  if (selection) {
    url.searchParams.set(SELECTION_PARAM, `${urlNameForFeed(selection.feedKey)}:${selection.id}`);
  } else {
    url.searchParams.delete(SELECTION_PARAM);
  }
  // URLSearchParams percent-encodes "," and ":", which are legal in a query and make a
  // shared link readable ("layers=subway,bus&sel=citibike:72"), so they are put back.
  const search = url.search.replace(/%2C/gi, ",").replace(/%3A/gi, ":");
  const next = `${url.pathname}${search}${url.hash}`;
  const current = `${location.pathname}${location.search}${location.hash}`;
  if (next !== current) history.replaceState(history.state, "", next);
}

function initUrlState() {
  applyLayersFromUrl();
  const selection = selectionFromUrl();
  if (selection && selection.invalid) {
    showMapNote(`This link names an item this page cannot read ("${selection.invalid}"), so nothing was opened.`);
  } else if (selection && typeof setPendingSelection === "function") {
    // detail-panel.js opens it when that feed's first envelope arrives (or says why not).
    setPendingSelection(selection.feedKey, selection.id, { keepView: parseHashView() !== null });
  }
  const layers = el("layers");
  if (layers) layers.addEventListener("change", writeUrlState);
  writeUrlState();
}

// ---------------------------------------------------------------------------
// Copy link
// ---------------------------------------------------------------------------

// Clipboard API needs a secure context and permission; the hidden-textarea copy is the
// fallback older browsers and http:// pages still allow on a user gesture.
function legacyCopyText(text) {
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch (err) {
    ok = false;
  }
  area.remove();
  return ok;
}

/** Copies the full current URL (view, tab, layers, selection) and confirms in the
 * polite status region and on the copy-link control. Resolves to true on success. */
function copyShareLink() {
  if (hashUpdateTimer) {
    clearTimeout(hashUpdateTimer);
    writeHashView();
  }
  writeUrlState();
  const href = location.href;
  const finish = (ok) => {
    announceShortcut(ok ? "Link to this view copied" : "Could not copy the link; copy it from the address bar");
    if (typeof copyLinkFeedback === "function") copyLinkFeedback(ok);
    return ok;
  };
  if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
    return Promise.resolve(finish(legacyCopyText(href)));
  }
  return navigator.clipboard.writeText(location.href).then(
    () => finish(true),
    () => finish(legacyCopyText(href))
  );
}

function copyLinkShortcut() {
  copyShareLink();
  return true;
}

function initMap() {
  if (typeof maplibregl === "undefined" || typeof deck === "undefined") {
    banner(
      "Map libraries (maplibre-gl, deck.gl) could not be loaded from unpkg.com, so the map " +
        "is not shown. Feed status and errors below are live."
    );
    return false;
  }
  const initialView = parseHashView();
  map = new maplibregl.Map({
    container: "map",
    style: BASEMAP_STYLE,
    center: initialView ? [initialView.lon, initialView.lat] : [NYC.longitude, NYC.latitude],
    zoom: initialView ? initialView.zoom : NYC.zoom,
    attributionControl: { compact: true },
  });
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-left");
  map.addControl(createRecenterControl(), "top-left");
  map.addControl(createCopyLinkControl(), "top-left");
  labelZoomButtons();
  // Default view: the five boroughs, fitted once the controls exist to be measured.
  // Done before the moveend listener below, so the default framing never writes a hash
  // (a hash would pin this screen's framing onto whoever opens a copied link).
  if (!initialView) {
    frameNyc();
    mapFramedByDefault = true;
  }
  // A missing sprite image in the basemap style ("wood-pattern" in OpenFreeMap dark):
  // supply a 1x1 transparent image so MapLibre stops warning. Purely cosmetic; the
  // pattern is a land-use texture the quiet basemap does not want anyway.
  map.on("styleimagemissing", (ev) => {
    if (!ev || !ev.id || map.hasImage(ev.id)) return;
    map.addImage(ev.id, { width: 1, height: 1, data: new Uint8Array(4) });
  });
  // Any movement that is not a default re-fit (the person, search, a restored
  // selection, the home button) is a deliberate view: stop re-fitting on resize.
  map.on("resize", () => {
    mapResizing = true;
    scheduleReframe();
  });
  // On movestart, not moveend: a re-fit must never interrupt a flyTo already under way
  // (a search result, a restored selection).
  map.on("movestart", (ev) => {
    if (!isDefaultMove(ev)) mapMovedByUser = true;
  });
  map.on("moveend", scheduleHashUpdate);
  // Registered last of the moveend handlers: the resize's own moveend has been seen by
  // every handler above by now.
  map.on("moveend", () => {
    mapResizing = false;
  });
  // Street-tier marker placement is screen-space: freeze it during a gesture, redo it
  // once the map settles (see placeMarkers in map-layers.js).
  map.on("movestart", () => {
    mapGestureActive = true;
  });
  map.on("moveend", () => {
    mapGestureActive = false;
    renderLayers();
  });
  map.on("style.load", () => quietBasemap(map));
  map.on("error", (ev) => {
    if (ev && ev.error && /style|tile/i.test(String(ev.error.message || ""))) {
      banner(`Basemap tiles unavailable (${BASEMAP_STYLE}); data layers still update.`);
    }
  });
  overlay = new deck.MapboxOverlay({
    interleaved: false,
    layers: [],
    getTooltip: tooltip,
    onClick: handleMapClick,
  });
  map.addControl(overlay);
  // deck.gl 9 creates its canvas asynchronously: try now, and again once the map is idle.
  removeDeckTabStop();
  map.once("idle", removeDeckTabStop);

  // Reveal the map once its first full set of tiles has actually painted, instead of
  // showing a blank/half-loaded frame while a city-wide vector basemap streams in. The
  // timeout is a safety net only, in case 'idle' never fires cleanly (e.g. one stuck tile).
  const reveal = () => el("map").classList.add("ready");
  map.once("idle", reveal);
  setTimeout(reveal, 4000);
  return true;
}

// deck.gl wraps its canvas in a div with tabindex="0" and no name: a silent keyboard stop
// (WCAG 2.4.3, 4.1.2) that does nothing, since pointer events pass through it to the
// map. MapLibre's own canvas is the named, keyboard-operable map; take deck's out of the
// tab order and the accessibility tree. Its canvas draws the same data the panels list.
function removeDeckTabStop() {
  const canvas = document.querySelector('#map canvas[id^="deckgl"]');
  const wrapper = canvas && canvas.parentElement;
  if (!wrapper || wrapper.id === "map") return;
  wrapper.setAttribute("tabindex", "-1");
  wrapper.setAttribute("aria-hidden", "true");
}

// MapLibre's own zoom buttons already carry title/aria-label "Zoom in"/"Zoom out"; this
// adds the same short visible label the recenter and copy-link controls show on hover
// and keyboard focus (styled in legend.css), so the whole control stack reads alike.
function labelZoomButtons() {
  const tips = [
    [".maplibregl-ctrl-zoom-in", "Zoom in · +"],
    [".maplibregl-ctrl-zoom-out", "Zoom out · −"],
  ];
  for (const [selector, tip] of tips) {
    const button = document.querySelector(`#map ${selector}`);
    if (button) button.dataset.tip = tip;
  }
}

// Re-tints OpenFreeMap "dark" toward the chrome: land a shade lighter than the stock
// near-black with the chrome's blue cast, water darker than land so the shoreline reads,
// road casings as faint hairlines. Cosmetic only; a layer id missing from a future style
// revision is skipped, never fatal.
const BASEMAP_PAINT = [
  ["background", "background-color", "#141920"],
  ["water", "fill-color", "#0a0d12"],
  ["landuse_residential", "fill-opacity", 0],
  ["landuse_park", "fill-color", "#161d1b"],
  ["building", "fill-color", "#1a2029"],
  ["building", "fill-outline-color", "#1f2630"],
  ["highway_minor", "line-color", "#1b2129"],
  ["highway_major_casing", "line-color", "rgba(255,255,255,0.07)"],
  ["highway_major_inner", "line-color", "#1b2129"],
  ["highway_motorway_casing", "line-color", "rgba(255,255,255,0.09)"],
  ["highway_motorway_inner", "line-color", "#1e252e"],
  ["aeroway-runway", "line-color", "#1e252e"],
  ["aeroway-runway-casing", "line-color", "#1e252e"],
  ["aeroway-taxiway", "line-color", "#1b2129"],
  ["aeroway-area", "fill-color", "#181e26"],
  // Labels. The stock style draws place names at rgb(101,101,101) and water names in
  // near-black on grey, which is unreadable on the re-tinted land. Raised to the chrome's
  // muted ink with a dark halo: readable, still quieter than any data layer. Hierarchy
  // by lightness: cities/boroughs brightest, neighbourhoods next, streets dimmest;
  // water names in a cool blue-grey so they read as water, not as places.
  ["place_city_large", "text-color", "#a3acba"],
  ["place_city", "text-color", "#a3acba"],
  ["place_town", "text-color", "#8f98a7"],
  ["place_village", "text-color", "#838c9b"],
  ["place_suburb", "text-color", "#7f8898"],
  ["place_other", "text-color", "#7d8696"],
  ["place_state", "text-color", "#8a93a3"],
  ["highway_name_other", "text-color", "#77808f"],
  ["highway_name_motorway", "text-color", "#828b9a"],
  ["water_name", "text-color", "#5f7a99"],
  ...[
    "place_city_large",
    "place_city",
    "place_town",
    "place_village",
    "place_suburb",
    "place_other",
    "place_state",
    "highway_name_other",
    "highway_name_motorway",
    "water_name",
  ].flatMap((layer) => [
    [layer, "text-halo-color", "rgba(11,14,19,0.9)"],
    [layer, "text-halo-width", 1.4],
    [layer, "text-halo-blur", 0.4],
  ]),
];

function quietBasemap(target) {
  for (const [layer, prop, value] of BASEMAP_PAINT) {
    if (!target.getLayer(layer)) continue;
    try {
      target.setPaintProperty(layer, prop, value);
    } catch (err) {
      // An incompatible property on a revised style: leave that layer as shipped.
    }
  }
}

// ---------------------------------------------------------------------------
// Global keyboard layer
// ---------------------------------------------------------------------------
//
// Everything a mouse can do to the *page chrome* (focus search, toggle a layer, recenter,
// filter by borough) now has a key, plus a `?` overlay that documents both the new keys
// and the ones that already existed but were invisible (Escape closes the detail panel,
// Arrow/Enter drive the search results, Tab is trapped inside the open panel).
//
// Three rules this layer is built around, because they are the three ways a keyboard
// layer usually goes wrong:
//
// 1. It never fires while the user is typing. `isTypingContext` short-circuits every
//    single-character shortcut whenever focus is in an <input>/<textarea>/<select> or
//    anything contenteditable -- typing "brooklyn 1 av" into #search-input must not
//    toggle layers, cycle boroughs or recenter the map. Escape is the one deliberate
//    exception (it is not a character key, and "Escape means dismiss" is expected
//    everywhere, including inside a text field).
// 2. It never takes a key the browser or the OS owns: any Ctrl/Cmd/Alt combination is
//    handed straight back. Shift is *not* in that list -- `?` is Shift+/ on most
//    layouts, so bailing on Shift would make the help overlay unreachable.
// 3. It composes with the handlers that were already here rather than racing them.
//    This listener sits on `document` and runs after search.js's own input-level
//    keydown (which handles Arrow/Enter/Escape for the results list) has bubbled, and
//    it returns immediately on an already-`defaultPrevented` event, so the two never
//    double-fire on the same keystroke.
const SHORTCUT_LAYER_DIGIT_MIN = 1;
const SHORTCUT_LAYER_DIGIT_MAX = 9;

// The cycle order for `b`: the "All" pseudo-borough first, then state.js's canonical
// BOROUGHS in sidebar-chip order, so the key walks the same chips left to right.
const BOROUGH_CYCLE = ["all", ...BOROUGHS];

function isTypingTarget(node) {
  if (!node || node.nodeType !== 1) return false;
  if (node.isContentEditable) return true;
  const tag = node.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
}

// Both `ev.target` and `document.activeElement` are checked: the first is what actually
// received the keystroke, the second catches the (rare, but real) case of a synthetic or
// retargeted event dispatched at the document while a field genuinely holds focus.
function isTypingContext(ev) {
  return isTypingTarget(ev.target) || isTypingTarget(document.activeElement);
}

function hasCommandModifier(ev) {
  return ev.ctrlKey || ev.metaKey || ev.altKey;
}

// A polite, one-line announcement for actions whose only other feedback is a visual
// change somewhere the user may not be looking (a sidebar checkbox, the map's center).
function announceShortcut(message) {
  const node = el("shortcut-status");
  if (node) node.textContent = message;
}

function focusSearchInput() {
  const input = el("search-input");
  if (!input) return false;
  input.focus({ preventScroll: true });
  // Select rather than append: `/` on an already-filled box should start a new query.
  if (typeof input.select === "function") input.select();
  return true;
}

// Drives the sidebar checkbox rather than writing `state.get(key).visible` directly, so
// buildPanel()'s existing change listener (status-panel.js) stays the single write site
// for layer visibility and the checkbox, the map and the shortcut can never disagree.
function toggleLayerByIndex(index) {
  if (typeof FEEDS === "undefined" || !FEEDS[index]) return false;
  const feed = FEEDS[index];
  const checkbox = el(`toggle-${feed.key}`);
  if (!checkbox) return false;
  checkbox.click();
  announceShortcut(`${feed.label} layer ${checkbox.checked ? "shown" : "hidden"}`);
  return true;
}

// Same framing as the page's initial view and the map's home button (map-layers.js's
// createRecenterControl calls frameNyc too), so the three can never disagree.
function recenterMap() {
  if (!frameNyc({ animate: true })) return false;
  announceShortcut("Map shows all five boroughs");
  return true;
}

function cycleBoroughFilter() {
  if (typeof setSelectedBorough !== "function") return false;
  const current = BOROUGH_CYCLE.indexOf(selectedBorough);
  const next = BOROUGH_CYCLE[(current + 1) % BOROUGH_CYCLE.length];
  setSelectedBorough(next);
  announceShortcut(next === "all" ? "Borough filter cleared" : `Borough filter: ${next}`);
  return true;
}

// The non-layer half of the help overlay's table. The last four rows document behavior
// that already shipped in other files (detail-panel.js's Escape/Tab trap, search.js's
// Arrow/Enter handling) and was previously undiscoverable -- listing it here is the
// whole point of the overlay, so those rows must stay in sync with those files.
const SHORTCUT_ROWS = [
  { keys: ["/"], description: "Jump to the search box (and select what is already in it)" },
  { keys: ["?"], description: "Open or close this shortcut list" },
  { keys: ["H", "R"], description: "Home: fit all five boroughs on the map" },
  { keys: ["L"], description: "Copy a link to this view (map, tab, layers and the open item)" },
  { keys: ["B"], description: "Cycle the borough filter: All, then each borough in turn" },
  { keys: ["Esc"], description: "Close this overlay, close an open detail panel, or clear the search box" },
  { keys: ["↑", "↓"], description: "Move through search results while the search box is focused" },
  { keys: ["Enter"], description: "Open the highlighted search result" },
  { keys: ["Tab"], description: "Move between controls; cycles within this overlay while it is open" },
];

function shortcutRowHtml(keys, description) {
  const keysHtml = keys
    .map((key) => `<kbd>${escapeHtml(key)}</kbd>`)
    .join('<span class="shortcut-key-sep">/</span>');
  return `<li><span class="shortcut-keys">${keysHtml}</span><span class="shortcut-desc">${escapeHtml(
    description
  )}</span></li>`;
}

// Built at open time, not baked into index.html, so the layer rows name the layers that
// actually exist (FEEDS, map-layers.js) in the order the sidebar lists them. If FEEDS
// ever grows past nine entries the extra layers simply get no digit rather than a
// fabricated one.
function renderShortcutsBody() {
  const body = el("shortcuts-body");
  if (!body) return;
  const layerRows =
    typeof FEEDS === "undefined"
      ? []
      : FEEDS.slice(0, SHORTCUT_LAYER_DIGIT_MAX).map((feed, index) =>
          shortcutRowHtml([String(index + SHORTCUT_LAYER_DIGIT_MIN)], `Show or hide ${feed.label}`)
        );
  const layersSection = layerRows.length
    ? `<h3 class="shortcuts-section-title">Layers</h3>
       <ul class="shortcuts-list">${layerRows.join("")}</ul>`
    : "";
  body.innerHTML = `
    <h3 class="shortcuts-section-title">Navigation</h3>
    <ul class="shortcuts-list">${SHORTCUT_ROWS.map((row) =>
      shortcutRowHtml(row.keys, row.description)
    ).join("")}</ul>
    ${layersSection}`;
}

// Whatever had focus when the overlay opened, restored on close so a keyboard user is
// put back where they were instead of at the top of the document. Same contract as
// detail-panel.js's panelTriggerElement.
let shortcutsTrigger = null;

// Deliberately a local copy of detail-panel.js's PANEL_FOCUSABLE_SELECTOR idea rather
// than a call into that file: this overlay must keep working regardless of what happens
// to detail-panel.js, and the whole trap is a dozen lines.
const SHORTCUTS_FOCUSABLE_SELECTOR =
  'a[href], button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])';

function isShortcutsOpen() {
  const overlay = el("shortcuts-overlay");
  return Boolean(overlay) && !overlay.hidden;
}

// Tab/Shift+Tab cycle only among the overlay's own controls while it is open. Attached
// to the overlay element itself, so it is a no-op whenever the overlay is hidden.
function trapShortcutsFocus(ev) {
  if (ev.key !== "Tab") return;
  const overlay = el("shortcuts-overlay");
  if (!overlay || overlay.hidden) return;
  const focusable = Array.from(overlay.querySelectorAll(SHORTCUTS_FOCUSABLE_SELECTOR)).filter(
    (node) => node.getClientRects().length > 0
  );
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  const goingBackward = ev.shiftKey;
  const atEdge = goingBackward ? document.activeElement === first : document.activeElement === last;
  if (atEdge || !overlay.contains(document.activeElement)) {
    ev.preventDefault();
    (goingBackward ? last : first).focus();
  }
}

function setShortcutsButtonExpanded(expanded) {
  const button = el("shortcuts-button");
  if (button) button.setAttribute("aria-expanded", expanded ? "true" : "false");
}

function openShortcuts() {
  const overlay = el("shortcuts-overlay");
  if (!overlay || !overlay.hidden) return false;
  renderShortcutsBody();
  shortcutsTrigger = document.activeElement;
  overlay.hidden = false;
  setShortcutsButtonExpanded(true);
  const close = el("shortcuts-close");
  if (close) close.focus({ preventScroll: true });
  return true;
}

function closeShortcuts() {
  const overlay = el("shortcuts-overlay");
  if (!overlay || overlay.hidden) return false;
  overlay.hidden = true;
  setShortcutsButtonExpanded(false);
  const trigger = shortcutsTrigger;
  shortcutsTrigger = null;
  // Focusing a node that has since left the DOM throws in some browsers and restores
  // nothing useful in the rest, so an unusable trigger is a deliberate no-op.
  if (trigger && trigger.isConnected && typeof trigger.focus === "function") {
    trigger.focus({ preventScroll: true });
  }
  return true;
}

function toggleShortcuts() {
  return isShortcutsOpen() ? closeShortcuts() : openShortcuts();
}

// Escape is handled ahead of the typing guard on purpose: it is not a character key, so
// swallowing it inside a text field would be wrong. search.js clears the search box from
// its own input-level handler; this layer only decides between "dismiss the overlay" and
// "dismiss the detail panel", closing at most one thing per press (topmost first).
function handleEscapeKey(ev) {
  if (isShortcutsOpen()) {
    ev.preventDefault();
    closeShortcuts();
    return;
  }
  closeDetailPanel();
}

const SHORTCUT_ACTIONS = {
  "/": focusSearchInput,
  "?": toggleShortcuts,
  h: recenterMap,
  r: recenterMap,
  l: copyLinkShortcut,
  b: cycleBoroughFilter,
};

function digitLayerIndex(key) {
  if (key < String(SHORTCUT_LAYER_DIGIT_MIN) || key > String(SHORTCUT_LAYER_DIGIT_MAX)) return -1;
  return Number(key) - SHORTCUT_LAYER_DIGIT_MIN;
}

function handleGlobalKeydown(ev) {
  // Already acted on by a more specific handler (search.js's Arrow/Enter, the focus
  // traps): never act on the same keystroke twice.
  if (ev.defaultPrevented) return;
  // Mid-IME composition: `key` is meaningless here (229 is the legacy signal for it).
  if (ev.isComposing || ev.keyCode === 229) return;
  if (ev.key === "Escape") {
    handleEscapeKey(ev);
    return;
  }
  if (hasCommandModifier(ev)) return; // Cmd/Ctrl/Alt combinations belong to the browser
  if (isTypingContext(ev)) return; // rule 1: never hijack a key while the user types
  if (ev.key.length !== 1) return; // Tab, arrows, F-keys and friends are not ours
  const key = ev.key.toLowerCase();
  if (isShortcutsOpen()) {
    // While the overlay is up, everything behind it is inert; only `?` (close) applies.
    if (key === "?") {
      ev.preventDefault();
      closeShortcuts();
    }
    return;
  }
  const layerIndex = digitLayerIndex(key);
  if (layerIndex >= 0) {
    if (toggleLayerByIndex(layerIndex)) ev.preventDefault();
    return;
  }
  const action = SHORTCUT_ACTIONS[key];
  if (!action) return;
  // preventDefault only when the action really ran, so an unavailable target (no map
  // yet, no search box) leaves the browser's own behavior for that key intact.
  if (action()) ev.preventDefault();
}

function initKeyboardShortcuts() {
  document.addEventListener("keydown", handleGlobalKeydown);
  const overlay = el("shortcuts-overlay");
  if (overlay) {
    overlay.addEventListener("keydown", trapShortcutsFocus);
    // Click-outside dismiss: only a click on the backdrop itself, never one that
    // started inside the dialog.
    overlay.addEventListener("click", (ev) => {
      if (ev.target === overlay) closeShortcuts();
    });
  }
  const close = el("shortcuts-close");
  if (close) close.addEventListener("click", () => closeShortcuts());
  const button = el("shortcuts-button");
  if (button) button.addEventListener("click", () => toggleShortcuts());
}

function start() {
  buildPanel();
  initAlertsBanner();
  initMap();
  initKeyboardShortcuts();
  initUrlState();
  watchFrameInputs();
  setConnection("connecting", "Connecting…");
  refreshAll().then(() => {
    reframeIfDefault();
    connectStream();
  });
  // One-shot: static GTFS route shapes (24h TTL) don't belong in the polling/SSE
  // cycle above (see SUBWAY_SHAPES_KEY in map-layers.js) -- fetch them once via the
  // same fetchFeed/applyEnvelope machinery and let them sit as a map backdrop.
  fetchFeed(SUBWAY_SHAPES_KEY);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", start);
} else {
  start();
}
