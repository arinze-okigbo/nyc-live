/*
 * Map layers: colors, zoom-tiered per-feed deck.gl layer builders, hover tooltips, and
 * the feed -> layer registry (FEEDS) that drives both the map and the sidebar panel.
 *
 * Depends on: utils.js (escapeHtml), state.js (overlay, state). Loads after both.
 */

// Validated status step from the dataviz palette (references/palette.md): STATUS_CRITICAL
// is the skill's documented "critical" step verbatim. The Citi Bike availability ramp
// (BIKE_EMPTY..BIKE_FULL below) is single-hue with monotone lightness, inverted for the
// dark basemap so brighter means more bikes. The density heatmap keeps deck.gl's own
// warm ramp.
const STATUS_CRITICAL = [208, 59, 59]; // #d03b3b
const MUTED_INK = [137, 135, 129]; // #898781 -- "no data", never a point on the scale

// Restaurant grades read as status, not an arbitrary new hue: A and C are the exact
// --fresh/--error CSS variables from tokens.css, converted to RGB for deck.gl.
// GRADE_B is deliberately NOT --stale's literal #f4a259 -- run through the dataviz
// skill's validate_palette.js (--pairs all, since any two grades can sit side by side
// on the map), #f4a259 next to GRADE_A's green fails the CVD-separation floor (worst
// pair ΔE 5.6 under protanopia, below the 6.0 floor); #d97f24, a darker/more saturated
// amber on the same hue, clears it (ΔE 8.1 under deuteranopia) while staying far enough
// from MUTED_INK's gray under normal vision (ΔE 15.1, clears the 15.0 floor). Badge/text
// uses of --stale elsewhere (tokens.css, chrome.css) are unaffected -- this divergence
// is local to the restaurant-grade map layer only.
// Anything that isn't A/B/C (ungraded, pending, null) uses MUTED_INK, same as "no data"
// elsewhere on this map.
const GRADE_A = [46, 204, 113]; // --fresh #2ecc71
const GRADE_B = [217, 127, 36]; // #d97f24 -- validated amber, see comment above
const GRADE_C = [239, 71, 111]; // --error #ef476f

// Hover feedback and update-animation tuning. HOVER_HIGHLIGHT reuses plain white (already
// on the palette as the stroke color below) blended in by deck.gl's autoHighlight, so
// hovering a marker brightens it instead of introducing a new hue. UPDATE_TRANSITION_MS
// is how long a marker takes to ease into a new value on refresh, applied only where the
// underlying quantity itself moves continuously (e.g. bike-fill ratio) -- never on data
// that is supposed to jump instantly (a train's route, a letter grade), where an eased
// blend would just show a muddy in-between color for no benefit.
const HOVER_HIGHLIGHT = [255, 255, 255, 100];
const UPDATE_TRANSITION_MS = 600;

function gradeColor(grade) {
  if (grade === "A") return GRADE_A;
  if (grade === "B") return GRADE_B;
  if (grade === "C") return GRADE_C;
  return MUTED_INK;
}

function lerpColor(from, to, t) {
  const c = Math.max(0, Math.min(1, t));
  return [
    Math.round(from[0] + (to[0] - from[0]) * c),
    Math.round(from[1] + (to[1] - from[1]) * c),
    Math.round(from[2] + (to[2] - from[2]) * c),
  ];
}

// MTA route colours exactly as the agency publishes them in the static GTFS feed this
// app already ingests (gtfs_subway.zip, routes.txt `route_color`, checked 2026-12-19),
// so the map, the alerts list and the MTA's own signage agree. Every route id the live
// arrivals and the shapes feed carry is listed, including the express (6X, 7X, FX),
// shuttle (GS, FS, H) and Staten Island Railway (SI) ids: before, those fell through to
// the fallback amber, which is this page's "live / selected" accent and must never mean
// a train line. Several pairs are close under colour-vision deficiency (red 1/2/3 vs
// orange B/D/F/M); re-hexing would drift from the agency's colours, so every marker also
// carries its route in the tooltip and detail title as the secondary cue.
const ROUTE_COLORS = {
  "1": [216, 34, 51], "2": [216, 34, 51], "3": [216, 34, 51], // #D82233
  "4": [0, 153, 82], "5": [0, 153, 82], "6": [0, 153, 82], "6X": [0, 153, 82], // #009952
  "7": [154, 56, 161], "7X": [154, 56, 161], // #9A38A1
  A: [0, 98, 207], C: [0, 98, 207], E: [0, 98, 207], // #0062CF
  B: [235, 104, 0], D: [235, 104, 0], F: [235, 104, 0], FX: [235, 104, 0], M: [235, 104, 0], // #EB6800
  G: [121, 149, 52], // #799534
  J: [142, 92, 51], Z: [142, 92, 51], // #8E5C33
  L: [124, 133, 140], // #7C858C
  N: [246, 188, 38], Q: [246, 188, 38], R: [246, 188, 38], W: [246, 188, 38], // #F6BC26
  S: [124, 133, 140], GS: [124, 133, 140], FS: [124, 133, 140], H: [124, 133, 140], // #7C858C
  SI: [8, 23, 156], // #08179C
};

// Anything ROUTE_COLORS doesn't know (an unrecognised subway route, and most bus route
// codes -- see busLayer). A neutral light grey, not the amber accent: amber means "live"
// and "selected" on this page and nothing else. Hoisted to one shared constant rather
// than an array literal inside the accessors that need it, because those accessors run
// once per record per attribute rebuild.
const ROUTE_FALLBACK_COLOR = [176, 184, 196];

// ---------------------------------------------------------------------------
// Derived-array cache.
//
// located(), boroughFiltered() and subwayTrains() below are pure functions of an
// envelope's `records` array (plus `selectedBorough`), and a refresh always replaces the
// envelope wholesale with freshly-parsed records -- so that records array's own identity
// is an exact cache key: same array in, same derived array back out.
//
// The point is not the filter pass itself (that is microseconds). deck.gl decides
// whether a layer's attribute buffers are dirty by comparing the `data` prop *by
// identity*, so handing a layer a freshly-allocated array makes it re-run every accessor
// over every record and re-upload the buffers -- even when the contents are identical.
// renderLayers() fires on every zoom event and on every single feed's refresh, and
// renderLayersNow() rebuilds every visible layer each time, so without this cache one
// zoom frame (or one feed ticking) re-ran getFillColor over all ~7500 drawn records in
// every other layer as well. Measured over the full layer set: 3.4 ms of main-thread JS
// per render before, 0.3 ms after.
//
// A WeakMap key means a cache entry dies with the records array that owns it, so a long
// session's superseded refreshes are not held alive by this.
// ---------------------------------------------------------------------------
const derivedCache = new WeakMap();

function derivedFor(records) {
  let entry = derivedCache.get(records);
  if (!entry) {
    entry = { located: null, byBorough: null, trains: null, clusters: null };
    derivedCache.set(records, entry);
  }
  return entry;
}

function located(records) {
  const entry = derivedFor(records);
  if (!entry.located) entry.located = records.filter((r) => r.lat != null && r.lon != null);
  return entry.located;
}

// Case-insensitive match against the shared `selectedBorough` global (state.js) --
// "all" (the default) always matches. See BOROUGHS' comment in state.js for why this
// can't just be `===`: the three feeds that carry a borough field don't agree on case.
function inBorough(value) {
  if (selectedBorough === "all") return true;
  return typeof value === "string" && value.toUpperCase() === selectedBorough.toUpperCase();
}

// Applied by the three layer builders below whose record types actually carry a clean
// borough field (cameraLayer/area, layer311/borough, inspectionsLayer/boro) and by
// their sidebar counts (boroughCountLabel), so the markers drawn on the map and the
// count text next to their checkbox never disagree about what "selected" means. Every
// other layer (subway, density, Citi Bike, buses) ignores selectedBorough entirely --
// they don't have a comparable borough field, so forcing one on would be a fabrication.
// Memoized per (records array, field, selectedBorough) through the same derived-array
// cache as located() above -- so switching to a borough and back, or any re-render while
// a borough is selected, hands deck.gl the identical array it already has on the GPU
// instead of an equal-but-new one.
function boroughFiltered(records, field) {
  if (selectedBorough === "all") return records;
  const entry = derivedFor(records);
  if (!entry.byBorough) entry.byBorough = new Map();
  const key = `${field}|${selectedBorough}`;
  let filtered = entry.byBorough.get(key);
  if (!filtered) {
    filtered = records.filter((r) => inBorough(r[field]));
    entry.byBorough.set(key, filtered);
  }
  return filtered;
}

// Sidebar count text (FEEDS[].count) for the three borough-filterable layers: once a
// borough is selected this shows "<drawn> of <total> <noun> · <borough>" instead of the
// unfiltered citywide total, so the number next to the checkbox always matches what's
// actually on the map -- never a stale count left over from before the filter changed.
function boroughCountLabel(records, field, noun) {
  const total = records.length;
  if (selectedBorough === "all") return `${total.toLocaleString()} ${noun}`;
  return `${boroughFiltered(records, field).length} of ${total} ${noun} · ${selectedBorough}`;
}

