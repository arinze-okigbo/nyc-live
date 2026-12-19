# Recording the civic fixtures

These fixtures are trimmed copies of real upstream responses. Some were
recorded from a build sandbox that had no network access to
data.cityofnewyork.us or api.weather.gov -- if that's true for you too,
record them on a machine with network access instead. api.weather.gov in
particular has since been confirmed reachable from at least one sandbox
(2026-09-09); try it directly before assuming it's blocked.
Never hand-edit or invent a fixture; re-run the commands instead.

Run from the repo root. `jq` is required. Every request sends the same
User-Agent the app uses (weather.gov rejects requests without one).

```bash
UA='nyc-live/0.1 (https://github.com/arinze-okigbo/nyc-live)'
OUT=tests/fixtures/civic
```

## 311 service requests (`erm2-nwe9`) -> `nyc311_page.json`

Nyc311Adapter queries by recency alone -- `$order` + `$limit`, no `$where`
time window -- because erm2-nwe9 publishes in daily batches and has been
observed live lagging the wall clock by 37.6h+ (2026-09-09); a fixed 24h
`$where` cutoff returns zero rows whenever lag exceeds it. See
`NYC_311_STALENESS_CEILING` in `socrata.py`.

```bash
curl -sS -A "$UA" -G "https://data.cityofnewyork.us/resource/erm2-nwe9.json" \
  ${SOCRATA_APP_TOKEN:+-H "X-App-Token: $SOCRATA_APP_TOKEN"} \
  --data-urlencode "\$select=unique_key,created_date,closed_date,agency,complaint_type,descriptor,status,borough,incident_zip,incident_address,location_type,latitude,longitude" \
  --data-urlencode "\$order=created_date DESC, unique_key DESC" \
  --data-urlencode "\$limit=20" \
  | jq '.' > "$OUT/nyc311_page.json"
jq 'length' "$OUT/nyc311_page.json"   # expect 20
```

## DOHMH restaurant inspections (`43nn-pn8j`) -> `inspections_page.json`

43nn-pn8j publishes one row per violation per inspection visit, so the recorded
page is deliberately long enough (40 rows) to contain several restaurants with
multiple rows: that duplication is exactly what
`InspectionsAdapter.post_process` collapses, and the replay tests assert on it.
`$select` and `$order` mirror the adapter's own query so the fixture is the real
response the adapter sees.

```bash
SELECT='camis,dba,boro,building,street,zipcode,cuisine_description,inspection_date,action,violation_code,violation_description,critical_flag,score,grade,grade_date,inspection_type,latitude,longitude'
SINCE=$(TZ=America/New_York date -d '90 days ago' +%Y-%m-%dT%H:%M:%S)   # GNU date
# macOS: SINCE=$(TZ=America/New_York date -v-90d +%Y-%m-%dT%H:%M:%S)
curl -sS -A "$UA" -G "https://data.cityofnewyork.us/resource/43nn-pn8j.json" \
  ${SOCRATA_APP_TOKEN:+-H "X-App-Token: $SOCRATA_APP_TOKEN"} \
  --data-urlencode "\$select=$SELECT" \
  --data-urlencode "\$where=inspection_date >= '$SINCE' AND latitude IS NOT NULL AND longitude IS NOT NULL" \
  --data-urlencode "\$order=inspection_date DESC, camis, violation_code" \
  --data-urlencode "\$limit=40" \
  | jq '.' > "$OUT/inspections_page.json"
jq 'length' "$OUT/inspections_page.json"                        # expect 40
jq '[.[].camis] | unique | length' "$OUT/inspections_page.json" # fewer than 40; was 12
```

## One restaurant, one day, two inspections -> `inspections_same_day_graded_and_admin.json`

