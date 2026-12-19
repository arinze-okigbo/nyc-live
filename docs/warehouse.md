# Warehouse: collection, backfill, retention

History lives in one DuckDB file: `$NYC_LIVE_DATA_DIR/nyc_live.duckdb` (default `./data/nyc_live.duckdb`), or `NYC_LIVE_DUCKDB_PATH` if you set it. Setting only `NYC_LIVE_DATA_DIR` is enough; the DuckDB path follows it.
`history_query`, `is_it_unusual`, `crowd_level` and `data_catalog` read it. Without it
they return `Missing(no_store)` or `Missing(insufficient_history)`, never invented values.

## Fill it

```bash
just collect backfill --weeks 10       # 311 + collisions history from NYC Open Data (--weeks defaults to 10; 125 s to 160 s measured)
just collect once                      # one live tick, printed as JSON
just collect run --duration 90m --interval 5m
just collect status                    # rows and newest timestamp per table
just collect retention                 # archive old days to Parquet, then delete
```

Without a clone, the same commands run through `uvx` (`packages/nyc-collect/README.md`). A backfill from a clean machine took 160 s on 2026-12-17 and gave 8-week baselines for 311 and collisions; an earlier live run took 125 s (`docs/upgrade-log.md`, Phase 4).

`run` and `once` exit 1 when every source failed. A failed feed is listed under
`failures` and writes nothing: no zeros, no stale refresh.

## What a tick writes

| Table | Source | Notes |
|---|---|---|
| `metric_samples` | every metric in `data_catalog` with a live source | city, borough, route, agency scopes; collector `nyc-collect/live` |
| `city_events_log` | subway and commuter-rail alerts, elevator outages, NWS alerts, 511 events (key-gated), permitted events | open/cleared intervals: `first_seen`, `last_seen`, `cleared_at` |
| `bike_station_status` | Citi Bike GBFS | one row per station per GBFS update |
| `weather_observations` | NWS station observations | |
| `service_requests_311` | NYC 311 (recent window) | upserted, `last_seen_at` refreshed |
| `subway_positions` | GTFS-rt vehicle positions | |

The backfill writes `nyc311.requests` (city, borough and the top 15 complaint types per
borough) plus `collisions.crashes` and `collisions.injured` (city and borough). It covers
complete New York days only, stamped at New York midnight in UTC, and is idempotent.

## Retention

| Table | Days kept | Archived to Parquet first |
|---|---|---|
| `subway_positions` | 7 | yes |
| `bike_station_status` | 30 | yes |
| `weather_observations` | 400 | yes |
| `service_requests_311` | 400 | no |
| `city_events_log` | 400 | no |
| `metric_samples` | 800 | no |

Archives go to `<data_dir>/archive/<table>/<YYYY-MM-DD>.parquet`, by UTC day. Rows that
arrive later for an archived day become `<day>.<n>.parquet`.

## Locking

DuckDB allows one writer process. While `nyc-collect run` is going, the MCP server and
the dashboard can't open the file from another process, so they report `no_store`.
Run collection between sessions, or point the readers at a copy. This holds for `nyc-vision run` too.

## Historical questions answered from the warehouse alone

```bash
uv run python scripts/history_questions.py          # 311 by borough per day; latest crash day vs its weekday baseline
uv run python scripts/history_questions.py --run    # also Citi Bike and subway alerts hour by hour
```

The script exits 1 if any answer is Missing. The measured output is in
`docs/upgrade-log.md` (Phase 4).