// Bus route ids from MTA Bus Time (BusVehicle.route_id) are agency-qualified, e.g.
// "MTA NYCT_Q30" -- strip the agency prefix for the short route code that's actually
// painted on the bus and shown to riders. Used for the marker color lookup below,
// the hover tooltip, and the detail panel title.
function busRouteLabel(routeId) {
  if (!routeId) return "?";
  const idx = routeId.indexOf("_");
  return idx === -1 ? routeId : routeId.slice(idx + 1);
}

// One dot per train, at the stop it is next due at (coordinates come from the static
// stops feed). Nothing is interpolated between stations. Memoized on the records array
// like located()/boroughFiltered() above: the dedupe is a pure function of the arrivals
// in this envelope, and re-running it per render would hand deck.gl a new array every
// time (see the derived-array cache comment).
function subwayTrains(records) {
  const entry = derivedFor(records);
  if (entry.trains) return entry.trains;
  const best = new Map();
  for (const rec of located(records)) {
    const current = best.get(rec.trip_id);
    if (!current || rec.eta_s < current.eta_s) best.set(rec.trip_id, rec);
  }
  entry.trains = Array.from(best.values());
  return entry.trains;
}

// ---------------------------------------------------------------------------
// Zoom tiers.
//
// No zoom level may be cluttered, so every layer picks a representation per tier
// instead of drawing the same marker everywhere:
//
//   city          (< 12)     dense point layers are aggregated (hexbins, numbered
//                            clusters, a density surface) or held back until zoomed in;
//                            moving vehicles are small route-coloured dots.
//   neighbourhood (12..14.5) every record is a small status-coloured dot, no glyphs.
//   street        (>= 14.5)  disc plus pictogram markers.
//
// Hard rule (commit 9f30fc6): one deck.gl layer id is always one layer class. Each tier
// therefore draws under its own suffixed id ("-dot", "-cluster", "-hex", "-glyph"), and
// `markerKey` carries the logical id tooltips and the detail panel look up (layerKey).
// ---------------------------------------------------------------------------
const TIER_NEIGHBOURHOOD_ZOOM = 12;
const TIER_STREET_ZOOM = 14.5;

function zoomTier(zoom) {
  if (zoom < TIER_NEIGHBOURHOOD_ZOOM) return "city";
  if (zoom < TIER_STREET_ZOOM) return "neighbourhood";
  return "street";
}

// Last zoom renderLayersNow saw. renderLayers() fires on every zoom event, so this is
// always current by the time a builder reads it.
let currentZoom = NYC.zoom;

// A thin dark rim around every dot: on the dark basemap it is what separates two
// touching dots of the same hue (two trains on one line) without adding a colour.
const DOT_EDGE = [10, 12, 16, 220];
const DOT_PX = { city: 2.5, neighbourhood: 4 };

// Status is never colour alone. A layer whose records carry a "not now" state (an outage
// that is only scheduled, a camera that is offline, an incident the publisher did not
// rank) passes `ring(d)`: those records draw as a hollow ring in their colour on a dark
// fill, the rest as filled discs. It is the same shape language as the page's status
// vocabulary (filled = live / now, hollow = not live), so the difference survives
// greyscale, colour-vision deficiency and a dark screen in sunlight.
const RING_FILL = [16, 20, 26, 235];
const RING_LINE_PX = { dot: 1.6, marker: 2.2 };

function solidRgb(color) {
  return [color[0], color[1], color[2]];
}

/** getFillColor / getLineColor / getLineWidth for a layer with an optional `ring(d)`.
 * Without one it returns the plain props the layer always had. */
function ringProps(getFillColor, ring, edge, lineWidth, ringWidth) {
  if (!ring) return { getFillColor, getLineColor: edge, getLineWidth: lineWidth };
  return {
    getFillColor: (d) => (ring(d) ? RING_FILL : resolveAccessor(getFillColor, d)),
    getLineColor: (d) => (ring(d) ? [...solidRgb(resolveAccessor(getFillColor, d)), 255] : edge),
    getLineWidth: (d) => (ring(d) ? ringWidth : lineWidth),
  };
}

/** The same trigger for every accessor ringProps may have produced. */
function ringTriggers(updateTriggers, ring) {
  const triggers = { ...(updateTriggers || {}) };
  if (ring && "getFillColor" in triggers) {
    triggers.getLineColor = triggers.getFillColor;
    triggers.getLineWidth = triggers.getFillColor;
  }
  return triggers;
}

/** Small status-coloured dots: the neighbourhood representation of every point layer,
 * and the city one for moving vehicles. Always a ScatterplotLayer under `${id}-dot`. */
function dotLayer(id, data, props) {
  const { ring, ...rest } = props;
  const paint = ring
    ? ringProps(rest.getFillColor, ring, DOT_EDGE, 1, RING_LINE_PX.dot)
    : {};
  return new deck.ScatterplotLayer({
    id: `${id}-dot`,
    markerKey: id,
    data,
    pickable: true,
    autoHighlight: true,
    highlightColor: HOVER_HIGHLIGHT,
    radiusUnits: "pixels",
    getPosition: (d) => [d.lon, d.lat],
    stroked: true,
    getLineColor: DOT_EDGE,
    lineWidthUnits: "pixels",
    getLineWidth: 1,
    ...rest,
    ...paint,
    updateTriggers: ringTriggers(rest.updateTriggers, ring),
  });
}

// ---------------------------------------------------------------------------
// City-tier aggregation: numbered clusters.
//
// A fixed screen-space grid, binned at the integer zoom level in deck.gl's own
// 512px-tile Web Mercator space. Cheap (one pass), deterministic (no jitter between
// renders), memoised per records array and zoom level, and recomputed only when the
// integer zoom changes. The cluster sits at its members' centroid, not the cell
// centre, so it lands where the records actually are.
// ---------------------------------------------------------------------------
const CLUSTER_CELL_PX = 80;

function mercatorPx(lon, lat, scale) {
  const sin = Math.sin((lat * Math.PI) / 180);
  return [
    ((lon + 180) / 360) * scale,
    (0.5 - Math.log((1 + sin) / (1 - sin)) / (4 * Math.PI)) * scale,
  ];
}

function gridClusters(records, zoom) {
  const level = Math.max(0, Math.floor(zoom));
  const entry = derivedFor(records);
  if (!entry.clusters) entry.clusters = new Map();
  const cached = entry.clusters.get(level);
  if (cached) return cached;
  const scale = 512 * 2 ** level;
  const cells = new Map();
  for (const rec of records) {
    const [x, y] = mercatorPx(rec.lon, rec.lat, scale);
    const key = `${Math.floor(x / CLUSTER_CELL_PX)}:${Math.floor(y / CLUSTER_CELL_PX)}`;
    let cell = cells.get(key);
    if (!cell) {
      cell = { lon: 0, lat: 0, count: 0, members: [] };
      cells.set(key, cell);
    }
    cell.lon += rec.lon;
    cell.lat += rec.lat;
    cell.count += 1;
    cell.members.push(rec);
  }
  const clusters = Array.from(cells.values(), (c) => ({
    lon: c.lon / c.count,
    lat: c.lat / c.count,
    count: c.count,
    members: c.members,
  }));
  const result = { clusters, labelled: clusters.filter((c) => c.count > 1) };
  entry.clusters.set(level, result);
  return result;
}

function clusterRadius(count) {
  if (count <= 1) return 3.5;
  return Math.min(20, 7 + 1.6 * Math.sqrt(count));
}

function compactCount(n) {
  return n >= 1000 ? `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}k` : String(n);
}

/** Numbered cluster bubbles for one layer: a ScatterplotLayer under `${id}-cluster`
 * and its count labels as a TextLayer under `${id}-cluster-label`. `aggregateOf` tells
 * the tooltip and the click handler this is a summary (click zooms in), not a record. */
// `ring` draws a dark bubble with a coloured rim and coloured count instead of a filled
// one, so two layers that share a hue family (311 red, elevator outages red) stay
// distinguishable when both are on.
function clusterLayers(id, records, color, noun, ring) {
  return clusterLayersFrom(id, gridClusters(records, currentZoom), color, noun, ring, null);
}

/** The drawing half of clusterLayers, shared with the server-side 311 grid: `binned` is
 * `{clusters, labelled}`; `extra` adds props (e.g. the grid's freshness) the tooltip reads. */
function clusterLayersFrom(id, binned, color, noun, ring, extra) {
  const { clusters, labelled } = binned;
  const ink = ring ? color : contrastInk(color);
  return [
    new deck.ScatterplotLayer({
      ...(extra || {}),
      id: `${id}-cluster`,
      markerKey: `${id}-cluster`,
      aggregateOf: id,
      aggregateNoun: noun,
      data: clusters,
      pickable: true,
      autoHighlight: true,
      highlightColor: HOVER_HIGHLIGHT,
      radiusUnits: "pixels",
      getPosition: (d) => [d.lon, d.lat],
      getRadius: (d) => clusterRadius(d.count),
      getFillColor: ring ? [16, 20, 26, 235] : [...color, 210],
      stroked: true,
      getLineColor: ring ? [...color, 230] : [...color, 60],
      lineWidthUnits: "pixels",
      getLineWidth: ring ? 2 : 3,
    }),
    new deck.TextLayer({
      id: `${id}-cluster-label`,
      data: labelled,
      pickable: false,
      getPosition: (d) => [d.lon, d.lat],
      getText: (d) => compactCount(d.count),
      getSize: 11,
      getColor: ink,
      fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif",
      fontWeight: 600,
      getTextAnchor: "middle",
      getAlignmentBaseline: "center",
    }),
  ];
}

