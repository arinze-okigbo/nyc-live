# nyc-collect

Collects live samples into the nyc-live DuckDB warehouse, backfills history from NYC Open Data, and applies retention. This is what gives `is_it_unusual`, `history_query`, `what_changed` and the dashboard's sparklines something to compare against. The full reference (tables, retention, locking) is `docs/warehouse.md`.

```bash
nyc-collect backfill [--weeks 10] [--end YYYY-MM-DD]   # Socrata 311 and collisions history
nyc-collect once                                       # one live tick, printed as JSON
nyc-collect run [--duration 1h] [--interval 5m]        # tick on an interval for a duration
nyc-collect retention [--archive-dir DIR]              # archive to Parquet, then delete past retention
nyc-collect status                                     # rows and newest timestamp per history table
nyc-collect -v ...                                     # debug logging
```

`--duration` and `--interval` take seconds or an `s`, `m` or `h` suffix (`90`, `30s`, `5m`, `2h`). Defaults and flags are from `uv run nyc-collect <subcommand> --help`, read 2026-12-17.

From a checkout, `just collect <subcommand> ...` runs the same thing. Without a clone:

```bash
NYC_LIVE_DATA_DIR=~/.nyc-live uvx --from 'git+https://github.com/arinze-okigbo/nyc-live@claude/confident-tesla-krwwhc#subdirectory=packages/nyc-collect' nyc-collect backfill
```

On 2026-12-17 that backfill took 160 s from a clean machine and gave 8-week baselines for 311 and collisions. Point `nyc-mcp` at the same directory with `NYC_LIVE_DATA_DIR`; the DuckDB file is `$NYC_LIVE_DATA_DIR/nyc_live.duckdb` unless `NYC_LIVE_DUCKDB_PATH` is set.

Things to know:

* `run` holds the DuckDB write lock for its whole duration, so another process cannot open the file meanwhile. `backfill` and `retention` also need the write lock.
* `run` and `once` exit 1 when every source failed. A failed feed is listed under `failures` and writes nothing: no zeros, no stale refresh.
* The backfill covers `nyc311.requests`, `collisions.crashes` and `collisions.injured` only. Everything else builds up from `run` and `once`, so a baseline needs at least 6 same-slot samples before `is_it_unusual` will answer.
* Key-gated sources such as `ny511_events` are reported as failures until their key is set.

Tests: `tests/collect/` (offline, with trimmed real fixtures in `tests/fixtures/collect/`).
