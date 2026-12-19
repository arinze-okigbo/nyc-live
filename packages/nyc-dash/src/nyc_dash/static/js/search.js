/*
 * Sidebar search: find an already-fetched subway station, Citi Bike dock, or DOT camera
 * by name and jump straight to it, instead of hunting for one marker among thousands on
 * the map; or find a bus route by number and highlight its live vehicles on the map.
 * Entirely client-side over data the app already polls -- no new backend endpoint.
 *
 * Depends on: utils.js (el, escapeHtml), state.js (state, map, highlightedBusRoute, NYC),
 * map-layers.js (busRouteLabel, renderLayers), detail-panel.js (DETAIL_BUILDERS).
 * Self-initializes on DOMContentLoaded like app.js does, since this file must not
 * require app.js to know about it.
 *
 * Three of the four searchable kinds (subway, Citi Bike, DOT cameras) resolve to one
 * named record with coordinates: selecting one flies the map there and opens that
 * record's real detail panel via the shared DETAIL_BUILDERS table, exactly the same
 * handoff a map click already uses. Bus routes are different in kind -- a route is many
 * live vehicles, not one point -- so a bus-route result instead sets `highlightedBusRoute`
 * (state.js) and lets busLayer() (map-layers.js) bring that route's vehicles forward on
 * the map already on screen, the same "drive a map layer through a shared global" idiom
 * alerts-banner.js's route chips already established for highlightedRoute.
 *
 * Keyboard: ArrowUp/ArrowDown move a highlight through the open results (aria-
 * activedescendant on #search-input, per index.html's role="combobox" -- see
 * syncHighlight below), Enter selects the highlighted result (or the first one, if
 * none has been highlighted yet) but only while the list is visible, Escape clears the
 * box, and with the box empty Escape clears an active bus-route highlight (the
 * #bus-route-filter chip's x does the same) -- the results themselves are not real
 * Tab stops (tabindex="-1"), so without this a keyboard-only user could see results but
 * never select one.
 */

// A keystroke-by-keystroke re-filter over ~800 subway arrivals + ~2500 Citi Bike
// stations is cheap, but a short debounce keeps fast typing from queuing up redundant
// filter/render passes.
const SEARCH_DEBOUNCE_MS = 120;
// Enough to see every close match without the dropdown outgrowing the sidebar.
const SEARCH_MAX_RESULTS_PER_KIND = 6;
// Close enough to actually distinguish one station/dock from its neighbors, matching
// the zoom level createRecenterControl() (map-layers.js) uses for its own flyTo, just
// tighter since this centers on one point rather than the whole city.
const SEARCH_FLYTO_ZOOM = 16;

let searchDebounceTimer = null;
let currentSearchResults = [];
// Index into currentSearchResults the user has reached with ArrowUp/ArrowDown, or -1
// for "nothing highlighted yet" -- see moveHighlight/syncHighlight below. Focus itself
// never leaves #search-input (a real <li> can't take focus: they're tabindex="-1" on
// purpose, see renderSearchResults), so this is tracked as plain state, the same
// "shared mutable value, no import machinery" idiom state.js's own globals use.
let highlightedResultIndex = -1;

function searchNormalize(text) {
  return text.trim().toLowerCase();
}

// Haversine distance in meters. City-scale distances are small enough that an
// equirectangular approximation would be indistinguishable in practice, but Haversine
// is barely more code and gives the real great-circle distance with no approximation
// error to reason about near the edges of the metro area (Staten Island to the Bronx is
// still "the same map"), so there's no reason to reach for the cheaper shortcut here.
// No external geo library -- this file has zero dependencies and a five-line formula
// isn't worth gaining one.
const EARTH_RADIUS_M = 6371000;

function toRadians(degrees) {
  return (degrees * Math.PI) / 180;
}