// ---------------------------------------------------------------------------
// Street-tier markers: a disc in the record's own colour with its pictogram knocked
// out of it.
// ---------------------------------------------------------------------------
let iconAtlas = null;
let iconAtlasPending = false;

function ensureIconAtlas() {
  if (iconAtlas || iconAtlasPending) return;
  iconAtlasPending = true;
  buildIconAtlas().then((atlas) => {
    iconAtlas = atlas;
    iconAtlasPending = false;
    renderLayers();
  });
}

const ICON_MIN_PX = 20;
const ICON_MAX_PX = 30;
const ICON_GROWTH_END_ZOOM = 18;

function iconSizeForZoom(zoom) {
  const span = ICON_GROWTH_END_ZOOM - TIER_STREET_ZOOM;
  const t = Math.max(0, Math.min(1, (zoom - TIER_STREET_ZOOM) / span));
  return ICON_MIN_PX + t * (ICON_MAX_PX - ICON_MIN_PX);
}

const MARKER_INK_LIGHT = [255, 255, 255];
const MARKER_INK_DARK = [10, 12, 16];
const MARKER_DISC_EDGE = [10, 12, 16, 200];

/** Pick the glyph ink that actually contrasts with the disc under it (WCAG relative
 * luminance): white disappears on the yellow lines, dark disappears on the blue ones. */
function contrastInk(rgb) {
  const channel = (value) => {
    const c = value / 255;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  };
  const luminance =
    0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2]);
  return luminance > 0.45 ? MARKER_INK_DARK : MARKER_INK_LIGHT;
}

const resolveAccessor = (accessor, d) => (typeof accessor === "function" ? accessor(d) : accessor);

// ---------------------------------------------------------------------------
// Street-tier declutter.
//
// At street zoom every layer draws full disc + glyph markers, and with several layers on
// they pile up on each other. A marker keeps its full form only where it does not overlap
// a marker already placed; layers are placed in priority order (trains first, restaurant
// grades last). A marker that loses is drawn as a small dot in its own colour, still
// hoverable and clickable, so nothing is hidden and nothing is invented: zooming in
// further frees the space and it grows back into a full marker.
//
// Placement is screen-space, so it is recomputed when a gesture ends (moveend) and when
// data changes while idle. During a zoom or pan gesture the last placement is reused, so
// the GPU attributes are not rebuilt every frame.
// ---------------------------------------------------------------------------
const STREET_PRIORITY = {
  subway: 9,
  elevators: 8,
  ny511: 7,
  nyc311: 6,
  bus: 5,
  airquality: 5,
  citibike: 4,
  cameras: 2,
  dohmh: 1,
};
const OVERFLOW_DOT_PX = 3.5;
// Background layers stay neighbourhood-style dots until well inside the street tier, so
// the full markers at zoom ~15 are the things that change your trip (trains, outages,
// incidents, 311); bikes, cameras and restaurant grades grow in as you zoom closer.
const STREET_FULL_MARKER_ZOOM = { citibike: 15.75, cameras: 16.5, dohmh: 16.5 };
const STREET_BACKGROUND_DOT_PX = 4.5;

let mapGestureActive = false;
let streetGrid = null; // Map<cellKey, [x, y][]> for the current placement pass
const declutterCache = new Map(); // layer id -> { data, kept, overflow }

function beginStreetPlacement(recompute) {
  streetGrid = recompute ? new Map() : null;
}

/** Split `data` into records that get a full marker and records drawn as dots. */
function placeMarkers(id, data, sizePx) {
  const cached = declutterCache.get(id);
  if (!streetGrid && cached && cached.data === data) return cached;
  if (!map || !data.length) return { data, kept: data, overflow: [] };
  const grid = streetGrid || new Map();
  const minDist = sizePx * 1.15; // disc diameter is 1.2 x size; allow a hairline touch
  const minDist2 = minDist * minDist;
  const cell = minDist;
  const canvas = map.getCanvas();
  const w = canvas.clientWidth;
  const h = canvas.clientHeight;
  const kept = [];
  const overflow = [];
  for (const d of data) {
    const p = map.project([d.lon, d.lat]);
    if (p.x < -minDist || p.y < -minDist || p.x > w + minDist || p.y > h + minDist) {
      kept.push(d); // off screen: nothing to collide with; placed properly once in view
      continue;
    }
    const cx = Math.floor(p.x / cell);
    const cy = Math.floor(p.y / cell);
    let free = true;
    for (let dx = -1; dx <= 1 && free; dx++) {
      for (let dy = -1; dy <= 1 && free; dy++) {
        const bucket = grid.get(`${cx + dx},${cy + dy}`);
        if (!bucket) continue;
        for (const [x, y] of bucket) {
          const ex = x - p.x;
          const ey = y - p.y;
          if (ex * ex + ey * ey < minDist2) {
            free = false;
            break;
          }
        }
      }
    }
    if (!free) {
      overflow.push(d);
      continue;
    }
    const key = `${cx},${cy}`;
    const bucket = grid.get(key);
    if (bucket) bucket.push([p.x, p.y]);
    else grid.set(key, [[p.x, p.y]]);
    kept.push(d);
  }
  const placed = { data, kept, overflow };
  declutterCache.set(id, placed);
  return placed;
}

/** Disc (ScatterplotLayer, id `${id}`, pickable) plus glyph (IconLayer, id
 * `${id}-glyph`, not pickable so clicks fall through to the disc). Until the sprite
 * atlas has loaded, the disc alone -- same id, same class.
 *
 * `updateTriggers.getFillColor` is renamed to `getColor` on the glyph layer, the accessor
 * it guards there. Never hand deck.gl `updateTriggers: undefined`: an explicit undefined
 * overrides the default {} and layer matching throws, aborting the whole frame. */
function markerLayer(config) {
  const { id, iconKey, getFillColor, transitions, updateTriggers, ring, glyphText, ...rest } = config;
  if (currentZoom < (STREET_FULL_MARKER_ZOOM[id] || 0)) {
    return [
      dotLayer(id, rest.data, {
        getRadius: STREET_BACKGROUND_DOT_PX,
        getFillColor,
        ring,
        updateTriggers: updateTriggers || {},
      }),
    ];
  }
  const size = iconSizeForZoom(currentZoom);
  const placed = placeMarkers(id, rest.data, size);
  const shared = { ...rest, data: placed.kept };
  const overflow = placed.overflow.length
    ? dotLayer(id, placed.overflow, {
        getRadius: OVERFLOW_DOT_PX,
        getFillColor,
        ring,
        updateTriggers: updateTriggers || {},
      })
    : null;
  const paint = ringProps(getFillColor, ring, MARKER_DISC_EDGE, 1.5, RING_LINE_PX.marker);
  const disc = new deck.ScatterplotLayer({
    ...shared,
    id,
    markerKey: id,
    pickable: true,
    autoHighlight: true,
    highlightColor: HOVER_HIGHLIGHT,
    getPosition: (d) => [d.lon, d.lat],
    radiusUnits: "pixels",
    getRadius: size * 0.6,
    stroked: true,
    lineWidthUnits: "pixels",
    ...paint,
    ...(transitions ? { transitions } : {}),
    updateTriggers: ringTriggers(updateTriggers, ring),
  });
  const under = overflow ? [overflow] : [];
  const glyphTriggers = {};
  if (updateTriggers && "getFillColor" in updateTriggers) {
    glyphTriggers.getColor = updateTriggers.getFillColor;
  }
  // Ink on a hollow disc is the status colour itself; on a filled disc it is whichever of
  // dark or white contrasts with the fill.
  const glyphInk = (d) => {
    const fill = resolveAccessor(getFillColor, d);
    return ring && ring(d) ? solidRgb(fill) : contrastInk(fill);
  };
  if (glyphText) {
    // A record whose value IS its meaning (a restaurant's letter grade, an AQI number)
    // shows that value in the disc instead of a pictogram: the reading no longer depends
    // on telling green from amber.
    glyphTriggers.getText = glyphTriggers.getColor;
    const text = new deck.TextLayer({
      id: `${id}-glyph-text`,
      markerKey: id,
      data: shared.data,
      pickable: false,
      getPosition: (d) => [d.lon, d.lat],
      getText: glyphText,
      getColor: glyphInk,
      getSize: size * 0.5,
      sizeUnits: "pixels",
      fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif",
      fontWeight: 700,
      characterSet: "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-",
      getTextAnchor: "middle",
      getAlignmentBaseline: "center",
      updateTriggers: glyphTriggers,
    });
    return [...under, disc, text];
  }
  if (!iconAtlas) {
    ensureIconAtlas();
    return [...under, disc];
  }
  const glyph = new deck.IconLayer({
    id: `${id}-glyph`,
    markerKey: id,
    data: shared.data,
    pickable: false,
    getPosition: (d) => [d.lon, d.lat],
    iconAtlas: iconAtlas.url,
    iconMapping: iconAtlas.mapping,
    getIcon: () => iconKey,
    getColor: glyphInk,
    // A plain number, not an accessor: deck.gl prop-diffs it, so the markers resize on
    // zoom without an updateTrigger and without re-running per record.
    getSize: size * 0.72,
    sizeUnits: "pixels",
    updateTriggers: glyphTriggers,
  });
  return [...under, disc, glyph];
}

