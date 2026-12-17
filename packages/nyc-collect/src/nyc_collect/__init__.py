"""History collectors (metric_samples, city_events_log, the four raw history tables),
Socrata backfill, and retention for the nyc-live DuckDB warehouse.

nyc-collect is the WRITER; nyc-mcp and nyc-dash only read. Collectors reuse
`nyc_live.services.semantic.compute.current_samples`, so a stored sample and a live
`is_it_unusual` value are computed by the same code.
"""

COLLECTOR_PREFIX = "nyc-collect"