The hard case for deduplication, recorded whole (4 rows). On 2026-08-17 camis
50188367 (EAST LIGHT COFFEE) had a Pre-permit (Operational) inspection that
cited nothing -- grade A, score 0, `violation_code` null -- *and* an
Administrative Miscellaneous inspection with three violations. Same `camis`,
same `inspection_date`, so only `inspection_rank`'s score/grade preference
keeps the graded row; a code-ordered tie-break would report the restaurant as
ungraded with no score. Re-record with any camis/date pair that still has this
shape if this one ages out of the dataset's public window.

```bash
curl -sS -A "$UA" -G "https://data.cityofnewyork.us/resource/43nn-pn8j.json" \
  ${SOCRATA_APP_TOKEN:+-H "X-App-Token: $SOCRATA_APP_TOKEN"} \
  --data-urlencode "\$select=$SELECT" \
  --data-urlencode "\$where=camis = '50188367' AND inspection_date = '2026-08-17T00:00:00' AND latitude IS NOT NULL AND longitude IS NOT NULL" \
  --data-urlencode "\$order=inspection_date DESC, camis, violation_code" \
  --data-urlencode "\$limit=20" \
  | jq '.' > "$OUT/inspections_same_day_graded_and_admin.json"
jq 'length' "$OUT/inspections_same_day_graded_and_admin.json"   # expect 4
```

## weather.gov, Central Park chain

Four files, recorded in order because each step's URL comes from the previous
response (the adapter never assumes station ids).

```bash
# 1. points -> weather_points_central_park.json (keep whole; it is small)
curl -sS -A "$UA" -H 'Accept: application/geo+json' \
  "https://api.weather.gov/points/40.7789,-73.9692" \
  | jq '.' > "$OUT/weather_points_central_park.json"

# 2. observation stations -> weather_stations_central_park.json (trim to first 3 features)
STATIONS=$(jq -r '.properties.observationStations' "$OUT/weather_points_central_park.json")
curl -sS -A "$UA" -H 'Accept: application/geo+json' "$STATIONS" \
  | jq '.features |= .[:3] | .observationStations |= .[:3]' \
  > "$OUT/weather_stations_central_park.json"

# 3. latest observation for the first station -> weather_observation_latest.json (keep whole)
STATION=$(jq -r '.features[0].properties.stationIdentifier' "$OUT/weather_stations_central_park.json")
echo "first station: $STATION"   # expected KNYC, but the fixture is whatever /points returns
curl -sS -A "$UA" -H 'Accept: application/geo+json' \
  "https://api.weather.gov/stations/$STATION/observations/latest" \
  | jq '.' > "$OUT/weather_observation_latest.json"

# 4. forecast -> weather_forecast.json (trim to first 4 periods)
FORECAST=$(jq -r '.properties.forecast' "$OUT/weather_points_central_park.json")
curl -sS -A "$UA" -H 'Accept: application/geo+json' "$FORECAST" \
  | jq '.properties.periods |= .[:4]' > "$OUT/weather_forecast.json"
```

## weather.gov active alerts -> `weather_alerts_central_park.json`, `weather_alerts_jfk.json`

`GET /alerts/active?point={lat},{lon}` for each `WeatherAdapter` location. An
empty `features` array (no advisory/warning right now) is the normal, common
case -- it is kept as its own fixture, not treated as something to avoid
recording. `weather_alerts_jfk.json` happened to have one real active alert
(a Rip Current Statement) when recorded on 2026-09-09; kept whole since it is
only one feature.

```bash
curl -sS -A "$UA" -H 'Accept: application/geo+json' \
  "https://api.weather.gov/alerts/active?point=40.7789,-73.9692" \
  | jq '.' > "$OUT/weather_alerts_central_park.json"

curl -sS -A "$UA" -H 'Accept: application/geo+json' \
  "https://api.weather.gov/alerts/active?point=40.6413,-73.7781" \
  | jq '.' > "$OUT/weather_alerts_jfk.json"
```

## Verify

```bash
uv run pytest tests/feeds/test_civic_311.py tests/feeds/test_civic_inspections.py tests/feeds/test_civic_weather.py -k replay -v
```

Every `test_replay_*` should now pass instead of skipping.

## weather.gov station selection (recorded 2026-12-17)