/** The common tiered builder for a point layer: `city` picks the city-tier form
 * ("cluster", "dot" or "hidden"); neighbourhood is always dots; street is markers. */
function tieredPointLayer(spec) {
  const { id, data, color, getFillColor, city, noun, iconKey, updateTriggers, dotProps, ring } = spec;
  if (!data.length) return null;
  const tier = zoomTier(currentZoom);
  if (tier === "city") {
    if (city === "hidden") return null;
    // `ring` (a boolean) styles the whole cluster layer as ringed bubbles; `status`
    // (a function) is the per-record hollow-ring status cue used at the finer tiers.
    if (city === "cluster") return clusterLayers(id, data, color, noun, ring);
  }
  if (tier !== "street") {
    return dotLayer(id, data, {
      getRadius: DOT_PX[tier],
      getFillColor,
      ring: spec.status,
      updateTriggers: updateTriggers || {},
      ...(dotProps || {}),
    });
  }
  return markerLayer({
    id,
    iconKey,
    data,
    getFillColor,
    ring: spec.status,
    glyphText: spec.glyphText,
    updateTriggers: updateTriggers || {},
    ...(spec.transitions ? { transitions: spec.transitions } : {}),
  });
}

/** Which tier hides a layer outright, so the sidebar can say "zoom in to see" instead of
 * leaving a switched-on layer silently blank. */
function hiddenAtCurrentZoom(feed) {
  return Boolean(feed.cityForm === "hidden") && zoomTier(currentZoom) === "city";
}

// ---------------------------------------------------------------------------
// Layer builders.
// ---------------------------------------------------------------------------

// City and neighbourhood: one small route-coloured dot per train, at the stop it is next
// due at (coordinates from the static stops feed; nothing is interpolated). Street: the
// disc + train pictogram. Route colour is a categorical jump, never eased.
function subwayLayer(envelope) {
  const data = subwayTrains(envelope.records);
  if (!data.length) return null;
  const getFillColor = (d) => ROUTE_COLORS[d.route_id] || ROUTE_FALLBACK_COLOR;
  const tier = zoomTier(currentZoom);
  if (tier !== "street") {
    return dotLayer("subway", data, {
      getRadius: tier === "city" ? 3 : 4.5,
      getFillColor,
      updateTriggers: { getFillColor: envelope.fetched_at },
    });
  }
  return markerLayer({
    id: "subway",
    iconKey: "subway",
    data,
    getFillColor,
    updateTriggers: { getFillColor: envelope.fetched_at },
  });
}

// A density surface at every zoom: it is already an aggregate of camera detections,
// so it never turns into clutter. Not pickable -- background context for the layers above.
function densityLayer(envelope) {
  const data = located(envelope.records);
  if (!data.length) return null;
  return new deck.HeatmapLayer({
    id: "density",
    data,
    opacity: 0.7,
    getPosition: (d) => [d.lon, d.lat],
    getWeight: (d) => (d.person_mean || 0) + (d.vehicle_mean || 0),
    radiusPixels: 50,
    intensity: 1,
    threshold: 0.05,
    aggregation: "SUM",
  });
}

// ---------------------------------------------------------------------------
// 311 at city zoom: the whole feed, not the loaded page.
//
// The browser loads one page of 311 requests (FEEDS query, limit=1000) for the dots and
// markers, but the cached snapshot holds every request the adapter fetched (~20,000).
// Below the neighbourhood tier the clusters come from `GET /api/nyc_311/grid` (contract
// §2), which bins that full snapshot server-side at the integer zoom, so the city view
// counts every request. data-sync.js owns the fetch (sync311Grid); this file only reads
// `grid311` and decides whether it may be drawn.
//
// If the endpoint is missing (404) or errors, the clusters fall back to the loaded page
// and `nyc311GridInfo` says "N of M", so the sidebar never passes the page off as the city.
// ---------------------------------------------------------------------------
const GRID_311_MIN_ZOOM = 8;
const GRID_311_MAX_ZOOM = 16;

// Last good grid response: { zoom, borough, payload, clusters, labelled }. Kept across
// zoom levels so a wheel zoom shows the previous level's clusters until the new level
// arrives, instead of flickering to the page fallback. Never kept across a borough change.
let grid311 = null;
// Why the grid is not in use ("endpoint unavailable (HTTP 404)", the feed's own error...),
// or null while it is.
let grid311Problem = null;

/** The integer zoom the grid endpoint is asked for at the current view. */
function grid311Zoom() {
  return Math.max(GRID_311_MIN_ZOOM, Math.min(GRID_311_MAX_ZOOM, Math.floor(currentZoom)));
}

/** The grid to draw right now, or null to fall back to the loaded page. */
function usable311Grid() {
  if (!grid311 || grid311.borough !== selectedBorough) return null;
  return grid311;
}

/** What the sidebar's 311 row and the legend need to say about the city view.
 * Published as `window.nyc311GridInfo` (read by status-panel.js / the legend):
 *   source  "grid" (full snapshot) or "page" (client clusters over the loaded page)
 *   total   requests in the feed (grid total_records, else the envelope's own total)
 *   located requests with coordinates (grid located_records, else located page records)
 *   shown   requests the city clusters actually count
 *   problem why the grid is not in use, or null
 *   clustered true when the map currently draws 311 as city clusters (below zoom 12);
 *           false at neighbourhood/street zoom, where the loaded page is drawn as dots */
function publish311GridInfo(envelope) {
  const grid = usable311Grid();
  let info;
  if (grid) {
    const p = grid.payload;
    info = {
      source: "grid",
      total: p.total_records,
      located: p.located_records,
      shown: grid.clusters.reduce((sum, c) => sum + c.count, 0),
      zoom: p.zoom,
      borough: selectedBorough,
      fetched_at: p.fetched_at,
      status: p.status,
      problem: null,
    };
  } else if (envelope) {
    const page = boroughFiltered(located(envelope.records), "borough");
    const total =
      typeof envelope.total_before_filter === "number" && selectedBorough === "all"
        ? Math.max(envelope.total_before_filter, envelope.records.length)
        : envelope.records.length;
    info = {
      source: "page",
      total,
      located: page.length,
      shown: page.length,
      zoom: null,
      borough: selectedBorough,
      fetched_at: envelope.fetched_at,
      status: envelope.status,
      problem: grid311Problem,
    };
  } else {
    info = null;
  }
  if (info) info.clustered = zoomTier(currentZoom) === "city";
  window.nyc311GridInfo = info;
  return info;
}

/** Store a grid response for (zoom, borough). Cells are binned once here, so the layer
 * always gets the same arrays for the same response (deck.gl diffs `data` by identity). */
function set311Grid(zoom, borough, payload) {
  const clusters = payload.cells.map((c) => ({
    lon: c.lon,
    lat: c.lat,
    count: c.count,
    top_type: c.top_type,
  }));
  grid311 = { zoom, borough, payload, clusters, labelled: clusters.filter((c) => c.count > 1) };
  grid311Problem = null;
}

function set311GridProblem(reason) {
  grid311 = null;
  grid311Problem = reason;
}

// City: numbered clusters. Requests pile up on the same blocks, and the count per area
// is the signal at this scale; a dot per request was a red rash over the whole city.
function layer311(envelope) {
  const data = boroughFiltered(located(envelope.records), "borough");
  if (zoomTier(currentZoom) === "city") {
    if (typeof sync311Grid === "function") sync311Grid();
    const grid = usable311Grid();
    if (grid) {
      if (!grid.clusters.length) return null;
      return clusterLayersFrom(
        "nyc311",
        grid,
        STATUS_CRITICAL,
        ["311 request", "311 requests"],
        false,
        { aggregateSource: "grid", aggregateFetchedAt: grid.payload.fetched_at }
      );
    }
  }
  return tieredPointLayer({
    id: "nyc311",
    iconKey: "nyc_311",
    noun: ["311 request", "311 requests"],
    city: "cluster",
    data,
    color: STATUS_CRITICAL,
    getFillColor: [...STATUS_CRITICAL, 235],
  });
}

// Citi Bike: availability ramp for a dark basemap -- dark navy (empty) to pale sky (full),
// single hue, monotone lightness, so "brighter = more bikes" reads without a legend.
const BIKE_EMPTY = [24, 46, 84];
const BIKE_FULL = [156, 198, 242];
const BIKE_HEX_RANGE = [
  [24, 46, 84],
  [33, 70, 124],
  [47, 103, 170],
  [74, 136, 204],
  [114, 168, 226],
  [156, 198, 242],
];

function bikeColor(d) {
  const total = d.capacity || d.bikes_available + d.docks_available;
  if (!total) return [...MUTED_INK, 200];
  return [...lerpColor(BIKE_EMPTY, BIKE_FULL, d.bikes_available / total), 235];
}

