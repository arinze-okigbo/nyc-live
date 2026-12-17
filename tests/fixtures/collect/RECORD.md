# Recording the collect/backfill fixtures

Real responses from NYC Open Data (Socrata SoDA), recorded 2026-12-17 with
`curl -sS -A nyc-live-dev -G <url> --data-urlencode '<param>'` (no app token, no personal data).
The window 2026-03-03 <= day < 2026-03-10 was chosen because US DST began on 2026-03-08, so
local midnights of Mar 3-8 are 05:00Z and Mar 9 is 04:00Z.

Base URLs: `https://data.cityofnewyork.us/resource/erm2-nwe9.json` (311) and
`https://data.cityofnewyork.us/resource/h9gi-nx95.json` (collisions). `W311` is
`created_date >= '2026-03-03T00:00:00' AND created_date < '2026-03-10T00:00:00'`; `WCOL` is the
same with `crash_date`.

| file | dataset | params |
|------|---------|--------|
| nyc311_newest.json | erm2-nwe9 | `$select=max(created_date) AS newest` |
| collisions_newest.json | h9gi-nx95 | `$select=max(crash_date) AS newest` |
| nyc311_daily_borough.json | erm2-nwe9 | `$select=date_trunc_ymd(created_date) AS day, borough, count(*) AS n` `$where=W311` `$group=day, borough` `$order=day, borough` `$limit=50000` `$offset=0` |
| nyc311_types_top20.json | erm2-nwe9 | `$select=complaint_type, count(*) AS n` `$where=W311` `$group=complaint_type` `$order=complaint_type` `$limit=50000` `$offset=0` |
| nyc311_daily_borough_category.json | erm2-nwe9 | `$select=date_trunc_ymd(created_date) AS day, borough, complaint_type, count(*) AS n` `$where=W311 AND complaint_type in (<top 15 below, quoted, comma+space separated>)` `$group=day, borough, complaint_type` `$order=day, borough, complaint_type` `$limit=50000` `$offset=0` |
| collisions_daily_borough.json | h9gi-nx95 | `$select=date_trunc_ymd(crash_date) AS day, borough, count(*) AS n, sum(number_of_persons_injured) AS injured` `$where=WCOL` `$group=day, borough` `$order=day, borough` `$limit=50000` `$offset=0` |

Top 15 complaint types in the window (n over all boroughs, ties by name), used for the
category query's `in (...)` list, in this order: Illegal Parking, Noise - Residential,
HEAT/HOT WATER, Street Condition, Blocked Driveway, Traffic Signal Condition, Noise -
Street/Sidewalk, UNSANITARY CONDITION, Dirty Condition, Abandoned Vehicle, PLUMBING,
PAINT/PLASTER, Noise, Noise - Commercial, Noise - Vehicle.

The `*_newest` files are the real maxima at recording time (311: 2026-12-16T02:53:25,
collisions: 2026-12-14T00:00:00), so the offline tests' `end=2026-03-10` is never clamped by them.

## Trimming

Only `nyc311_types_top20.json` was trimmed: the untrimmed response had 163 rows (one per complaint
type); the 20 rows with the highest `n` were kept, in their original order, each row byte-identical
(the top 15 is therefore unchanged). All other files are the untrimmed responses.

## SHA-256 of the untrimmed responses

```
b4ac48945178602d365181991b243088b309adbddb298829ab78eee61e51f852  collisions_newest.json
91d229ff3e0328cb72522ca1c4abbd9db174f33b4e2dc3a06c9602aacb6656e6  collisions_daily_borough.json
f0a58dd0425f865e91ea093eef0bc982cf5fa52bc4a4772ffd1db5d056547f65  nyc311_newest.json
29aecf3127c3051d6b1d2f46fbfa78f675027b4dad4dc023cfce0b15e46d9c80  nyc311_daily_borough.json
248a0c2c839b2d3961f924ed8d66194440e1c7e0fabf68ca8aed014f1b9e97f1  nyc311_types.json  (untrimmed; trimmed copy is nyc311_types_top20.json)
c0637122fa3cb23df321f67e726c9dab5a7f92e769a773eef0fab9c1591c7bcb  nyc311_daily_borough_category.json
```

## Measured while recording (why the backfill queries in 14-day slices)

Against the 15 s client timeout: a 70-day 311 `day, borough` aggregate took 16.6 s and a 70-day
`complaint_type` aggregate with `$order=n DESC&$limit=15` took 67.6 s; 14-day slices took 0.8-2.5 s.