Fixtures for `select_station` (nearest in-NYC-bbox station to the lookup point,
not blindly `features[0]`) and for the retry on a transient empty station list.
Recorded with a generic User-Agent; any descriptive UA works.

Context measured that day: `/gridpoints/OKX/34,45/stations` (the gridpoint for
both 40.7789,-73.9692 and 40.7829,-73.9654) listed KNYC, KLGA, KTEB, KEWR, KJFK
on every one of ~20 requests -- KEWR-first was **not** reproduced for Central
Park. KEWR-first is real for Staten Island gridpoints, so that list is used to
exercise the ordering. Note KEWR (40.6825,-74.16944) is inside `NYC_BBOX`.

```bash
UA='nyc-live-fixture-recorder/0.1 (open-source NYC data client)'
OUT=tests/fixtures/civic
H='Accept: application/geo+json'

# KEWR listed first (Staten Island, OKX/29,34), trimmed to 5 features
curl -sS -A "$UA" -H "$H" "https://api.weather.gov/gridpoints/OKX/29,34/stations" \
  | jq '.features |= .[:5] | .observationStations |= .[:5]' \
  > "$OUT/weather_stations_staten_island_kewr_first.json"   # KEWR,KNYC,KLGA,KMMU,KJFK

# KHPN (outside the bbox) listed first (Westchester, OKX/38,56; from /points/40.9900,-73.8000)
curl -sS -A "$UA" -H "$H" "https://api.weather.gov/gridpoints/OKX/38,56/stations" \
  | jq '.features |= .[:5] | .observationStations |= .[:5]' \
  > "$OUT/weather_stations_westchester_khpn_first.json"     # KHPN,KLGA,KTEB,KNYC,KJFK

# Rockaway chain (lookup point 40.6000,-73.7500 -> OKX/43,38)
curl -sS -A "$UA" -H "$H" "https://api.weather.gov/points/40.6000,-73.7500" \
  | jq '.' > "$OUT/weather_points_rockaway.json"
curl -sS -A "$UA" -H "$H" "https://api.weather.gov/gridpoints/OKX/43,38/stations" \
  | jq '.features |= .[:5] | .observationStations |= .[:5]' \
  > "$OUT/weather_stations_rockaway.json"                   # KJFK,KLGA,KNYC,KFRG,KEWR
curl -sS -A "$UA" -H "$H" "https://api.weather.gov/stations/KJFK/observations/latest" \
  | jq '.' > "$OUT/weather_observation_kjfk_latest.json"
curl -sS -A "$UA" -H "$H" "https://api.weather.gov/gridpoints/OKX/43,38/forecast" \
  | jq '.properties.periods |= .[:4]' > "$OUT/weather_forecast_rockaway.json"
curl -sS -A "$UA" -H "$H" "https://api.weather.gov/alerts/active?point=40.6000,-73.7500" \
  | jq '.' > "$OUT/weather_alerts_rockaway.json"            # features: [] at record time
```

### `weather_stations_rockaway_empty.json` (transient; cannot be re-recorded on demand)

A real `200 application/geo+json` from
`https://api.weather.gov/gridpoints/OKX/43,38/stations` at
`date: Thu, 17 Dec 2026 18:51:27 GMT` (`x-server-id: vm-bldr-api-ops-app3.ncep.noaa.gov`,
`cache-control: public, max-age=795, s-maxage=86400`) with `features: []` and
`observationStations: []`. Kept whole (1151 bytes). The requests before and after it
returned 40 stations. It was caught by polling four gridpoints once a second, 15 rounds
(60 requests, 1 empty); an earlier ad-hoc probe of the same URL also came back empty.
To capture a fresh one, poll and keep any body whose feature count is 0:

```bash
for i in $(seq 1 15); do
  curl -sS -A "$UA" -H "$H" "https://api.weather.gov/gridpoints/OKX/43,38/stations" -o /tmp/s.json
  [ "$(jq '.features|length' /tmp/s.json)" = 0 ] && jq '.' /tmp/s.json > "$OUT/weather_stations_rockaway_empty.json" && break
  sleep 1
done
```