// City: hexagons shaded by the SUM of bikes available inside them -- "where can I get a
// bike" is an area question at this scale, and ~2,500 docks as dots hid the map.
// Neighbourhood: one dot per dock on the fill ramp. Street: disc + bike pictogram.
function bikeLayer(envelope) {
  const data = located(envelope.records);
  if (!data.length) return null;
  if (zoomTier(currentZoom) === "city") {
    return new deck.HexagonLayer({
      id: "citibike-hex",
      markerKey: "citibike-hex",
      aggregateOf: "citibike",
      aggregateNoun: ["Citi Bike dock", "Citi Bike docks"],
      data,
      pickable: true,
      autoHighlight: true,
      highlightColor: HOVER_HIGHLIGHT,
      getPosition: (d) => [d.lon, d.lat],
      radius: 420,
      coverage: 0.86,
      extruded: false,
      opacity: 0.45,
      colorRange: BIKE_HEX_RANGE,
      colorAggregation: "SUM",
      getColorWeight: (d) => d.bikes_available || 0,
      updateTriggers: { getColorWeight: envelope.fetched_at },
    });
  }
  return tieredPointLayer({
    id: "citibike",
    iconKey: "citibike",
    city: "dot",
    data,
    color: BIKE_FULL,
    getFillColor: bikeColor,
    // Fill ratio moves continuously between refreshes, so easing reads as "the count
    // updated" rather than a flicker.
    transitions: { getFillColor: UPDATE_TRANSITION_MS },
    updateTriggers: { getFillColor: envelope.fetched_at },
  });
}

const CAMERA_COLOR = [141, 153, 174];

// City: hidden. Camera positions say nothing at city scale (they line the arterials
// fairly evenly); the camera-derived signal at that scale is the density surface.
function cameraLayer(envelope) {
  const data = boroughFiltered(located(envelope.records), "area");
  return tieredPointLayer({
    id: "cameras",
    iconKey: "dot_cameras",
    city: "hidden",
    data,
    color: MUTED_INK,
    getFillColor: [...CAMERA_COLOR, 235],
    // Offline is a hollow ring, not a dimmer grey: two greys were the only cue before.
    status: (d) => !d.is_online,
    updateTriggers: { getFillColor: envelope.fetched_at },
  });
}

// When search.js sets `highlightedBusRoute` (state.js), that route's vehicles grow and
// go opaque while every other bus dims, the same "bring the selection forward" idea as
// the subway route highlight. Radii are in pixels, scaled by the tier's dot size.
const BUS_DEFAULT_ALPHA = 200;
const BUS_DIM_ALPHA = 60; // some other route is highlighted instead
const BUS_HIGHLIGHT_ALPHA = 245;
const BUS_DEFAULT_RADIUS = 1;
const BUS_DIM_RADIUS = 0.75;
const BUS_HIGHLIGHT_RADIUS = 2;

// One hue for every bus. Bus route codes (M15, Q30, B46) never matched a subway colour,
// so the old "coloured by the subway line it parallels" lookup painted the whole fleet in
// the fallback, which was the amber accent. Teal is used by no other layer.
const BUS_COLOR = [45, 190, 180];

function busAlpha(routeId) {
  if (!highlightedBusRoute) return BUS_DEFAULT_ALPHA;
  return busRouteLabel(routeId) === highlightedBusRoute ? BUS_HIGHLIGHT_ALPHA : BUS_DIM_ALPHA;
}

function busRadius(routeId) {
  if (!highlightedBusRoute) return BUS_DEFAULT_RADIUS;
  return busRouteLabel(routeId) === highlightedBusRoute ? BUS_HIGHLIGHT_RADIUS : BUS_DIM_RADIUS;
}

// City and neighbourhood: small route-coloured dots, like the trains -- vehicles are
// moving objects whose spread is the information, and 2px dots do not occlude.
function busLayer(envelope) {
  const data = located(envelope.records);
  if (!data.length) return null;
  const tier = zoomTier(currentZoom);
  const getFillColor = (d) => [...BUS_COLOR, busAlpha(d.route_id)];
  const updateTriggers = {
    getFillColor: [envelope.fetched_at, highlightedBusRoute],
    getRadius: highlightedBusRoute,
  };
  if (tier !== "street") {
    return dotLayer("bus", data, {
      radiusScale: tier === "city" ? 2 : 3.5,
      getRadius: (d) => busRadius(d.route_id),
      stroked: tier !== "city",
      getFillColor,
      updateTriggers,
    });
  }
  return markerLayer({ id: "bus", iconKey: "bus", data, getFillColor, updateTriggers });
}

// Static GTFS route polylines (SubwayRouteShape): the always-on backdrop the trains ride
// on. Not a FEEDS entry -- a 24h-TTL reference layer, not a live feed to switch off.
//
// When alerts-banner.js sets `highlightedRoute` (a line was opened in Service alerts),
// that route's shapes jump to full opacity and a thicker stroke while every other route
// dims further. getColor/getWidth read `highlightedRoute` directly, and updateTriggers
// is keyed on it so deck.gl re-renders on that change alone.
const SHAPE_DIM_ALPHA = 120;
const SHAPE_ECLIPSED_ALPHA = 35; // dimmer still: some other route is highlighted instead
const SHAPE_HIGHLIGHT_ALPHA = 255;
const SHAPE_DIM_WIDTH = 1;
const SHAPE_HIGHLIGHT_WIDTH = 2.6;
const SHAPE_WIDTH_SCALE = { city: 1.6, neighbourhood: 2.2, street: 3 };

function shapeAlpha(routeId) {
  if (!highlightedRoute) return SHAPE_DIM_ALPHA;
  return routeId === highlightedRoute ? SHAPE_HIGHLIGHT_ALPHA : SHAPE_ECLIPSED_ALPHA;
}

function shapeWidth(routeId) {
  return routeId === highlightedRoute ? SHAPE_HIGHLIGHT_WIDTH : SHAPE_DIM_WIDTH;
}

function subwayShapesLayer(envelope) {
  if (!envelope || envelope.status === "error") return null;
  const data = envelope.records;
  if (!data.length) return null;
  return new deck.PathLayer({
    id: "subway_shapes",
    data,
    pickable: false,
    widthUnits: "pixels",
    // A plain prop, not an accessor: thicker lines as you zoom in, with no per-record
    // rebuild on every zoom frame.
    widthScale: SHAPE_WIDTH_SCALE[zoomTier(currentZoom)],
    capRounded: true,
    jointRounded: true,
    getPath: (d) => d.points.map(([lat, lon]) => [lon, lat]),
    getColor: (d) => [...(ROUTE_COLORS[d.route_id] || ROUTE_FALLBACK_COLOR), shapeAlpha(d.route_id)],
    getWidth: (d) => shapeWidth(d.route_id),
    updateTriggers: {
      getColor: highlightedRoute,
      getWidth: highlightedRoute,
    },
  });
}

// City: hidden. A letter grade only means something per restaurant.
function inspectionsLayer(envelope) {
  const data = boroughFiltered(located(envelope.records), "boro");
  return tieredPointLayer({
    id: "dohmh",
    iconKey: "dohmh_inspections",
    city: "hidden",
    data,
    color: GRADE_A,
    // A/B/C is a categorical jump: no transition, or red would ease into green.
    getFillColor: (d) => [...gradeColor(d.grade), 235],
    // The letter itself in the disc at street zoom; "-" for ungraded (the grade field is
    // empty upstream, and a blank disc would read as a rendering fault).
    glyphText: (d) => (d.grade === "A" || d.grade === "B" || d.grade === "C" ? d.grade : "-"),
    updateTriggers: { getFillColor: envelope.fetched_at },
  });
}

// 511NY ranks almost nothing: most live NYC events come back `unknown`, because the feed
// carries publishers that do not grade severity. Grey means "upstream did not rank
// this", NOT "this is fine" -- inventing a rank would fabricate the field a reader acts on.
function incidentColor(severity) {
  if (severity === "major" || severity === "moderate") return STATUS_CRITICAL;
  if (severity === "minor") return GRADE_B;
  return MUTED_INK;
}

// City: numbered clusters (several hundred events, bunched on the highways).
function ny511Layer(envelope) {
  const data = located(envelope.records);
  return tieredPointLayer({
    id: "ny511",
    iconKey: "incident",
    noun: ["traffic incident", "traffic incidents"],
    city: "cluster",
    data,
    color: GRADE_B,
    getFillColor: (d) => [...incidentColor(d.severity), 235],
    // Unranked by the publisher: hollow, so "not graded" never reads as "minor".
    status: (d) => incidentColor(d.severity) === MUTED_INK,
    updateTriggers: { getFillColor: envelope.fetched_at },
  });
}

// An outage scheduled for tonight is not a broken elevator now; the two never share a
// colour.
function outageColor(record) {
  return record.is_upcoming ? GRADE_B : STATUS_CRITICAL;
}

// City: numbered clusters. Outages are station-anchored, so several share one point and
// stacked dots would undercount; the cluster number does not.
function elevatorLayer(envelope) {
  const data = located(envelope.records);
  return tieredPointLayer({
    id: "elevators",
    iconKey: "elevator",
    noun: ["elevator / escalator outage", "elevator / escalator outages"],
    city: "cluster",
    ring: true,
    data,
    color: STATUS_CRITICAL,
    getFillColor: (d) => [...outageColor(d), 235],
    // Scheduled (not yet out) is a hollow ring; out of service now is filled.
    status: (d) => Boolean(d.is_upcoming),
    updateTriggers: { getFillColor: envelope.fetched_at },
  });
}

// The EPA publishes six AQI bands, mapped onto the three steps the validated palette can
// express honestly; the exact number is in the tooltip and the detail panel.
const AQI_MODERATE = 51;
const AQI_UNHEALTHY = 101;