function haversineDistanceMeters(lat1, lon1, lat2, lon2) {
  const dLat = toRadians(lat2 - lat1);
  const dLon = toRadians(lon2 - lon1);
  const sinHalfLat = Math.sin(dLat / 2);
  const sinHalfLon = Math.sin(dLon / 2);
  const a =
    sinHalfLat * sinHalfLat +
    Math.cos(toRadians(lat1)) * Math.cos(toRadians(lat2)) * sinHalfLon * sinHalfLon;
  return 2 * EARTH_RADIUS_M * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

// Where "nearest" is measured from: the map's current center, read fresh every time a
// search actually runs. That's handleSearchInput's existing debounce callback, not a
// new "resort on map pan" listener -- panning while a result list is already open won't
// live-resort it until the next keystroke, which is the same debounce-driven cadence
// this file already uses for re-filtering, not a new one. Falls back to the app's
// default NYC view (state.js's `NYC`, the same constant app.js itself falls back to for
// the initial map view) on the off chance this runs before the map finishes constructing.
function currentSearchOrigin() {
  if (map && typeof map.getCenter === "function") {
    const center = map.getCenter();
    return { lat: center.lat, lon: center.lng };
  }
  return { lat: NYC.latitude, lon: NYC.longitude };
}

// Shared by all three point-based kinds (subway, Citi Bike, cameras): sorts
// already-filtered records nearest-first from `origin` *before* truncating to
// SEARCH_MAX_RESULTS_PER_KIND, so a distant alphabetical match can never bump a closer
// one out of the visible list. Bus routes (searchBusRouteResults) have no single
// lat/lon -- a route is many live vehicles, not one point -- so they're intentionally
// left out of this and keep their existing alphabetical ordering.
function sortByDistance(records, origin) {
  return records
    .map((record) => ({
      record,
      distanceM: haversineDistanceMeters(origin.lat, origin.lon, record.lat, record.lon),
    }))
    .sort((a, b) => a.distanceM - b.distanceM)
    .map((entry) => entry.record);
}

// Reads the same `state` map every layer builder reads (map-layers.js), so search never
// has its own copy of the data or its own idea of what "fresh" means: an errored feed
// contributes zero results here for the same reason it draws nothing on the map.
function searchRecordsFor(key) {
  const entry = state.get(key);
  if (!entry || !entry.envelope || entry.envelope.status === "error") return [];
  return entry.envelope.records || [];
}

// subway_arrivals is one row per (trip, stop) pair, and GTFS gives each platform
// direction its own stop_id (R16N / R16S), so a busy station used to show up once per
// arriving train and platform. A search result is one per *station*: rows are grouped by
// name and proximity (several real stations share a name -- "86 St" is on five lines in
// three boroughs -- so same-name rows more than STATION_GROUP_M apart stay separate).
// Each group keeps its soonest-arriving train, which is the record the result flies to
// and opens, exactly as clicking that train would, plus every route seen there.
const STATION_GROUP_M = 350;

function searchSubwayResults(query, origin) {
  const groups = []; // { name, lat, lon, routes:Set, best }
  const byName = new Map(); // lower-cased name -> groups with that name
  for (const record of searchRecordsFor("subway_arrivals")) {
    if (!record.stop_name || record.lat == null || record.lon == null) continue;
    const name = record.stop_name.toLowerCase();
    if (!name.includes(query)) continue;
    const sameName = byName.get(name) || [];
    let group = sameName.find(
      (g) => haversineDistanceMeters(g.lat, g.lon, record.lat, record.lon) <= STATION_GROUP_M
    );
    if (!group) {
      group = { name: record.stop_name, lat: record.lat, lon: record.lon, routes: new Set(), best: record };
      sameName.push(group);
      byName.set(name, sameName);
      groups.push(group);
    }
    group.routes.add(record.route_id);
    if (record.eta_s < group.best.eta_s) group.best = record;
  }
  const bestByStop = new Map(groups.map((g, i) => [i, Object.assign({}, g.best, { _group: g })]));
  return sortByDistance(Array.from(bestByStop.values()), origin)
    .slice(0, SEARCH_MAX_RESULTS_PER_KIND)
    .map((entry) => {
      const { _group: group, ...record } = entry;
      const routes = Array.from(group.routes).sort((a, b) => a.localeCompare(b, "en", { numeric: true }));
      const mins = Math.round(record.eta_s / 60);
      return {
        kind: "subway",
        label: group.name,
        sublabel: `${routes.join(" ")} · next: ${record.route_id} train ${mins <= 0 ? "arriving now" : `in ${mins} min`}`,
        lat: record.lat,
        lon: record.lon,
        record,
      };
    });
}

function searchCitibikeResults(query, origin) {
  const matches = searchRecordsFor("citibike").filter(
    (record) => record.name && record.name.toLowerCase().includes(query)
  );
  return sortByDistance(matches, origin)
    .slice(0, SEARCH_MAX_RESULTS_PER_KIND)
    .map((record) => ({
      kind: "citibike",
      label: record.name,
      sublabel: `${record.bikes_available} bikes · ${record.docks_available} docks`,
      lat: record.lat,
      lon: record.lon,
      record,
    }));
}

// `kind: "cameras"` matches DETAIL_BUILDERS' actual key for this record type
// (detail-panel.js: `cameras: cameraDetail`), not the dot_cameras state/feed key --
// same as how searchSubwayResults' "subway" kind matches DETAIL_BUILDERS.subway rather
// than the subway_arrivals state key. selectSearchResult looks results up by `kind`.
function searchCameraResults(query, origin) {
  const matches = searchRecordsFor("dot_cameras").filter(
    (record) => record.name && record.name.toLowerCase().includes(query)
  );
  return sortByDistance(matches, origin)
    .slice(0, SEARCH_MAX_RESULTS_PER_KIND)
    .map((record) => ({
      kind: "cameras",
      label: record.name,
      sublabel: [record.area, record.is_online ? "online" : "offline"]
        .filter(Boolean)
        .join(" · "),
      lat: record.lat,
      lon: record.lon,
      record,
    }));
}

// Bus routes have no single named record to fly to (BusVehicle.route_id) -- a route is
// however many vehicles are currently out on it. This groups already-fetched mta_bus
// vehicles by short route label (busRouteLabel, map-layers.js -- the same helper that
// colors bus markers and titles the bus detail panel, not a second parser) and returns
// one result per matching route, kind "bus_route", carrying that label instead of a
// lat/lon/record. selectSearchResult branches on this kind to highlight the route on
// the map rather than flying to a point.
function searchBusRouteResults(query) {
  const vehicleCountByRoute = new Map(); // short route label -> live vehicle count
  for (const record of searchRecordsFor("mta_bus")) {
    if (!record.route_id) continue;
    const label = busRouteLabel(record.route_id);
    if (!label.toLowerCase().includes(query)) continue;
    vehicleCountByRoute.set(label, (vehicleCountByRoute.get(label) || 0) + 1);
  }
  return Array.from(vehicleCountByRoute.entries())
    .sort((a, b) => a[0].localeCompare(b[0]))
    .slice(0, SEARCH_MAX_RESULTS_PER_KIND)
    .map(([route, count]) => ({
      kind: "bus_route",
      label: `${route} bus route`,
      sublabel: `${count} bus${count === 1 ? "" : "es"} live now`,
      route,
    }));
}

// ---------------------------------------------------------------------------
// Subway lines ("A", "L", "7", "SI"): one result per route the live arrivals carry.
// ---------------------------------------------------------------------------
//
// A line is matched on its route id only -- exactly ("a" is the A line), or as a prefix
// for multi-character ids ("s" also offers SI, GS, FS) -- never as a substring, or every
// station with an "a" in its name would drag the A line along. Selecting one highlights
// that route on the map (the same `highlightedRoute` the alerts list drives) and fits
// the map to its shape when the route-shapes feed is loaded.
function searchLineResults(query) {
  const q = query.toUpperCase();
  const trainsByRoute = new Map();
  for (const record of searchRecordsFor("subway_arrivals")) {
    if (!record.route_id) continue;
    const id = String(record.route_id).toUpperCase();
    if (!(id === q || (q.length >= 1 && id.length > 1 && id.startsWith(q)))) continue;
    if (!trainsByRoute.has(record.route_id)) trainsByRoute.set(record.route_id, new Set());
    trainsByRoute.get(record.route_id).add(record.trip_id);
  }
  return Array.from(trainsByRoute.entries())
    .sort((a, b) => (a[0].toUpperCase() === q ? -1 : b[0].toUpperCase() === q ? 1 : a[0].localeCompare(b[0])))
    .slice(0, SEARCH_MAX_RESULTS_PER_KIND)
    .map(([route, trips]) => ({
      kind: "line",
      label: `${route} line`,
      sublabel: `${trips.size} train${trips.size === 1 ? "" : "s"} due in the next 20 min`,
      route,
      feedKey: "subway_arrivals",
    }));
}

/** [west, south, east, north] of one route's shapes, or null without the shapes feed. */
function routeShapeBounds(route) {
  if (typeof subwayShapesEnvelope === "undefined" || !subwayShapesEnvelope) return null;
  if (subwayShapesEnvelope.status === "error") return null;
  let west = Infinity;
  let south = Infinity;
  let east = -Infinity;
  let north = -Infinity;
  for (const shape of subwayShapesEnvelope.records || []) {
    if (shape.route_id !== route) continue;
    for (const [lat, lon] of shape.points || []) {
      if (lon < west) west = lon;
      if (lon > east) east = lon;
      if (lat < south) south = lat;
      if (lat > north) north = lat;
    }
  }
  return Number.isFinite(west) ? [west, south, east, north] : null;
}

function selectLineResult(result) {
  if (typeof selectRoute === "function") {
    if (highlightedRoute !== result.route) selectRoute(result.route);
  } else {
    highlightedRoute = result.route;
    if (typeof renderLayers === "function") renderLayers();
  }
  const bounds = routeShapeBounds(result.route);
  if (map && bounds) {
    map.fitBounds(
      [
        [bounds[0], bounds[1]],
        [bounds[2], bounds[3]],
      ],
      { padding: 48, maxZoom: 14 }
    );
  }
  announceSearch(`${result.route} line highlighted on the map`);
}

// ---------------------------------------------------------------------------
// Neighbourhoods: the city's 2020 Neighborhood Tabulation Areas, from
// GET /api/places/neighborhoods (name, borough, interior point, bbox; the polygons stay
// on the server). Fetched once, lazily, the first time the search box is focused, so
// first paint never waits for it. If the feed is down the index stays empty and search
// simply offers no neighbourhoods; nothing is bundled or guessed.
// ---------------------------------------------------------------------------
let searchNeighborhoods = null; // the endpoint's body once loaded (status, fetched_at, list)
let neighborhoodsRequest = null;
const NEIGHBORHOOD_RESULT_LIMIT = 5;

function loadSearchNeighborhoods() {
  if (searchNeighborhoods || neighborhoodsRequest) return;
  neighborhoodsRequest = fetch("/api/places/neighborhoods", { headers: { accept: "application/json" } })
    .then((resp) => (resp.ok ? resp.json() : null))
    .then((body) => {
      if (body && Array.isArray(body.neighborhoods) && body.neighborhoods.length) {
        for (const hood of body.neighborhoods) hood.key = searchNormalize(hood.name);
        searchNeighborhoods = body;
        // A query typed while the index was loading gets its neighbourhood matches now.
        const input = el("search-input");
        if (input && document.activeElement === input && searchNormalize(input.value)) {
          runAndRenderSearch(input.value);
        }
      }
    })
    .catch(() => {})
    .finally(() => {
      neighborhoodsRequest = null;
    });
}

function searchNeighborhoodResults(query) {
  if (!searchNeighborhoods || query.length < 2) return [];
  const hits = [];
  for (const hood of searchNeighborhoods.neighborhoods) {
    const at = hood.key.indexOf(query);
    if (at === -1) continue;
    // Prefix matches first, then word-start matches ("park" in "Astoria Park"), then the rest.
    const wordStart = at === 0 || /[\s(\-]/.test(hood.key[at - 1]);
    hits.push({ hood, rank: at === 0 ? 0 : wordStart ? 1 : 2 });
  }
  hits.sort((a, b) => a.rank - b.rank || a.hood.name.localeCompare(b.hood.name));
  return hits.slice(0, NEIGHBORHOOD_RESULT_LIMIT).map(({ hood }) => ({
    kind: "neighborhood",
    label: hood.name,
    sublabel: `${hood.borough || "NYC"} · NTA ${hood.id}`,
    hood,
  }));
}

function selectNeighborhoodResult(result) {
  const { hood } = result;
  if (map && Array.isArray(hood.bbox)) {
    map.fitBounds(
      [
        [hood.bbox[0], hood.bbox[1]],
        [hood.bbox[2], hood.bbox[3]],
      ],
      { padding: 40, maxZoom: 15 }
    );
  }
  announceSearch(`Showing ${hood.name}, ${hood.borough || "New York City"}`);
}

// ---------------------------------------------------------------------------
// Boroughs. Borough outlines are not drawn (the polygons stay on the server; see
// neighbourhoods above for the small index that is served). A borough result applies the existing borough filter and frames the map on the
// extent of that borough's own loaded records (cameras, 311, restaurant inspections all
// carry a borough field) -- an extent computed from data, never a hard-coded outline.
// ---------------------------------------------------------------------------
const BOROUGH_SEARCH_FIELDS = [
  ["dot_cameras", "area"],
  ["nyc_311", "borough"],
  ["dohmh_inspections", "boro"],
];

function boroughRecordBounds(borough) {
  const wanted = borough.toUpperCase();
  const lons = [];
  const lats = [];
  for (const [key, field] of BOROUGH_SEARCH_FIELDS) {
    for (const record of searchRecordsFor(key)) {
      if (record.lat == null || record.lon == null) continue;
      if (typeof record[field] !== "string" || record[field].toUpperCase() !== wanted) continue;
      lons.push(record.lon);
      lats.push(record.lat);
    }
  }
  if (lons.length < 3) return null;
  // Trim the outer 1% each side, so one mis-geocoded row cannot stretch the frame.
  lons.sort((a, b) => a - b);
  lats.sort((a, b) => a - b);
  const cut = Math.floor(lons.length * 0.01);
  return [lons[cut], lats[cut], lons[lons.length - 1 - cut], lats[lats.length - 1 - cut]];
}

function searchBoroughResults(query) {
  if (typeof BOROUGHS === "undefined") return [];
  return BOROUGHS.filter((name) => name.toLowerCase().startsWith(query)).map((name) => ({
    kind: "borough",
    label: name,
    sublabel:
      selectedBorough === name
        ? "borough filter on · select to clear"
        : "filter cameras, 311 and restaurant grades to this borough",
    borough: name,
  }));
}

function selectBoroughResult(result) {
  const clearing = selectedBorough === result.borough;
  if (typeof setSelectedBorough === "function") setSelectedBorough(clearing ? "all" : result.borough);
  if (clearing) {
    announceSearch("Borough filter cleared");
    return;
  }
  const bounds = boroughRecordBounds(result.borough);
  if (map && bounds) {
    map.fitBounds(
      [
        [bounds[0], bounds[1]],
        [bounds[2], bounds[3]],
      ],
      { padding: 40, maxZoom: 13 }
    );
  }
  announceSearch(`Borough filter: ${result.borough}`);
}

function announceSearch(message) {
  const node = el("shortcut-status");
  if (node) node.textContent = message;
}

// Which feed each result kind's data comes from, for the freshness line on each result.
const SEARCH_KIND_FEED = {
  line: "subway_arrivals",
  subway: "subway_arrivals",
  citibike: "citibike",
  cameras: "dot_cameras",
  bus_route: "mta_bus",
};

/** "live · 12s ago" / "stale · last good 10:42 AM" for a result's feed, from the same
 * envelope the result was read from. */
function searchFreshness(kind) {
  if (kind === "neighborhood") {
    // Reference geometry (7-day TTL): say where it is from and when it was fetched.
    const body = searchNeighborhoods;
    if (!body || !body.fetched_at) return null;
    const age = typeof ageLabel === "function" ? ageLabel(body.fetched_at) : "";
    const status = body.status === "fresh" ? "live" : "stale";
    return { status, text: `NYC Planning NTA 2020 · fetched ${age === "now" ? "just now" : `${age} ago`}` };
  }
  const key = SEARCH_KIND_FEED[kind];
  const entry = key ? state.get(key) : null;
  const env = entry && entry.envelope;
  if (!env || !env.fetched_at) return null;
  const age = typeof ageLabel === "function" ? ageLabel(env.fetched_at) : "";
  if (env.status === "stale") {
    const clock = new Date(env.fetched_at).toLocaleTimeString([], {
      hour: "numeric",
      minute: "2-digit",
      timeZone: "America/New_York",
    });
    return { status: "stale", text: `Stale · last good ${clock}` };
  }
  return { status: "live", text: age === "now" ? "Live · just now" : `Live · ${age} ago` };
}

// Results stay grouped by kind (subway block, then Citi Bike, then cameras, then bus
// routes) exactly as before -- only the ordering *within* each kind changed, from
// alphabetical to nearest-first. A single distance-ranked merge across kinds (letting a
// very close camera outrank a farther subway station) was the other option, but the
// list already renders a per-row kind badge and groups by kind for a reason: each kind
// is a different sort of thing to jump to (a station vs. a dock vs. a camera vs. a
// route), and a user scanning for "the subway station near me named 14 St" would find a
// kind-interleaved list harder to scan than four short, internally-sorted groups. Kept
// the existing grouping and only made each group itself distance-aware.
function runSearch(rawQuery) {
  const query = searchNormalize(rawQuery);
  if (!query) return [];
  const origin = currentSearchOrigin();
  // Lines and boroughs lead: a short query like "a" or "7" is far more often a line
  // than the first station with that character in its name.
  return [
    ...searchLineResults(query),
    ...searchBoroughResults(query),
    ...searchNeighborhoodResults(query),
    ...searchSubwayResults(query, origin),
    ...searchCitibikeResults(query, origin),
    ...searchCameraResults(query, origin),
    ...searchBusRouteResults(query),
  ];
}

const SEARCH_KIND_LABELS = {
  line: "Line",
  borough: "Borough",
  neighborhood: "Neighborhood",
  subway: "Station",
  citibike: "Citi Bike",
  cameras: "Camera",
  bus_route: "Bus route",
};

function searchKindLabel(kind) {
  return SEARCH_KIND_LABELS[kind] || kind;
}

// Reflects `highlightedResultIndex` onto the DOM: this is the ARIA 1.2 "listbox
// autocomplete" pattern (index.html's #search-input carries role="combobox" +
// aria-controls="search-results" for exactly this) -- focus stays on the text input the
// whole time, and `aria-activedescendant` is how a screen reader is told which <li> is
// "current" instead. The matching item also gets a visible `.is-active` class (paired
// with the existing :hover/:focus-visible treatment in search.css) so sighted keyboard
// users get the same feedback. Called after every render and after every arrow-key move.
function syncHighlight() {
  const input = el("search-input");
  const items = document.querySelectorAll("#search-results .search-result[data-index]");
  items.forEach((item) => {
    const isActive = Number(item.dataset.index) === highlightedResultIndex;
    item.classList.toggle("is-active", isActive);
    item.setAttribute("aria-selected", isActive ? "true" : "false");
  });
  if (!input) return;
  if (highlightedResultIndex === -1) {
    input.removeAttribute("aria-activedescendant");
    return;
  }
  const activeItem = el(`search-result-${highlightedResultIndex}`);
  if (activeItem) {
    input.setAttribute("aria-activedescendant", activeItem.id);
    activeItem.scrollIntoView({ block: "nearest" });
  }
}

// A route bullet in the MTA's own colour, with whichever of dark or white text reads on it.
function searchBulletStyle(route) {
  const rgb = ROUTE_COLORS[route] || ROUTE_FALLBACK_COLOR;
  const ink = typeof contrastInk === "function" ? contrastInk(rgb) : [255, 255, 255];
  return `background:rgb(${rgb.join(",")});color:rgb(${ink.join(",")})`;
}

function setSearchExpanded(expanded) {
  const input = el("search-input");
  if (input) input.setAttribute("aria-expanded", expanded ? "true" : "false");
}

// Clamps rather than wraps: at either end of the list, repeating the same arrow key
// just stays put instead of jumping to the opposite end, which is easier to reason
// about while scanning a handful of grouped results than a carousel would be.
function moveHighlight(delta) {
  if (!currentSearchResults.length) return;
  const max = currentSearchResults.length - 1;
  highlightedResultIndex =
    highlightedResultIndex === -1
      ? (delta > 0 ? 0 : max)
      : Math.max(0, Math.min(max, highlightedResultIndex + delta));
  syncHighlight();
}

function renderSearchResults(results, query) {
  const list = el("search-results");
  if (!query) {
    list.hidden = true;
    list.innerHTML = "";
  } else if (!results.length) {
    list.hidden = false;
    list.innerHTML = `<li class="search-result-empty">No matches for "${escapeHtml(query)}"</li>`;
  } else {
    list.hidden = false;
    list.innerHTML = results
      .map((result, index) => {
        const fresh = searchFreshness(result.kind);
        const freshHtml = fresh
          ? `<span class="search-result-fresh" data-status="${fresh.status}">${statusGlyph(fresh.status)}${escapeHtml(fresh.text)}</span>`
          : "";
        const bullet =
          result.kind === "line" && typeof ROUTE_COLORS !== "undefined"
            ? `<span class="search-line-bullet" style="${searchBulletStyle(result.route)}" aria-hidden="true">${escapeHtml(result.route)}</span>`
            : "";
        return `
      <li class="search-result" id="search-result-${index}" role="option" data-index="${index}" tabindex="-1" aria-selected="false">
        <span class="search-result-kind" data-kind="${result.kind}">${searchKindLabel(result.kind)}</span>
        <span class="search-result-text">
          <span class="search-result-label">${bullet}${escapeHtml(result.label)}</span>
          <span class="search-result-sublabel">${escapeHtml(result.sublabel)}</span>
          ${freshHtml}
        </span>
      </li>`;
      })
      .join("");
  }
  setSearchExpanded(!list.hidden);
  syncHighlight();
}

// A bus-route search result implies the user wants to see that route on the map, and
// the mta_bus layer defaults to off (map-layers.js's FEEDS entry, same as dot_cameras
// and dohmh_inspections -- dense data, opt-in). Auto-enabling it here (rather than just
// documenting "check the Buses box first") is the same reasoning bikeLayer's own
// zoom-declutter already follows: don't make the user discover a second manual step to
// see the result of the thing they just asked for. Mirrors buildPanel()'s checkbox
// wiring (status-panel.js) so the sidebar checkbox itself reflects the change, not just
// the internal state.
function enableBusLayer() {
  const entry = state.get("mta_bus");
  if (!entry || entry.visible) return;
  entry.visible = true;
  const checkbox = el("toggle-mta_bus");
  if (checkbox) checkbox.checked = true;
  const row = el("layer-mta_bus");
  if (row) row.classList.add("is-on");
  // The checkbox was set without a change event, so tell the shareable URL (app.js).
  if (typeof writeUrlState === "function") writeUrlState();
}

// The write sites for the shared `highlightedBusRoute` (state.js): this one, mirroring
// alerts-banner.js's selectRoute() -- selecting the already-highlighted route clears it
// (second selection = revert), selecting a different one replaces it -- and
// clearBusRouteHighlight() below, behind the visible #bus-route-filter chip and Escape.
// No flyTo here: unlike the other three kinds, a bus route isn't one point, so the map
// stays put and busLayer() (map-layers.js) re-renders in place to bring that route's
// vehicles forward.
function selectBusRouteResult(result) {
  highlightedBusRoute = highlightedBusRoute === result.route ? null : result.route;
  enableBusLayer();
  syncBusRouteFilterIndicator();
  if (typeof renderLayers === "function") renderLayers();
}

// Clears the bus-route highlight and re-renders the bus layer at its default styling.
// Returns whether there was anything to clear, so keyboard callers know whether they
// consumed the key.
function clearBusRouteHighlight() {
  if (!highlightedBusRoute) return false;
  highlightedBusRoute = null;
  syncBusRouteFilterIndicator();
  if (typeof renderLayers === "function") renderLayers();
  return true;
}

// The visible half of highlightedBusRoute: without it, dimmed buses are a filter the user
// cannot see the cause of or undo. Shows "Bus route <label>" with a clear (x) control
// while a route is highlighted, hidden otherwise. Called from every write site above.
function syncBusRouteFilterIndicator() {
  const chip = el("bus-route-filter");
  const label = el("bus-route-filter-label");
  if (!chip || !label) return;
  if (!highlightedBusRoute) {
    chip.hidden = true;
    label.textContent = "";
    return;
  }
  label.textContent = highlightedBusRoute;
  chip.hidden = false;
}

// Escape clears the bus-route highlight, but only when nothing nearer the user claims the
// key first: the shortcuts overlay and the detail panel (both closed by app.js's own
// Escape handling), and a search box that still has text or open results (search.js's
// input handler clears that). Registered in the capture phase so it sees the panel and
// overlay state *before* app.js's bubble-phase handler closes either of them, and so
// one press dismisses at most one thing, topmost first.
function handleBusRouteEscape(ev) {
  if (ev.key !== "Escape" || ev.defaultPrevented || !highlightedBusRoute) return;
  const overlay = el("shortcuts-overlay");
  if (overlay && !overlay.hidden) return;
  const panel = el("detail-panel");
  if (panel && !panel.hidden && panel.classList.contains("is-open")) return;
  const input = el("search-input");
  const results = el("search-results");
  if (ev.target === input && (input.value || (results && !results.hidden))) return;
  if (clearBusRouteHighlight()) ev.preventDefault();
}

// Same handoff handleMapClick (detail-panel.js) already uses for a clicked marker: look
// the record's kind up in the shared DETAIL_BUILDERS table rather than building a
// bespoke subway/citibike/camera detail view just for search results.
function selectSearchResult(result) {
  // On a phone the result is on the map, behind the sheet: drop the sheet to peek
  // (layout.js; a no-op on desktop and when layout.js is absent).
  if (typeof setSheetSnap === "function") setSheetSnap("peek");
  if (result.kind === "bus_route") {
    selectBusRouteResult(result);
    clearSearch();
    return;
  }
  if (result.kind === "line") {
    selectLineResult(result);
    clearSearch();
    return;
  }
  if (result.kind === "borough") {
    selectBoroughResult(result);
    clearSearch();
    return;
  }
  if (result.kind === "neighborhood") {
    selectNeighborhoodResult(result);
    clearSearch();
    return;
  }
  // clearSearch() below tears down the clicked <li> immediately, so it can't survive as
  // the detail panel's focus-restoration target (detail-panel.js's panelTriggerElement)
  // for as long as the panel stays open. Supply the search input itself as a fallback --
  // the one enduring, still-focusable control this whole interaction started from -- via
  // the same shared-global handoff highlightedBusRoute already establishes for search ->
  // map communication.
  panelFocusFallback = el("search-input");
  const builder = DETAIL_BUILDERS[result.kind];
  if (builder) builder(result.record);
  // After the drawer opens: it sets the camera padding (app.js's padMapForDrawer), so
  // this flight lands the result in the visible part of the map, not under the drawer.
  if (map) {
    map.flyTo({ center: [result.lon, result.lat], zoom: SEARCH_FLYTO_ZOOM });
  }
  clearSearch();
}

function clearSearch() {
  const input = el("search-input");
  if (input) input.value = "";
  dismissSearchResults();
}

// Hides the dropdown AND disarms it: the results array, the keyboard highlight and any
// pending debounced search all go, so a later Enter can never select a row the user can
// no longer see (and a debounce that was already queued when they clicked away cannot
// pop the list back open behind their back). The typed text stays in the box; focusing
// it again re-runs the search and shows fresh results (see initSearch's focus handler).
function dismissSearchResults() {
  if (searchDebounceTimer) {
    clearTimeout(searchDebounceTimer);
    searchDebounceTimer = null;
  }
  currentSearchResults = [];
  highlightedResultIndex = -1;
  renderSearchResults([], "");
}

// Whether the dropdown is actually showing selectable results right now. Enter acts
// only when this is true.
function searchResultsVisible() {
  const list = el("search-results");
  return Boolean(list) && !list.hidden && currentSearchResults.length > 0;
}

function runAndRenderSearch(rawQuery) {
  currentSearchResults = runSearch(rawQuery);
  // A fresh set of results has no highlight yet -- always start from "nothing
  // selected" rather than carrying an index over from the previous query, which
  // could silently point at an unrelated row (or past the end of a shorter list).
  highlightedResultIndex = -1;
  renderSearchResults(currentSearchResults, searchNormalize(rawQuery));
}

function handleSearchInput(ev) {
  const rawQuery = ev.target.value;
  if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
  searchDebounceTimer = setTimeout(() => {
    searchDebounceTimer = null;
    runAndRenderSearch(rawQuery);
  }, SEARCH_DEBOUNCE_MS);
}

function handleSearchResultClick(ev) {
  const item = ev.target.closest(".search-result");
  if (!item) return;
  const result = currentSearchResults[Number(item.dataset.index)];
  if (result) selectSearchResult(result);
}

function initSearch() {
  const input = el("search-input");
  const results = el("search-results");
  if (!input || !results) return; // markup not present; nothing to wire up
  input.addEventListener("input", handleSearchInput);
  // ArrowUp/ArrowDown/Enter: the keyboard half of the results list. Before this, the
  // dropdown's <li role="option"> items were reachable by mouse only -- they carry
  // tabindex="-1" on purpose (see renderSearchResults), so Tab skips straight over
  // them into whatever's rendered next in #panel, and there was no other way to pick
  // a result without a pointer. This keeps focus on the input itself (the standard
  // ARIA combobox-with-listbox-autocomplete pattern -- see syncHighlight) rather than
  // moving real DOM focus onto an <li>.
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      clearSearch();
      return;
    }
    if (ev.key === "ArrowDown") {
      if (!searchResultsVisible()) return;
      ev.preventDefault(); // don't let the caret jump to the end of the input's text
      moveHighlight(1);
      return;
    }
    if (ev.key === "ArrowUp") {
      if (!searchResultsVisible()) return;
      ev.preventDefault();
      moveHighlight(-1);
      return;
    }
    if (ev.key === "Enter") {
      // Only a result the user can see: after a click-away the list is hidden and
      // disarmed, and Enter must not open whatever used to be first in it.
      if (!searchResultsVisible()) return;
      ev.preventDefault(); // no surrounding <form> to submit, but stay explicit
      const index = highlightedResultIndex === -1 ? 0 : highlightedResultIndex;
      selectSearchResult(currentSearchResults[index]);
    }
  });
  results.addEventListener("click", handleSearchResultClick);
  // Clicking anywhere outside the search box dismisses an open results list, the same
  // "click away closes it" convention the detail panel's own Escape handling implies.
  // Dismissing disarms too (dismissSearchResults), not just hides.
  document.addEventListener("click", (ev) => {
    if (ev.target === input || results.contains(ev.target)) return;
    dismissSearchResults();
  });
  // Keyboard click-away: Tab/Shift+Tab out of the search box (input + list). Watched on
  // the wrapper so focus moving between the input and a result <li> (tabindex="-1",
  // focusable by mouse, focused on mousedown before its click lands) never counts.
  // relatedTarget is where focus is going; a null one (a click on something
  // unfocusable, e.g. the map canvas) is left to the click handler above.
  const box = input.closest(".search-box") || input.parentElement;
  box.addEventListener("focusout", (ev) => {
    const next = ev.relatedTarget;
    if (next && !box.contains(next)) dismissSearchResults();
  });
  // Coming back to a box that still holds text re-runs the search over current data
  // and shows the results again, so a dismissed list is one click/Tab away, never armed
  // while invisible.
  input.addEventListener("focus", () => {
    loadSearchNeighborhoods();
    if (searchNormalize(input.value) && results.hidden) runAndRenderSearch(input.value);
  });
  const clearButton = el("bus-route-filter-clear");
  if (clearButton) clearButton.addEventListener("click", () => clearBusRouteHighlight());
  document.addEventListener("keydown", handleBusRouteEscape, true);
  syncBusRouteFilterIndicator();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initSearch);
} else {
  initSearch();
}