## weather.gov hourly forecast (recorded 2026-12-17) -> `weather_hourly_*.json`

The `forecastHourly` URL from the `/points` responses already recorded above
(`weather_points_central_park.json` -> OKX/34,45, `weather_points_rockaway.json` ->
OKX/43,38). Each full response has 156 one-hour periods (~162 KB); trimmed to the first
30 by dropping whole periods (no values edited). Served at `date: Thu, 17 Dec 2026
19:18:04 GMT` (Central Park; `generatedAt 2026-12-17T18:36:04+00:00`,
`cache-control: public, max-age=1080, s-maxage=3600`) and `19:18:05 GMT` (Rockaway).
In both, period 1 is 13:00-14:00 -05:00, i.e. it had **already ended** when NWS served
it -- the real "ended period" case `test_civic_weather_hourly.py` replays.

```bash
UA='nyc-live-fixture-recorder/0.1 (open-source NYC data client)'
OUT=tests/fixtures/civic
H='Accept: application/geo+json'
curl -sS -A "$UA" -H "$H" "https://api.weather.gov/gridpoints/OKX/34,45/forecast/hourly" \
  | jq '.properties.periods |= .[:30]' > "$OUT/weather_hourly_central_park.json"
curl -sS -A "$UA" -H "$H" "https://api.weather.gov/gridpoints/OKX/43,38/forecast/hourly" \
  | jq '.properties.periods |= .[:30]' > "$OUT/weather_hourly_rockaway.json"
```

## Borough and NTA boundaries (recorded 2026-12-17) -> `boundaries_*.json`

Recorded with exactly the query `BoundariesAdapter` sends, then trimmed by **dropping
whole rows only**: coordinates are byte-for-byte what Socrata returned (checked by
comparing every kept row with its row in the full response). Full responses:
gthc-hcne 5 rows, 3,166,312 bytes (`date: Thu, 17 Dec 2026 19:20:35 GMT`,
`X-SODA2-Truth-Last-Modified: Mon, 02 Nov 2026 19:28:10 GMT`); 9nt8-h7nd 262 rows,
4,522,837 bytes (`date: 19:20:46 GMT`, `X-SODA2-Truth-Last-Modified: Mon, 02 Nov 2026
19:20:20 GMT`). The first NTA request at 19:20:36 GMT got a real
`503 {"message":"Service unavailable","errorCode":"service-unavailable","data":{}}`;
the retry 10 s later succeeded. `test_boundaries.py` uses that body for its 503 case.

* `boundaries_boroughs.json` (590 KB): codes 1 Manhattan (36 polygons, one with a
  13-vertex hole) and 5 Staten Island (4 polygons).
* `boundaries_ntas.json` (237 KB): BK0101 Greenpoint, BK1891 Marine Park-Plumb Island,
  BK1893 Canarsie Park & Pier (the only 2 of 262 NTAs whose area centroid falls
  outside the shape), MN0203 West Village (the only NTA with a hole), MN0303 East Village
  (7 polygons).

Count assertions the trim affects: the production guard (borough codes exactly 1-5,
150-400 NTAs) rejects this set, so replay tests that expect success set
`adapter.borough_codes = {"1","5"}` and `adapter.min_ntas = 5`; one test asserts the
default guard rejects it.

```bash
OUT=tests/fixtures/civic
curl -sS -G "https://data.cityofnewyork.us/resource/gthc-hcne.json" \
  --data-urlencode '$select=borocode,boroname,the_geom' --data-urlencode '$order=borocode' \
  --data-urlencode '$limit=5000' \
  | jq -c '[.[] | select(.borocode=="1" or .borocode=="5")]' > "$OUT/boundaries_boroughs.json"
curl -sS -G "https://data.cityofnewyork.us/resource/9nt8-h7nd.json" \
  --data-urlencode '$select=nta2020,ntaname,boroname,the_geom' --data-urlencode '$order=nta2020' \
  --data-urlencode '$limit=5000' \
  | jq -c '[.[] | select(.nta2020 as $c | ["BK0101","BK1891","BK1893","MN0203","MN0303"] | index($c))]' \
  > "$OUT/boundaries_ntas.json"
```