function aqiColor(aqi) {
  if (aqi == null) return MUTED_INK;
  if (aqi < AQI_MODERATE) return GRADE_A;
  if (aqi < AQI_UNHEALTHY) return GRADE_B;
  return STATUS_CRITICAL;
}

// The EPA's own band names, verbatim, so the wording matches airnow.gov.
function aqiBand(aqi) {
  if (aqi == null) return "no reading";
  if (aqi < AQI_MODERATE) return "Good";
  if (aqi < AQI_UNHEALTHY) return "Moderate";
  if (aqi < 151) return "Unhealthy for Sensitive Groups";
  if (aqi < 201) return "Unhealthy";
  if (aqi < 301) return "Very Unhealthy";
  return "Hazardous";
}

// Five sparse readings: a band-coloured dot with a soft halo below street zoom (never
// more than five marks on the map), disc + glyph at street zoom.
function airQualityLayer(envelope) {
  const data = located(envelope.records);
  if (!data.length) return null;
  const getFillColor = (d) => [...aqiColor(d.us_aqi), 235];
  if (zoomTier(currentZoom) !== "street") {
    return dotLayer("airquality", data, {
      getRadius: 5,
      getFillColor,
      getLineColor: (d) => [...aqiColor(d.us_aqi), 70],
      getLineWidth: 5,
      updateTriggers: { getFillColor: envelope.fetched_at, getLineColor: envelope.fetched_at },
    });
  }
  return markerLayer({
    id: "airquality",
    iconKey: "air_quality",
    data,
    getFillColor,
    glyphText: (d) => (d.us_aqi == null ? "-" : String(d.us_aqi)),
    updateTriggers: { getFillColor: envelope.fetched_at },
  });
}

/** "N of M placed" whenever a feed carries records it could not put on the map.
 *
 * Elevator outages join a station *name* to GTFS stops, and a few never match
 * confidently. Those rows are real and still count, so the sidebar says so rather than
 * reporting the smaller number as though it were the whole feed. */
function placedCountLabel(records, noun) {
  const placed = located(records).length;
  if (placed === records.length) return `${placed} ${noun}`;
  return `${placed} of ${records.length} ${noun} mapped`;
}

function trainCount(records) {
  return subwayTrains(records).length;
}

// Sidebar order (and digit shortcuts 1-9) is the order below: the default-on layers
// first, then the opt-in ones roughly by how often a rider wants them. `z` is the draw
// order on the map (higher draws on top): surfaces, then aggregates, then points, with
// the trains always on top.
//
// `query` is each feed's request page. subway_arrivals asks for 10,000 arrivals in the
// next 20 minutes: the full live set is ~4,300 (measured), so every train is drawn; the
// old 800 cut the map to the soonest fifth. If it ever overflows, the layer row says
// "N of M loaded (page limit)" from the envelope's own `truncated` flag.
const FEEDS = [
  {
    key: "subway_arrivals",
    label: "Subway trains",
    query: "limit=10000&horizon_s=1200",
    defaultVisible: true,
    z: 90,
    build: subwayLayer,
    count: (env) => `${trainCount(env.records).toLocaleString()} trains`,
  },
  {
    key: "air_quality",
    label: "Air quality",
    defaultVisible: true, // five sparse readings; unobtrusive and genuinely useful
    z: 80,
    build: airQualityLayer,
    count: (env) => {
      const values = env.records.map((r) => r.us_aqi).filter((v) => v != null);
      if (!values.length) return `${env.records.length} readings`;
      return `${env.records.length} readings · AQI ${Math.min(...values)}–${Math.max(...values)}`;
    },
  },
  {
    key: "citibike",
    label: "Citi Bike",
    query: "limit=3000", // 2,519 docks live (measured); 2,500 cut the last 19
    defaultVisible: false,
    z: 20,
    build: bikeLayer,
    count: (env) => `${env.records.length.toLocaleString()} docks`,
  },
  {
    key: "nyc_311",
    label: "311 requests",
    query: "limit=1000",
    defaultVisible: false,
    z: 40,
    build: layer311,
    // At city zoom the clusters may count the full feed (the 311 grid), not the page.
    count: (env) => {
      const info = window.nyc311GridInfo;
      if (zoomTier(currentZoom) === "city" && info && info.source === "grid") {
        return `${info.located.toLocaleString()} located requests on map · full feed`;
      }
      return boroughCountLabel(env.records, "borough", "requests");
    },
  },
  {
    key: "density",
    label: "Crowd density",
    query: "limit=500&window_s=900",
    defaultVisible: false,
    z: 10,
    build: densityLayer,
    count: (env) => `${env.records.length} cameras`,
  },
  {
    key: "dot_cameras",
    label: "Traffic cameras",
    query: "limit=2000",
    defaultVisible: false,
    cityForm: "hidden",
    z: 30,
    build: cameraLayer,
    count: (env) => boroughCountLabel(env.records, "area", "cameras"),
  },
  {
    key: "mta_elevator_outages",
    label: "Elevator outages",
    query: "limit=500",
    defaultVisible: false,
    z: 60,
    build: elevatorLayer,
    // Both halves matter to a rider planning a trip, and they are not the same claim.
    count: (env) => {
      const out = env.records.filter((r) => !r.is_upcoming).length;
      const soon = env.records.length - out;
      return `${placedCountLabel(env.records, "outages")} · ${out} now, ${soon} scheduled`;
    },
  },
  {
    key: "mta_bus",
    label: "Buses",
    query: "limit=3000", // covers today's live fleet (~2400 vehicles) with headroom
    defaultVisible: false,
    z: 70,
    build: busLayer,
    count: (env) => `${env.records.length.toLocaleString()} buses`,
  },
  {
    key: "ny511_events",
    label: "Traffic incidents",
    query: "limit=1000", // ~893 NYC events today, of ~2400 statewide
    defaultVisible: false,
    z: 50,
    build: ny511Layer,
    count: (env) => `${env.records.length} incidents`,
  },
  {
    key: "dohmh_inspections",
    label: "Restaurant grades",
    query: "limit=1000",
    defaultVisible: false,
    cityForm: "hidden",
    z: 35,
    build: inspectionsLayer,
    count: (env) => boroughCountLabel(env.records, "boro", "inspections"),
  },
];

const WEATHER_KEY = "weather";
// Static GTFS route shapes (24h TTL): fetched once at boot via the same
// fetchFeed/applyEnvelope machinery every other feed uses (see data-sync.js), but kept
// out of FEEDS/STREAM_KEYS -- a background map decoration, not a toggle.
const SUBWAY_SHAPES_KEY = "mta_subway_shapes";
let subwayShapesEnvelope = null;
const STREAM_KEYS = FEEDS.map((f) => f.key).concat([WEATHER_KEY]);
const FEEDS_BY_Z = [...FEEDS].sort((a, b) => a.z - b.z);
// Feed key -> marker layer id, for STREET_PRIORITY.
const FEED_LAYER_ID = {
  subway_arrivals: "subway",
  air_quality: "airquality",
  citibike: "citibike",
  nyc_311: "nyc311",
  density: "density",
  dot_cameras: "cameras",
  mta_elevator_outages: "elevators",
  mta_bus: "bus",
  ny511_events: "ny511",
  dohmh_inspections: "dohmh",
};
const FEEDS_BY_PRIORITY = [...FEEDS].sort(
  (a, b) => (STREET_PRIORITY[FEED_LAYER_ID[b.key]] || 0) - (STREET_PRIORITY[FEED_LAYER_ID[a.key]] || 0)
);

let lastRenderedTier = null;

// ---------------------------------------------------------------------------
// Stable data across SSE ticks.
//
// The stream re-sends every feed every REFRESH_S, whether or not the server's cached
// snapshot changed (stream.py: "polling faster than a TTL just re-serves the cached
// snapshot"). Each push is freshly parsed JSON, so the records array is new even when
// the snapshot is the same one -- and deck.gl diffs `data` by identity, so every tick
// re-ran every accessor and re-uploaded every buffer for Citi Bike (2,500 docks, 10 min
// of identical GBFS between station updates), cameras, 311, restaurant grades... and
// re-binned the Citi Bike hexagons on the CPU.
//
// A snapshot is identified by its fetched_at: the same fetched_at with the same record
// count and page is the same snapshot, so the layer keeps the array it already has on the
// GPU. Feeds whose records are computed per request (subway arrivals carry eta_s relative
// to now; density aggregates a sliding window) are never reused.
// ---------------------------------------------------------------------------
const VOLATILE_FEEDS = new Set(["subway_arrivals", "density"]);
const stableSnapshots = new Map(); // feed key -> { signature, records }

function snapshotSignature(envelope) {
  return `${envelope.fetched_at}|${envelope.records.length}|${envelope.total_before_filter}|${envelope.truncated}`;
}

/** The envelope a builder should draw: the one given, but holding the previous records
 * array when the snapshot is unchanged. Never alters what the sidebar or panel read. */
function stableEnvelope(key, envelope) {
  if (VOLATILE_FEEDS.has(key) || !envelope.fetched_at) return envelope;
  const signature = snapshotSignature(envelope);
  const previous = stableSnapshots.get(key);
  if (previous && previous.signature === signature) {
    if (previous.records === envelope.records) return envelope;
    return { ...envelope, records: previous.records };
  }
  stableSnapshots.set(key, { signature, records: envelope.records });
  return envelope;
}

