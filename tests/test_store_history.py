"""Store history writers (contracts 0.2.0 tables). Inputs are constructed, not upstream data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from nyc_live.services.semantic.metrics import MetricSample
from nyc_live.store import CityEventItem, Store

T0 = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


def _sample(value: float, ts: datetime = T0) -> MetricSample:
    return MetricSample(
        metric="subway.alerts_active", scope_type="city", scope_id="nyc", ts=ts,
        value=value, n=3, borough=None, nta=None, source_feed="mta_subway_alerts",
        collector="test",
    )  # fmt: skip


def test_upsert_metric_samples_is_idempotent_on_primary_key(store: Store) -> None:
    assert store.upsert_metric_samples([_sample(1.0), _sample(2.0, T0 + timedelta(hours=1))]) == 2
    assert store.upsert_metric_samples([_sample(5.0)]) == 1  # same PK: replaced, not duplicated
    rows = store.execute("SELECT value FROM metric_samples ORDER BY ts")
    assert [r[0] for r in rows] == [5.0, 2.0]
    assert store.upsert_metric_samples([]) == 0


def test_upsert_metric_samples_batches_and_last_duplicate_wins(store: Store) -> None:
    many = [_sample(float(i), T0 + timedelta(hours=i)) for i in range(1200)]  # > one chunk
    assert store.upsert_metric_samples([*many, _sample(-1.0)]) == 1200  # T0 key twice
    assert store.execute("SELECT count(*) FROM metric_samples")[0][0] == 1200
    assert store.execute("SELECT value FROM metric_samples WHERE ts = ?", [T0])[0][0] == -1.0


def test_observe_city_events_appear_update_clear_reappear(store: Store) -> None:
    a, b = CityEventItem("a", title="A"), CityEventItem("b", title="B")
    assert store.observe_city_events("mta_subway_alerts", [a, b], T0) == (2, 0)
    t1 = T0 + timedelta(minutes=5)
    assert store.observe_city_events("mta_subway_alerts", [a], t1) == (0, 1)
    rows = dict(
        (r[0], r[1:])
        for r in store.execute(
            "SELECT item_id, last_seen, cleared_at FROM city_events_log ORDER BY item_id"
        )
    )
    assert rows["a"][0] == t1 and rows["a"][1] is None
    assert rows["b"][1] == t1
    # b comes back: a new open row with a new first_seen, the cleared one is kept
    t2 = T0 + timedelta(minutes=10)
    assert store.observe_city_events("mta_subway_alerts", [a, b], t2) == (1, 0)
    n = store.execute("SELECT count(*) FROM city_events_log WHERE item_id = 'b'")[0][0]
    assert n == 2
    # feeds are independent
    assert store.observe_city_events("commuter_rail_alerts", [], t2) == (0, 0)


def test_insert_rows_validates_table_and_columns(store: Store) -> None:
    cols = ("station_id", "ts", "bikes_available")
    assert store.insert_rows("bike_station_status", cols, [("s1", T0, 4)]) == 1
    assert store.insert_rows("bike_station_status", cols, [("s1", T0, 9)]) == 1  # ignored dup
    assert store.execute("SELECT bikes_available FROM bike_station_status")[0][0] == 4
    store.insert_rows("bike_station_status", cols, [("s1", T0, 9)], replace=True)
    assert store.execute("SELECT bikes_available FROM bike_station_status")[0][0] == 9
    with pytest.raises(ValueError, match="not a writable history table"):
        store.insert_rows("cameras", ("id",), [("x",)])
    with pytest.raises(ValueError, match="unknown columns"):
        store.insert_rows("bike_station_status", ("station_id; DROP TABLE x",), [("s",)])


def test_delete_older_than_uses_each_tables_time_column(store: Store) -> None:
    store.upsert_metric_samples([_sample(1.0, T0 - timedelta(days=40)), _sample(2.0)])
    assert store.delete_older_than("metric_samples", T0 - timedelta(days=30)) == 1
    assert store.execute("SELECT count(*) FROM metric_samples")[0][0] == 1
    with pytest.raises(ValueError):
        store.delete_older_than("feed_fetches", T0)
