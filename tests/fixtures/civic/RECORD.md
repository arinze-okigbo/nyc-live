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