function renderLayersNow() {
  if (!overlay) return;
  const zoom = map ? map.getZoom() : NYC.zoom;
  currentZoom = zoom;
  const tier = zoomTier(zoom);
  const layers = [];
  // Drawn first (deck.gl stacks later array entries on top), so the route network
  // always sits under every data layer.
  const shapes = subwayShapesLayer(subwayShapesEnvelope);
  if (shapes) layers.push(shapes);
  // Street tier places markers in priority order (see placeMarkers), but draws them in
  // z order, so build into a map first.
  beginStreetPlacement(tier === "street" && !mapGestureActive);
  const order = tier === "street" ? FEEDS_BY_PRIORITY : FEEDS_BY_Z;
  const built = new Map();
  for (const feed of order) {
    const entry = state.get(feed.key);
    // status === "error" means there is no usable data: the layer is not drawn.
    if (!entry || !entry.visible || !entry.envelope) continue;
    if (entry.envelope.status === "error") continue;
    built.set(feed.key, feed.build(stableEnvelope(feed.key, entry.envelope), zoom));
  }
  for (const feed of FEEDS_BY_Z) {
    const layer = built.get(feed.key);
    // Builders may return one layer or a list (disc + glyph, cluster + labels). Spread
    // rather than nest: deck.gl wants a flat list, and list order is draw order.
    if (Array.isArray(layer)) layers.push(...layer);
    else if (layer) layers.push(layer);
  }
  const selection = selectionLayer();
  if (selection) layers.push(selection);
  overlay.setProps({ layers });
  // Crossing a tier boundary changes which layers are held back until zoomed in; the
  // sidebar's per-layer "zoom in to see" note follows it.
  if (tier !== lastRenderedTier) {
    lastRenderedTier = tier;
    if (typeof refreshZoomHints === "function") refreshZoomHints();
  }
  announce311GridInfo();
  // Cheap when nothing changed: legend.js diffs a signature of (tier, visible layers).
  if (typeof refreshLegend === "function") refreshLegend();
}

// Publishes window.nyc311GridInfo and, when it changed, tells the sidebar: the 311 row
// is re-rendered through setPill (status-panel.js) and a `nyc311gridinfo` event fires
// on window for anything else that shows the count.
let last311InfoSignature = "";

function announce311GridInfo() {
  const entry = state.get("nyc_311");
  const envelope = entry && entry.envelope && entry.envelope.status !== "error" ? entry.envelope : null;
  const info = publish311GridInfo(envelope);
  const signature = JSON.stringify(info);
  if (signature === last311InfoSignature) return;
  last311InfoSignature = signature;
  if (envelope && typeof setPill === "function") setPill("nyc_311", envelope);
  window.dispatchEvent(new CustomEvent("nyc311gridinfo", { detail: info }));
}

// The entity whose detail drawer is open gets the page's one accent: an amber ring
// around its marker, drawn on top of everything, so the drawer and the map point at the
// same thing. Amber means "live" and "selected" on this page and nothing else. Reads
// detail-panel.js's open record (refreshed in place as the feed updates, so a moving bus
// keeps its ring).
const SELECTION_RING = [244, 211, 94, 255];

function selectionLayer() {
  if (typeof openPanelRecord === "undefined" || !openPanelRecord) return null;
  const record = openPanelRecord;
  if (record.lat == null || record.lon == null) return null;
  return new deck.ScatterplotLayer({
    id: "selection-ring",
    data: [record],
    pickable: false,
    filled: false,
    stroked: true,
    radiusUnits: "pixels",
    getRadius: zoomTier(currentZoom) === "street" ? 17 : 11,
    lineWidthUnits: "pixels",
    getLineWidth: 2.5,
    getLineColor: SELECTION_RING,
    getPosition: (d) => [d.lon, d.lat],
  });
}

let renderScheduled = false;

// Feed fetches resolve within milliseconds of each other on load and zoom events fire
// every frame; one rAF per burst keeps that to a single layer rebuild.
function renderLayers() {
  if (renderScheduled) return;
  renderScheduled = true;
  requestAnimationFrame(() => {
    renderScheduled = false;
    renderLayersNow();
  });
}

/** The logical layer id ("subway", "cameras", ...) whichever deck.gl layer drew it. */
function layerKey(layer) {
  return (layer && layer.props && layer.props.markerKey) || (layer && layer.id);
}

/** Records inside a picked aggregate: a grid cluster's `members`, or a HexagonLayer
 * bin's `points` (deck.gl 9.0 hands back either the source objects or {source, index}). */
function aggregateMembers(object) {
  if (!object) return [];
  if (Array.isArray(object.members)) return object.members;
  if (Array.isArray(object.points)) return object.points.map((p) => (p && p.source) || p);
  return [];
}

function aggregateTooltip(object, layer) {
  const members = aggregateMembers(object);
  const [one, many] = layer.props.aggregateNoun || ["record", "records"];
  if (layer.props.aggregateSource === "grid") {
    // A server-side cell over the full 311 snapshot: no member records, just the count,
    // the most common complaint and when the snapshot was fetched.
    const n = object.count || 0;
    const top = object.top_type ? `<br/>most common: ${escapeHtml(object.top_type)}` : "";
    const asOf = layer.props.aggregateFetchedAt
      ? ` · as of ${escapeHtml(mapClockLabel(layer.props.aggregateFetchedAt))}`
      : "";
    return {
      html: `<b>${n.toLocaleString()}</b> ${escapeHtml(n === 1 ? one : many)}${top}<br/><span class="tt-hint">full feed${asOf} · click to zoom in</span>`,
    };
  }
  const n = members.length;
  let extra = "";
  if (layer.props.aggregateOf === "citibike") {
    const bikes = members.reduce((sum, d) => sum + (d.bikes_available || 0), 0);
    extra = ` · ${bikes.toLocaleString()} bikes available`;
  }
  return {
    html: `<b>${n.toLocaleString()}</b> ${escapeHtml(n === 1 ? one : many)}${extra}<br/><span class="tt-hint">click to zoom in</span>`,
  };
}

/** Click on a cluster or hexagon: zoom in on it, by at least two levels and at least
 * to the neighbourhood tier, where its records are drawn individually. */
function zoomIntoAggregate(info) {
  if (!map) return;
  const object = info.object || {};
  let center = null;
  if (object.lon != null && object.lat != null) center = [object.lon, object.lat];
  else if (Array.isArray(object.position)) center = object.position;
  else if (info.coordinate) center = info.coordinate;
  if (!center) return;
  const zoom = Math.max(map.getZoom() + 2, TIER_NEIGHBOURHOOD_ZOOM + 0.5);
  map.flyTo({ center, zoom, duration: 700 });
}

// Tooltip clock times in New York time, like every other clock on the page.
const MAP_CLOCK_FORMAT = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  hour: "numeric",
  minute: "2-digit",
  second: "2-digit",
});

function mapClockLabel(iso) {
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? `${MAP_CLOCK_FORMAT.format(new Date(ms))} ET` : "unknown time";
}

function tooltip({ object, layer: drawn }) {
  if (!object || !drawn) return null;
  if (drawn.props && drawn.props.aggregateOf) return aggregateTooltip(object, drawn);
  const layer = { id: layerKey(drawn) };
  if (layer.id === "subway") {
    // The dot sits AT the train's next stop: the feed carries the next stop and its ETA,
    // not the stop the train left or when, so a position between stops would be a guess.
    // The minutes are counted from the predicted arrival time, so they stay true as the
    // snapshot ages; the clock time is the prediction itself.
    const due = Date.parse(object.arrival);
    const mins = Number.isFinite(due) ? Math.max(0, Math.round((due - Date.now()) / 60000)) : null;
    const when = mins == null ? "" : mins === 0 ? "due now" : `due in ${mins} min`;
    const clock = Number.isFinite(due) ? ` (${escapeHtml(mapClockLabel(object.arrival))})` : "";
    return {
      html: `<b>${escapeHtml(object.route_id)} train</b> · next stop ${escapeHtml(
        object.stop_name || object.stop_id
      )}<br/>${when}${clock}<br/><span class="tt-hint">drawn at its next stop · click for the stop list</span>`,
    };
  }
  if (layer.id === "density") {
    return {
      html: `<b>${escapeHtml(object.name || object.camera_id)}</b><br/>people ${object.person_mean.toFixed(
        1
      )} · vehicles ${object.vehicle_mean.toFixed(1)}<br/>${object.sample_count} frames`,
    };
  }
  if (layer.id === "nyc311") {
    return {
      html: `<b>${escapeHtml(object.complaint_type)}</b><br/>${escapeHtml(
        object.descriptor || ""
      )}<br/>${escapeHtml(object.agency)} · ${escapeHtml(object.status || "")} · click for details`,
    };
  }
  if (layer.id === "citibike") {
    return {
      html: `<b>${escapeHtml(object.name)}</b><br/>${object.bikes_available} bikes · ${
        object.docks_available
      } docks · click for details`,
    };
  }
  if (layer.id === "cameras") {
    return {
      html: `<b>${escapeHtml(object.name)}</b><br/>${
        object.is_online ? "online" : "offline"
      } · click for live view`,
    };
  }
  if (layer.id === "dohmh") {
    return {
      html: `<b>${escapeHtml(object.dba || "unnamed")}</b><br/>grade ${escapeHtml(
        object.grade || "ungraded"
      )} · click for details`,
    };
  }
  if (layer.id === "bus") {
    const nextStop = object.next_stop_name ? ` → ${escapeHtml(object.next_stop_name)}` : "";
    return {
      html: `<b>${escapeHtml(busRouteLabel(object.route_id))} bus</b>${nextStop}<br/>click for details`,
    };
  }
  if (layer.id === "ny511") {
    // "unranked" rather than the literal "unknown": upstream not grading an incident is
    // a fact about the feed, not a severity a reader should weigh.
    const severity =
      object.severity && object.severity !== "unknown"
        ? `${escapeHtml(object.severity)} severity`
        : "severity unranked";
    return {
      html: `<b>${escapeHtml(object.event_subtype || object.event_type)}</b><br/>${severity} · click for details`,
    };
  }
  if (layer.id === "elevators") {
    const status = object.is_upcoming ? "outage scheduled" : "out of service now";
    return {
      html: `<b>${escapeHtml(object.station)}</b><br/>${escapeHtml(
        object.equipment_type
      )} ${status} · click for details`,
    };
  }
  if (layer.id === "airquality") {
    const aqi = object.us_aqi == null ? "—" : object.us_aqi;
    return { html: `<b>AQI ${aqi}</b> · ${escapeHtml(aqiBand(object.us_aqi))}<br/>US EPA index · click for details` };
  }
  return null;
}