## Phase 2 Socrata feeds: collisions, permitted events, street closures

Recorded 2026-12-17 ~14:23 America/New_York, anonymous (no app token). Each page
fixture is a jq-selected subset of the adapter's own real windowed query
(same `$select`, `$where`, `$order`), chosen to contain the edge cases the
replay tests assert on. Run as one script; the variables carry over.

```bash
B=https://data.cityofnewyork.us/resource
# --- collisions ---
curl -sS -A "$UA" -G "$B/h9gi-nx95.json" \
  ${SOCRATA_APP_TOKEN:+-H "X-App-Token: $SOCRATA_APP_TOKEN"} \
  --data-urlencode '$select=max(crash_date) AS newest_crash_date' \
  | jq '.' > "$OUT/collisions_max.json"
NEWEST=$(jq -r '.[0].newest_crash_date[:10]' "$OUT/collisions_max.json")
SINCE=$(date -d "$NEWEST - 6 days" +%Y-%m-%dT00:00:00)   # GNU date
CSEL='collision_id,crash_date,crash_time,borough,zip_code,latitude,longitude,on_street_name,cross_street_name,off_street_name,number_of_persons_injured,number_of_persons_killed,number_of_pedestrians_injured,number_of_pedestrians_killed,number_of_cyclist_injured,number_of_cyclist_killed,number_of_motorist_injured,number_of_motorist_killed,contributing_factor_vehicle_1,contributing_factor_vehicle_2,contributing_factor_vehicle_3,contributing_factor_vehicle_4,contributing_factor_vehicle_5,vehicle_type_code1,vehicle_type_code2,vehicle_type_code_3,vehicle_type_code_4,vehicle_type_code_5'
sleep 3
curl -sS -A "$UA" -G "$B/h9gi-nx95.json" \
  ${SOCRATA_APP_TOKEN:+-H "X-App-Token: $SOCRATA_APP_TOKEN"} \
  --data-urlencode "\$select=$CSEL" \
  --data-urlencode "\$where=crash_date >= '$SINCE'" \
  --data-urlencode '$order=crash_date DESC, collision_id' \
  --data-urlencode '$limit=20000' \
  | jq '[ .[:6][],
          (map(select(.latitude == null))[:2][]),
          (map(select(.latitude != null and (.latitude|tonumber) == 0))[:2][]),
          (map(select(.vehicle_type_code_3 != null))[:1][]),
          (map(select(.contributing_factor_vehicle_2 == null))[:1][]),
          (map(select((.number_of_persons_killed|tonumber) > 0))[:1][]) ]
        | unique_by(.collision_id) | sort_by(.crash_date, .crash_time) | reverse' \
  > "$OUT/collisions_page.json"
sleep 3
# 'Unspecified' was NYPD's placeholder until April 2025; record two real rows carrying it.
curl -sS -A "$UA" -G "$B/h9gi-nx95.json" \
  ${SOCRATA_APP_TOKEN:+-H "X-App-Token: $SOCRATA_APP_TOKEN"} \
  --data-urlencode "\$select=$CSEL" \
  --data-urlencode "\$where=crash_date = '2025-01-15T00:00:00' AND contributing_factor_vehicle_2 = 'Unspecified' AND latitude IS NOT NULL" \
  --data-urlencode '$order=collision_id' \
  --data-urlencode '$limit=2' \
  | jq '.' > "$OUT/collisions_unspecified_2025.json"

# --- permitted events ---
NOW_NY=$(TZ=America/New_York date +%Y-%m-%dT%H:%M:%S)
FROM=$(TZ=America/New_York date -d '6 hours ago' +%Y-%m-%dT%H:%M:%S)
TO=$(TZ=America/New_York date -d '7 days' +%Y-%m-%dT%H:%M:%S)
echo "events window $FROM .. $TO (recorded $NOW_NY NYC)"
sleep 3
curl -sS -A "$UA" -G "$B/tvpp-9vvx.json" \
  ${SOCRATA_APP_TOKEN:+-H "X-App-Token: $SOCRATA_APP_TOKEN"} \
  --data-urlencode '$select=event_id,event_name,start_date_time,end_date_time,event_agency,event_type,event_borough,event_location,street_closure_type,community_board,police_precinct' \
  --data-urlencode "\$where=end_date_time >= '$FROM' AND start_date_time <= '$TO'" \
  --data-urlencode '$order=start_date_time, event_id, :id' \
  --data-urlencode '$limit=20000' \
  | jq '[ .[:3][],
          (map(select(.street_closure_type != "N/A"))[:3][]),
          (map(select(.community_board | test(",.*,")))[:1][]),
          (map(select(.police_precinct == "N/A"))[:1][]),
          (map(select(.event_id == "887399")) | .[:3][]) ]
        | unique_by([.event_id, .start_date_time]) | sort_by(.start_date_time, .event_id)' \
  > "$OUT/events_page.json"

# --- street closures ---
TODAY=$(TZ=America/New_York date +%Y-%m-%dT00:00:00)
HORIZON=$(TZ=America/New_York date -d '7 days' +%Y-%m-%dT00:00:00)
sleep 3
curl -sS -A "$UA" -G "$B/i6b5-j7bu.json" \
  ${SOCRATA_APP_TOKEN:+-H "X-App-Token: $SOCRATA_APP_TOKEN"} \
  --data-urlencode '$select=uniqueid,segmentid,onstreetname,fromstreetname,tostreetname,borough_code,purpose,work_start_date,work_end_date,the_geom' \
  --data-urlencode "\$where=work_end_date >= '$TODAY' AND work_start_date <= '$HORIZON'" \
  --data-urlencode '$order=work_start_date, :id' \
  --data-urlencode '$limit=50000' \
  > /tmp/closures_window_raw.json
jq '( group_by(.uniqueid) | map(select(length > 1)) | .[0] ) as $dup
    | [ (group_by(.borough_code) | map(.[0])[]), (map(select(.the_geom.coordinates[0] | length >= 5))[:1][]), $dup[] ]' \
  /tmp/closures_window_raw.json > "$OUT/closures_page.json"

for f in collisions_max collisions_page collisions_unspecified_2025 events_page closures_page; do
  echo "$f: $(jq 'length' $OUT/$f.json)"; done
# recorded: 1, 12, 2, 8, 8
```

