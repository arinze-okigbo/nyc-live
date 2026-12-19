"""Pins for contracts 0.2.0: additive only, v1 stores upgrade in place, lag reaches tools."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from pydantic import ValidationError

from nyc_live.cache import CachedFeed
from nyc_live.contracts import (
    CONTRACTS_VERSION,
    DUCKDB_SCHEMA,
    PARQUET_ARCHIVE_TABLES,
    SCHEMA_VERSION,
    WAREHOUSE_READ_ONLY_TABLES,
    Boundary,
    BoundaryKind,
    Collision,
    Envelope,
    FeedName,
    PermittedEvent,
    ServiceRequest,
    Snapshot,
    StreetClosure,
    SubwayAlert,
    TransitAgency,
    TransitStopTime,
    TransitTrip,
    WeatherObservation,
    WeatherReport,
    now_utc,
)
from nyc_live.store import Store

T0 = datetime(2026, 12, 17, 18, 0, tzinfo=UTC)


def test_versions() -> None:
    assert CONTRACTS_VERSION == "0.2.0"
    assert SCHEMA_VERSION == 2


def test_v1_store_file_upgrades_in_place_without_touching_existing_rows(tmp_path: Path) -> None:
    path = tmp_path / "v1.duckdb"
    # Build a genuine v1 file: the 0.1.0 DDL is DUCKDB_SCHEMA minus the two v2 tables.
    v1_ddl = [s for s in DUCKDB_SCHEMA if "metric_samples" not in s and "city_events_log" not in s]
    assert len(v1_ddl) == len(DUCKDB_SCHEMA) - 2
    con = duckdb.connect(str(path))
    for stmt in v1_ddl:
        con.execute(stmt)
    con.execute("INSERT INTO schema_meta VALUES ('schema_version', '1')")
    con.execute(
        "INSERT INTO feed_fetches VALUES ('weather', ?, true, 200, 12.5, 3, NULL, NULL)", [T0]
    )
    con.close()

    with Store(path) as store:
        assert {"metric_samples", "city_events_log"} <= set(store.tables())
        assert store.execute("SELECT value FROM schema_meta WHERE key='schema_version'") == [("2",)]
        assert store.execute("SELECT feed, record_count FROM feed_fetches") == [("weather", 3)]


def test_metric_samples_key_and_sample_count(store: Store) -> None:
    row = (
        "nyc_311.count",
        "borough",
        "BROOKLYN",
        T0,
        41.0,
        41,
        "BROOKLYN",
        None,
        "nyc_311",
        "test",
    )
    store.execute("INSERT INTO metric_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    with pytest.raises(duckdb.ConstraintException):
        store.execute("INSERT INTO metric_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    result = store.query_readonly("SELECT metric, value, n FROM metric_samples")
    assert result.rows == [["nyc_311.count", 41.0, 41]]


def test_new_tables_are_readable_and_metric_samples_is_archived() -> None:
    assert {"metric_samples", "city_events_log"} <= set(WAREHOUSE_READ_ONLY_TABLES)
    assert "metric_samples" in PARQUET_ARCHIVE_TABLES
    # city_events_log is mutated in place (cleared_at), so it is not an append-only archive.
    assert "city_events_log" not in PARQUET_ARCHIVE_TABLES


def test_envelope_upstream_generated_at_is_optional_and_v1_shapes_still_validate() -> None:
    env = Envelope[SubwayAlert](
        feed=FeedName.MTA_SUBWAY_ALERTS, status="fresh", fetched_at=T0, stale_after=T0, records=[]
    )
    assert env.upstream_generated_at is None
    dumped = env.model_dump(mode="json")
    assert dumped["upstream_generated_at"] is None
    # a 0.1.0 consumer's payload (no new key) still round-trips
    del dumped["upstream_generated_at"]
    assert Envelope[SubwayAlert].model_validate(dumped).upstream_generated_at is None


def test_weather_report_without_hourly_is_still_valid() -> None:
    report = WeatherReport(
        lat=40.78,
        lon=-73.97,
        station_id="KNYC",
        station_name="Central Park",
        observation=WeatherObservation(observed_at=T0, text="Clear", temperature_c=5.0),
    )
    assert report.hourly == []


class _LaggedAdapter:
    name = FeedName.NYC_311
    ttl = timedelta(minutes=5)

    def is_configured(self) -> bool:
        return True

    async def fetch(self) -> Snapshot[ServiceRequest]:
        now = now_utc()
        return Snapshot[ServiceRequest](
            feed=self.name,
            fetched_at=now,
            stale_after=now + self.ttl,
            source_url="https://example.invalid",
            records=[],
            upstream_generated_at=now - timedelta(hours=35),
        )


async def test_cache_carries_upstream_generated_at_into_the_envelope() -> None:
    feed: CachedFeed[ServiceRequest] = CachedFeed(_LaggedAdapter())
    env = await feed.get()
    assert env.status == "fresh"
    assert env.fetched_at is not None and env.upstream_generated_at is not None
    lag = env.fetched_at - env.upstream_generated_at
    assert timedelta(hours=34, minutes=59) < lag < timedelta(hours=35, minutes=1)


def test_transit_trip_without_position_is_none_not_zero() -> None:
    trip = TransitTrip(
        agency=TransitAgency.METRO_NORTH,
        trip_id="3296955",
        stop_times=[TransitStopTime(stop_id="1", delay_s=None)],
    )
    assert trip.lat is None and trip.lon is None
    assert trip.stop_times[0].delay_s is None


def test_new_records_forbid_extra_fields() -> None:
    with pytest.raises(ValidationError):
        Collision(collision_id="x", crashed_at=T0, speed_limit=25)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        PermittedEvent(event_id="1", name="Parade")  # type: ignore[call-arg]  # starts_at required
    closure = StreetClosure(id="u", lat=40.6, lon=-74.17, lines=[[(40.6, -74.17), (40.61, -74.16)]])
    assert closure.lines[0][1] == (40.61, -74.16)


def test_boundary_needs_at_least_one_polygon() -> None:
    ring = [(40.7, -74.0), (40.71, -74.0), (40.71, -73.99), (40.7, -74.0)]
    b = Boundary(
        kind=BoundaryKind.NTA,
        id="BK0101",
        name="Greenpoint",
        borough="Brooklyn",
        lat=40.705,
        lon=-73.995,
        polygons=[[ring]],
    )
    assert b.polygons[0][0][0] == (40.7, -74.0)
    with pytest.raises(ValidationError):
        Boundary(
            kind=BoundaryKind.BOROUGH, id="3", name="Brooklyn", lat=40.65, lon=-73.95, polygons=[]
        )