// Map-control glyphs: inline 16px SVGs in the icons.js style (stroke = currentColor), so
// the controls read as one family with the sidebar pictograms. RECENTER is a house: the
// "home view" convention most map UIs use for "back to the default extent".
const CONTROL_SVG = {
  recenter:
    '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 7.4 8 2.8l5.5 4.6M4.2 6.2v6.6a.7.7 0 0 0 .7.7h2.2V10h1.8v3.5h2.2a.7.7 0 0 0 .7-.7V6.2" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  link:
    '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6.8 9.2a2.6 2.6 0 0 0 3.7 0l2.2-2.2a2.6 2.6 0 0 0-3.7-3.7l-.9.9M9.2 6.8a2.6 2.6 0 0 0-3.7 0L3.3 9a2.6 2.6 0 0 0 3.7 3.7l.9-.9" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>',
  check:
    '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="m3.5 8.4 2.9 2.9 6.1-6.6" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  warn:
    '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 2.6 14 13H2L8 2.6Z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M8 6.6v3M8 11.4v.1" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>',
};

/** One labelled control button: `label` is the aria-label and title, `tip` the short
 * visible label legend.css shows beside the control on hover and keyboard focus. */
function controlButton(glyph, label, tip) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "map-ctrl-btn";
  button.title = label;
  button.dataset.tip = tip;
  button.setAttribute("aria-label", label);
  button.innerHTML = CONTROL_SVG[glyph];
  return button;
}

// A MapLibre IControl (the same onAdd/onRemove contract NavigationControl already uses
// in app.js): returns to the five-borough framing on click -- the same view the page
// opens on, from app.js's frameNyc(), so the home button and `H` can never disagree with
// the initial view. `map.addControl(createRecenterControl(), "top-left")` puts it
// directly below the existing zoom control.
function createRecenterControl() {
  return {
    onAdd(controlMap) {
      const container = document.createElement("div");
      container.className = "maplibregl-ctrl maplibregl-ctrl-group";
      const button = controlButton("recenter", "Show all five boroughs (H)", "Home: five boroughs · H");
      button.addEventListener("click", () => {
        if (typeof frameNyc === "function") frameNyc({ animate: true });
        else controlMap.flyTo({ center: [NYC.longitude, NYC.latitude], zoom: NYC.zoom });
      });
      container.appendChild(button);

      // Every layer's representation depends on the zoom tier (see zoomTier above),
      // which changes as the user zooms with no new envelope data to trigger a rebuild.
      // This is the first point in map-layers.js where a live map instance exists, so
      // it is also the natural place to wire that up.
      controlMap.on("zoom", renderLayers);

      this._container = container;
      this._map = controlMap;
      return container;
    },
    onRemove() {
      if (this._map) this._map.off("zoom", renderLayers);
      if (this._container && this._container.parentNode) {
        this._container.parentNode.removeChild(this._container);
      }
      this._map = null;
      this._container = null;
    },
  };
}

// Set by the copy-link control once it is on the map; app.js's copyShareLink() calls it
// with true/false so a keyboard copy flashes the same glyph a click does.
let copyLinkFeedback = null;

// How long the copy-link button below shows its check (success) or warning (failure)
// glyph before reverting -- long enough to notice, short enough not to look stuck.
const COPY_LINK_FEEDBACK_MS = 1500;

// A MapLibre IControl: copies the current shareable URL (map view in the hash, tab,
// layers and selection in the query -- app.js keeps all of it current) through app.js's
// copyShareLink(), which also confirms in the polite status region. Its visible label
// follows the state: "Copy link to this view", then "Link copied" or "Copy failed".
function createCopyLinkControl() {
  const LABEL = "Copy a link to this view (L)";
  const TIP = "Copy link to this view · L";
  const SUCCESS_GLYPH = "check";
  const ERROR_GLYPH = "warn";
  const FEEDBACK_TIP = { "is-copied": "Link copied", "is-error": "Copy failed: clipboard unavailable" };
  return {
    onAdd() {
      const container = document.createElement("div");
      container.className = "maplibregl-ctrl maplibregl-ctrl-group";
      const button = controlButton("link", LABEL, TIP);
      button.classList.add("copy-link-btn");

      const showFeedback = (glyph, statusClass) => {
        const tip = FEEDBACK_TIP[statusClass];
        clearTimeout(this._feedbackTimer);
        button.classList.remove("is-copied", "is-error");
        button.classList.add(statusClass);
        button.innerHTML = CONTROL_SVG[glyph];
        button.dataset.tip = tip;
        button.setAttribute("aria-label", tip);
        this._feedbackTimer = setTimeout(() => {
          button.classList.remove(statusClass);
          button.innerHTML = CONTROL_SVG.link;
          button.dataset.tip = TIP;
          button.setAttribute("aria-label", LABEL);
        }, COPY_LINK_FEEDBACK_MS);
      };

      // Exposed so the `L` shortcut shows the same glyph feedback as a click.
      this._showResult = (ok) =>
        ok ? showFeedback(SUCCESS_GLYPH, "is-copied") : showFeedback(ERROR_GLYPH, "is-error");
      copyLinkFeedback = this._showResult;
      button.addEventListener("click", () => {
        if (typeof copyShareLink !== "function") {
          showFeedback(ERROR_GLYPH, "is-error");
          return;
        }
        copyShareLink();
      });
      container.appendChild(button);

      this._container = container;
      this._feedbackTimer = null;
      return container;
    },
    onRemove() {
      clearTimeout(this._feedbackTimer);
      if (copyLinkFeedback === this._showResult) copyLinkFeedback = null;
      if (this._container && this._container.parentNode) {
        this._container.parentNode.removeChild(this._container);
      }
      this._container = null;
    },
  };
}

// The borough filter chips in #panel (index.html's #borough-filter). One write site
// for the shared `selectedBorough` global (state.js), mirroring how selectRoute() in
// alerts-banner.js is the sole writer for `highlightedRoute`: update the global,
// reflect the active chip, refresh the three affected layers' sidebar counts (they
// depend on selectedBorough via boroughCountLabel and would otherwise sit stale until
// the next poll/SSE tick), and ask map-layers.js's own renderLayers() to rebuild the
// map -- cameraLayer/layer311/inspectionsLayer's `data` hasn't changed, only which
// records pass the filter, so without this call the map would stay stale too.
const BOROUGH_FILTERED_KEYS = ["dot_cameras", "nyc_311", "dohmh_inspections"];

function setSelectedBorough(borough) {
  if (borough === selectedBorough) return;
  selectedBorough = borough;
  const container = el("borough-filter");
  if (container) {
    for (const chip of container.querySelectorAll(".borough-chip")) {
      const active = chip.dataset.borough === borough;
      chip.classList.toggle("is-active", active);
      chip.setAttribute("aria-pressed", active ? "true" : "false");
    }
  }
  for (const key of BOROUGH_FILTERED_KEYS) {
    const entry = state.get(key);
    if (entry && entry.envelope && typeof setPill === "function") setPill(key, entry.envelope);
  }
  renderLayers();
}

function handleBoroughFilterClick(event) {
  const chip = event.target.closest(".borough-chip[data-borough]");
  if (!chip) return;
  setSelectedBorough(chip.dataset.borough);
}

// Wires the static #borough-filter markup that index.html already renders. Not called
// from app.js's boot sequence (out of scope for this feature -- see the top-of-file
// ownership note); instead this self-initializes on DOMContentLoaded, the same idiom
// app.js itself uses at the bottom of its own file, since these are plain deferred
// scripts with no module system to hand this an explicit call site.
function initBoroughFilter() {
  const container = document.getElementById("borough-filter");
  if (!container) return;
  container.addEventListener("click", handleBoroughFilterClick);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initBoroughFilter);
} else {
  initBoroughFilter();
}
