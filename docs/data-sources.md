# Data sources

Every upstream nyc-live reads, with its auth, rate limit, terms, and observed cadence.

How to read this page:

* **Measured** means an agent recorded it from live responses, with the date given.
* **Unverified** means nobody has yet read the terms or license text from the publisher. Do not cite these as settled. The Phase 8 truth pass (2026-12-17) could read the NWS terms page and re-probe two stale datasets from a shell, but not the NYC Open Data terms page (HTTP 403).
* Fixture provenance (exact curl commands, trim scripts, hashes) lives in each `tests/fixtures/<area>/RECORD.md`.

All requests send the configured `NYC_LIVE_USER_AGENT`. Every adapter goes through `nyc_live.http.get_with_retry`, which retries 5xx and 429 with backoff and treats a 404 as fatal.

## Status at a glance

| Feed (`FeedName`) | Upstream | Key | Terms status |
|---|---|---|---|
| `mta_subway`, `mta_subway_alerts`, `mta_subway_stops`, `mta_subway_shapes` | MTA GTFS-rt | none | MTA terms (quoted below) |
| `mta_elevator_outages` | MTA NYCT E&E JSON | none | MTA terms |
| `mta_bus` | MTA Bus Time SIRI | `MTA_BUS_TIME_API_KEY` | MTA terms |
| `lirr`, `metro_north`, `commuter_rail_alerts` | MTA GTFS-rt + static GTFS | none | MTA terms |
| `nyc_ferry` | NYC Ferry (Connexionz) GTFS-rt + static | none | NYC Ferry Developer Terms; see the open question on `/vehicleposition` |
| `citibike` | Lyft GBFS | none | not re-checked this phase |
| `dot_cameras` | NYC DOT webcams | none | not re-checked this phase |
| `ny511_cameras`, `ny511_events` | 511NY | `NY511_API_KEY` (by request) | 511NY developer agreement |
| `nyc_311`, `dohmh_inspections`, `collisions`, `permitted_events`, `street_closures`, `boundaries` | NYC Open Data (Socrata) | optional `SOCRATA_APP_TOKEN` | **unverified** |
| `weather` | api.weather.gov | none (User-Agent required) | NWS use policy quoted below (read 2026-12-17) |
| `air_quality` | Open-Meteo air quality | none | not re-checked this phase |

## MTA (subway, bus, elevators, LIRR, Metro-North)

The terms at https://www.mta.info/developers/terms-and-conditions (updated Mar 13, 2024; read 2026-12-17) apply to every MTA feed:

* Free of charge. You may host and redistribute the data from your own server, but must not point users straight at MTA servers.
* If data lags by more than 1 minute, you must say it "may not be real time". `Envelope.upstream_generated_at` carries what tools and the UI need to show this. Commuter-rail alert headers are routinely hours old.
* The data is provided "as is". Do not state or imply that it is accurate, complete or timely.
* "You will not modify or delete any of the data. You may, however, create an app that uses some but not all of the data." Dropping non-NYC trips counts as using some of the data.
* No rate limit is published.

### Subway GTFS-rt, alerts, static GTFS

* Realtime base: `https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds`, one path per line group, plus `camsys%2Fsubway-alerts`.
* Static: `https://rrgtfsfeeds.s3.amazonaws.com/gtfs_subway.zip`.
* Keyless. Returned data in `just smoke` on 2026-12-17 (`mta_subway` 894 trips, `mta_subway_alerts` 204, `mta_subway_stops` 1488, `mta_subway_shapes` 261).

### Elevator and escalator outages

* NYCT E&E JSON under the same MTA developer program.
* Measured 2026-12-17: EL787 and EL788 at New Dorp (SIR) publish an empty `trainno`, so `routes=[]` for them is honest. The live test allows up to 10 % route-less rows.

### MTA Bus Time (SIRI)

