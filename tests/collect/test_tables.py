"""snapshot_tables row shapes, PK uniqueness and idempotent re-insert. Offline.

Records are hand-built inputs for logic tests, not upstream fixtures.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from nyc_collect.tables import snapshot_tables
from nyc_live.cache import CachedFeed, FeedRegistry
from nyc_live.config import Settings
from nyc_live.contracts import (
    FeedName,
    ServiceRequest,
    SubwayTrip,
    VehiclePosition,
    VehicleStatus,
)
from nyc_live.store import Store
from tests.collect.test_events import make_services
from tests.mcp.conftest import StaticAdapter, make_registry

T0 = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def positioned_trips() -> list[SubwayTrip]:
    return [
        SubwayTrip(
            trip_id="t1",
            route_id="1",
            feed_slug="gtfs",
            direction="N",
            stop_times=[],
            vehicle=VehiclePosition(
                current_stop_id="127N",
                status=VehicleStatus.STOPPED_AT,
                timestamp=T0 - timedelta(seconds=20),
            ),
        ),
        SubwayTrip(
            trip_id="t2",
            route_id="2",
            feed_slug="gtfs",
            stop_times=[],
            vehicle=VehiclePosition(current_stop_id=None, status=None, timestamp=None),
        ),
        SubwayTrip(trip_id="t3", route_id="3", feed_slug="gtfs", stop_times=[]),  # no vehicle
    ]


async def test_rows_match_ddl_columns_and_insert(settings: Settings, store: Store) -> None:
    reg = make_registry(T0, phase2=True)
    rows, failures = await snapshot_tables(make_services(reg, store, settings))
    assert failures == {}
    assert set(rows) == {
        "bike_station_status",
        "weather_observations",
        "service_requests_311",
        "subway_positions",
    }
    for table, (columns, data) in rows.items():
        assert all(len(r) == len(columns) for r in data)
        store.insert_rows(table, columns, data, replace=table == "service_requests_311")
    assert store.execute("SELECT count(*) FROM bike_station_status")[0][0] == 2
    assert store.execute("SELECT count(*) FROM weather_observations")[0][0] == 1
    assert store.execute("SELECT count(*) FROM service_requests_311")[0][0] == 2
    assert store.execute("SELECT count(*) FROM subway_positions")[0][0] == 0  # no vehicles


async def test_bike_ts_prefers_upstream_generated_at(settings: Settings) -> None:
    reg = make_registry(T0)
    svc = make_services(reg, None, settings)
    env = await reg[FeedName.CITIBIKE].get()
    rows, _ = await snapshot_tables(svc)
    cols, data = rows["bike_station_status"]
    assert {r[cols.index("ts")] for r in data} == {env.upstream_generated_at or env.fetched_at}
    assert {r[0] for r in data} == {"s1", "s2"}  # PK (station_id, ts) unique


async def test_subway_positions_and_311_last_seen(settings: Settings, store: Store) -> None:
    reg = FeedRegistry(
        [
            CachedFeed(StaticAdapter(FeedName.MTA_SUBWAY, positioned_trips())),
            CachedFeed(
                StaticAdapter(
                    FeedName.NYC_311,
                    [
                        ServiceRequest(
                            unique_key="9",
                            created_at=T0,
                            closed_at=None,
                            agency="DOT",
                            complaint_type="Pothole",
                            descriptor=None,
                            status="Open",
                            borough="BRONX",
                        )
                    ],
                )
            ),
        ]
    )
    svc = make_services(reg, store, settings)
    env311 = await reg[FeedName.NYC_311].get()
    rows, failures = await snapshot_tables(svc)
    assert set(failures) == {"bike_station_status", "weather_observations"}

    cols, data = rows["subway_positions"]
    assert cols == ("trip_id", "ts", "route_id", "direction", "current_stop_id", "status")
    assert [r[0] for r in data] == ["t1", "t2"]  # t3 has no vehicle position
    assert data[0][1] == T0 - timedelta(seconds=20)
    assert data[0][3:] == ("N", "127N", "STOPPED_AT")
    assert data[1][3:] == (None, None, None)
    assert data[1][1] is not None  # ts falls back to fetched_at

    cols, data = rows["service_requests_311"]
    assert data[0][cols.index("last_seen_at")] == env311.fetched_at


async def test_311_upsert_refreshes_status_and_other_inserts_ignore(
    settings: Settings, store: Store
) -> None:
    ad = StaticAdapter(
        FeedName.NYC_311,
        [
            ServiceRequest(
                unique_key="9",
                created_at=T0,
                closed_at=None,
                agency="DOT",
                complaint_type="Pothole",
                descriptor=None,
                status="Open",
                borough="BRONX",
            )
        ],
    )
    reg = FeedRegistry([CachedFeed(ad)])
    svc = make_services(reg, store, settings)

    rows, _ = await snapshot_tables(svc)
    cols, data = rows["service_requests_311"]
    store.insert_rows("service_requests_311", cols, data, replace=True)

    ad.records = [
        ad.records[0].model_copy(update={"status": "Closed", "closed_at": T0 + timedelta(hours=1)})
    ]
    await reg.refresh_all()
    rows, _ = await snapshot_tables(svc)
    cols, data = rows["service_requests_311"]
    store.insert_rows("service_requests_311", cols, data, replace=True)
    store.insert_rows("service_requests_311", cols, data, replace=True)  # idempotent
    got = store.execute("SELECT status, closed_at FROM service_requests_311")
    assert got == [("Closed", T0 + timedelta(hours=1))]


async def test_reinsert_same_snapshot_is_idempotent(settings: Settings, store: Store) -> None:
    svc = make_services(make_registry(T0, phase2=True), store, settings)
    for _ in range(2):
        rows, _ = await snapshot_tables(svc)  # cached -> identical ts
        for table, (columns, data) in rows.items():
            store.insert_rows(table, columns, data, replace=table == "service_requests_311")
    assert store.execute("SELECT count(*) FROM bike_station_status")[0][0] == 2
    assert store.execute("SELECT count(*) FROM weather_observations")[0][0] == 1
    assert store.execute("SELECT count(*) FROM service_requests_311")[0][0] == 2


async def test_down_feed_is_failure_not_rows(settings: Settings) -> None:
    reg = make_registry(T0, down={FeedName.CITIBIKE})
    rows, failures = await snapshot_tables(make_services(reg, None, settings))
    assert "bike_station_status" not in rows
    assert "bike_station_status" in failures
    assert "weather_observations" in rows


async def test_subway_vehicles_stamped_in_the_future_are_not_stored(
    settings: Settings, store: Store
) -> None:
    # Shape seen live 2026-12-17: a trip assigned for later carries a vehicle stamped with
    # its scheduled start (an hour ahead) and no status. Hand-built input.
    later = SubwayTrip(
        trip_id="109800_F..S54R",
        route_id="F",
        feed_slug="gtfs-bdfm",
        direction="S",
        stop_times=[],
        vehicle=VehiclePosition(
            current_stop_id=None, status=None, timestamp=datetime.now(UTC) + timedelta(hours=1)
        ),
    )
    reg = FeedRegistry(
        [CachedFeed(StaticAdapter(FeedName.MTA_SUBWAY, [*positioned_trips(), later]))]
    )
    rows, _failures = await snapshot_tables(make_services(reg, store, settings))
    _cols, data = rows["subway_positions"]
    assert "109800_F..S54R" not in [r[0] for r in data]
    assert [r[0] for r in data] == ["t1", "t2"]