What each file holds and why:

* `collisions_max.json`: the `max(crash_date)` pre-query `CollisionsAdapter` runs
  first. It returned `2026-12-14`, three days before recording.
* `collisions_page.json` (12 rows from the 1,468-row 7-day window): includes 2 rows
  without coordinates, 2 with the `0,0` placeholder, one with
  `vehicle_type_code_3` (note the underscore), "Does Not Apply" factors, an absent
  `contributing_factor_vehicle_2`, and a fatal crash.
* `collisions_unspecified_2025.json` (2 rows): "Unspecified" was NYPD's factor
  placeholder until April 2025 and has not appeared since. "Does Not Apply"
  replaced it. These two real rows prove the adapter drops the older spelling too.
* `events_page.json` (8 rows from 1,309): `N/A` closure type, `N/A`
  board/precinct, a multi-entry board list (`"2, 4,"`), and three occurrences of
  the recurring permit `887399`. If that permit ages out, pick any `event_id`
  that appears more than once in the window.
* `closures_page.json` (8 rows from 1,493): one row per `borough_code`, one
  5-vertex line, and a `uniqueid` published twice as byte-identical rows. No row
  anywhere in i6b5-j7bu lacked geometry on the recording date
  (`$where=the_geom IS NULL` -> 0), so the no-geometry drop is covered by an
  inline behaviour test, not a fixture.