* `https://bustime.mta.info/api/siri`, key in `MTA_BUS_TIME_API_KEY` (free, from https://register.developer.obanyc.com/).
* Without the key, the adapter reports `not_configured`.

### LIRR GTFS-rt (measured 2026-12-17 19:16–19:29 UTC, six polls 20 s apart)

* URL: `…/mtagtfsfeeds/lirr%2Fgtfs-lirr`.
* Response: 200, `application/octet-stream`, 74.3–74.9 KB, 210–440 ms.
* About 141 trip updates and 62 vehicles, joined on trip_id.
* The header advanced on every poll; header lag 1–2 s.
* Per-stop delay was published on 1476 of 1525 stop updates.
* 55 stops were `NO_DATA`; they show as all-None times.

### Metro-North GTFS-rt (same window)

* URL: `…/mtagtfsfeeds/mnr%2Fgtfs-mnr`.
* Response: 200, `application/x-protobuf`, 175–179 KB, 66–150 ms.
* Header lag 2–13 s. `gtfs_realtime_version` is "1" (LIRR sends "2.0").
* 304 entities, each carrying both a trip update and a vehicle:
  * The vehicle's `trip.trip_id` is the train number, not the trip update's trip_id. The adapter pairs them within each entity.
  * Realtime trip_ids are not in static `trips.txt` (0 of 304). Headsign comes from matching the train number to static `trip_short_name` on the same route, which matched 302 of 304.
  * 36 of 304 vehicles carried real coordinates; the rest have position None.
* Stop updates carry MTA extension field 1005, which appears to hold the track and a status string. It is **not decoded**, so `track` is None (see the open questions).

### LIRR and Metro-North alerts

* LIRR: `…/mtagtfsfeeds/camsys%2Flirr-alerts`. 7.25 KB, 8 alerts. The header stayed at 14:40:38 UTC all session (4.6–4.8 h old).
* Metro-North: `…/mtagtfsfeeds/camsys%2Fmnr-alerts`. 13.4 KB, 13 alerts. The header was 2.1 h old, then refreshed to 9–11 min old.
* Merged into `commuter_rail_alerts`:
  * If one agency has a transient failure, the other agency's alerts are still served, with `source_url` naming only the feed that was served.
  * A 404 on either feed stays fatal.

### LIRR and Metro-North static GTFS

| Feed | URL | Size | Last-Modified | Content |
|---|---|---|---|---|
| LIRR | `https://rrgtfsfeeds.s3.amazonaws.com/gtfslirr.zip` | 1,723,833 B | 2026-12-16 17:01:54 GMT (`feed_version` GO203_26) | 127 stops (55 in the NYC bbox), 13 routes, 1748 trips |
| Metro-North | `https://rrgtfsfeeds.s3.amazonaws.com/gtfsmnr.zip` | 2,914,039 B | 2026-12-17 13:35:29 GMT | 114 stops (29 in the NYC bbox), 6 routes, 23,054 trips |

Both are cached for 24 h and parsed off the event loop.

## NYC Ferry (Connexionz)

* Terms: the NYC Ferry Developer Terms at https://www.ferry.nyc/developer-tools/ grant "non-exclusive, non-transferable, non-assignable, revocable rights to use the provided Developer Tools", subject to https://www.ferry.nyc/legal/. No rate limit is published.
* Realtime: `https://nycferry.connexionz.net/rtt/public/utility/gtfsrealtime.aspx/tripupdate` and `…/vehicleposition`.
  * 200, `application/x-protobuf`. Trip updates are 1.3–1.7 KB (200–450 ms); vehicles about 0.9 KB.
  * `Cache-Control: public`, `Expires` = Date + 2 s. Header lag 1–5 s, advancing about every 20 s.
  * Measured: 24 trip updates (empty route_id, no delay) and 18 vehicles, 5 of them with no trip_id. Trips without a trip_id are dropped and counted.
  * **`/vehicleposition` is not listed on the developer page.** Only `gtfs.zip`, `/alert` and `/tripupdate` are. See the open questions.
* Static: `https://nycferry.connexionz.net/rtt/public/resource/gtfs.zip` (the developer page lists the `http://` form).
  * 84,566 B, `feed_version` 20261217, valid 2026-11-27 to 2027-12-31.
  * 50 stops, all in NYC; 7 routes (AS, ER, RES, RS, RWS, SB, SG); 1616 trips.
  * There is no scheduled service for several hours after midnight. In that window an empty realtime feed is a valid empty snapshot; at any other time it is an error.

## 511NY (cameras, events)

* Developer page: https://511ny.org/help/24.
* Access is through the Data Feed Request Form, which NYSDOT reviews weekly. It is free.
* Obligations: credit "powered by 511NY" and show the last-updated time.
* The legacy API (`https://511ny.org/api/getevents`) has returned the new SPA's HTML since the replatform (around 2026-12-09). The adapter rejects non-feed bodies.
* The Terms of Use forbid automated extraction outside the agreement, so the new site's backend is **not** used.
* Both feeds stay `not_configured` until `NY511_API_KEY` is set.
* The feed URL and its documentation come with NYSDOT's approval; they are not published. Set
  `NYC_LIVE_NY511_EVENTS_URL` to the approved events URL alongside the key. Until both are
  right, the adapter names the problem instead of a bare decode error: an HTML page (the
  retired legacy path), an empty body, XML, or a non-JSON body, each with the HTTP status,
  content type and size (never the key). Checked 2026-12-18: the Developers page still lists
  "Traffic events (JSON)" behind the request form, and every legacy path serves the web app.

## NYC Open Data (Socrata)

These notes apply to every Socrata dataset below.

* Base `https://data.cityofnewyork.us/resource/<id>.json`.
* Auth: none required. `SOCRATA_APP_TOKEN` is sent as `X-App-Token` when it is set.
* Rate limits, quoted from https://dev.socrata.com/docs/app-tokens.html (retrieved 2026-12-17):
  * Without a token, requests "come from a shared pool via IP address" and may be throttled.
  * With a token: "Currently we do not throttle API requests that are using an application token, unless those requests are determined to be abusive or malicious."
  * Throttling is documented as a 429.
  * Measured: anonymous bursts of about 5 queries in a few seconds got **HTTP 503 `service-unavailable`**, not 429. `get_with_retry` retries it. **Set `SOCRATA_APP_TOKEN` in production.**
* **Terms and license: unverified.**
  * The `license` field in `/api/views/<id>.json` is null for all of these datasets.
  * The NYC Open Data terms page (https://opendata.cityofnewyork.us/overview/#termsofuse) returned 403 to the sandbox.
  * https://www.nyc.gov/main/terms-of-use loads, but those are the general site terms, not dataset licensing.
  * Re-checked 2026-12-17 from a shell: `https://opendata.cityofnewyork.us/overview/` redirects to an `nyc.gov/opendata` page that still returns HTTP 403 here. The terms remain **unverified**; read them from a browser before relying on or redistributing this data.

| Dataset | ID | Publisher | Observed cadence and lag | TTL |
|---|---|---|---|---|
| 311 Service Requests | `erm2-nwe9` | 311 | Publish lag about 35 h, measured live; exposed as `upstream_generated_at` | see `DEFAULT_TTL` |
| DOHMH Restaurant Inspections | `43nn-pn8j` | DOHMH | Probed 2026-12-17: `rowsUpdatedAt` 2026-12-16 23:06 UTC, newest `inspection_date` 2026-12-15 | see `DEFAULT_TTL` |
| Motor Vehicle Collisions – Crashes | `h9gi-nx95` | NYPD | Newest `crash_date` was 3 days old on 2026-12-17 (about 63 h); daily batches of 200–275 | 1 h |
| Permitted Event Information | `tvpp-9vvx` | CECM | Forward-dated (5,412 future rows); no coordinates | 1 h |
| Street Closures by Block | `i6b5-j7bu` | NYC DOT | `rowsUpdatedAt` 2026-12-15; "every few days" is unverified | 6 h |
| Borough Boundaries | `gthc-hcne` | DCP | "Update Frequency: Quarterly"; last updated 2026-11-02 | 7 d |
| 2020 NTAs | `9nt8-h7nd` | DCP | Quarterly; last updated 2026-11-02 | 7 d |

Quirks downstream code must respect, all measured on 2026-12-17:

* **Collisions**
  * The column names are inconsistent: `vehicle_type_code1` and `2`, but `vehicle_type_code_3`, `_4` and `_5`.
  * The placeholder "Unspecified" stopped appearing after April 2025; "Does Not Apply" replaced it. Both are dropped.
  * A 0,0 coordinate is a placeholder. The crash is kept with lat/lon None.
  * If the newest crash is more than 21 days old, the fetch raises an error instead of serving a stale week as current.
* **Permitted events**
  * **`event_id` is not unique**: 710 distinct ids across 1,309 rows, because recurring permits publish one row per occurrence.
  * Key events on `(event_id, starts_at)`, both in `city_events_log.item_id` and in tools.
* **Street closures**
  * `uniqueid` repeats: 89 rows are byte-identical duplicates, and they are collapsed.
  * Paging orders on Socrata's own `:id`.
* **Boundaries**
  * The payloads are large: 3.2 MB and 4.5 MB uncompressed. The adapter checks there are exactly 5 boroughs and 150–400 NTAs.
  * For 2 of the 262 NTAs (BK1891 and BK1893), the area centroid falls outside the shape, so the label point falls back to the middle of the widest chord.

## Weather (api.weather.gov)

* `/points/{lat},{lon}` returns grid links. Central Park is OKX/34,45. `forecastHourly` was added in Phase 2.
* Auth: none, but https://www.weather.gov/documentation/services-web-api requires a User-Agent.
* Rate limit, quoted from that page: "The rate limit is not public information, but allows a generous amount for typical use." Throttled requests can be retried "typically within 5 seconds".
* **License:** the NWS page https://www.weather.gov/disclaimer (read 2026-12-17) says: "The information on National Weather Service (NWS) Web pages are in the public domain, unless specifically noted otherwise, and may be used without charge for any lawful purpose so long as you do not: 1) claim it is your own (e.g., by claiming copyright for NWS information -- see below), 2) use it in a manner that implies an endorsement or affiliation with NOAA/NWS, or 3) modify its content and then present it as official government material." That page covers NWS web pages; whether it extends to `api.weather.gov` responses is an inference, not a quote.
* Hourly forecast: regenerated roughly hourly (`cache-control: max-age=1080, s-maxage=3600`). It has 156 periods, about 162 KB; the adapter keeps the next 24.
  * NWS still serves periods that have already ended, so the adapter skips them.
* Station selection:
  * The nearest station inside the NYC bbox wins. KEWR is inside the bbox.
  * A transient empty `features: []` list is retried twice.

## Removed or rejected sources

| Source | Why |
|---|---|
| DOT traffic speeds `i4gi-tjb9` | No rows after 2026-12-11; stale. Re-probed 2026-12-17: `max(data_as_of)` is still 2026-12-11T13:13:17, `rowsUpdatedAt` 2026-12-11 |
| Film permits `tg4x-b46p` | Stale. Re-probed 2026-12-17: `max(enteredon)` is 2026-09-17T15:03:15 (the earlier note said 2026-09-14), about three months old, although `rowsUpdatedAt` was refreshed on 2026-12-17 |
| 511NY new-site backend | Terms of Use forbid automated extraction outside the developer agreement |

## Open questions (for the user)

1. **NYC Ferry `/vehicleposition`:** it is served publicly but not listed on the developer page. Without it, ferry trips have no positions. It is in use for now, flagged here, and needs a decision before release.
2. **MTA extension field 1005** (track and status text on LIRR and Metro-North): decoding it needs either the MTA `.proto` or approval to read an undocumented field.
3. **NYC Open Data terms:** still unread (HTTP 403 to a shell on 2026-12-17); read from a browser and quote here. The NWS use policy is now quoted above.
