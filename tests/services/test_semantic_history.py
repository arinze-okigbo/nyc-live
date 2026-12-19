"""history.history_query over an in-memory Store.

metric_samples rows are CONSTRUCTED inputs (not upstream fixtures).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nyc_live.services.semantic.history import MAX_ROWS, MAX_SPAN_DAYS, history_query
from nyc_live.services.semantic.types import Missing, Section
from nyc_live.store import Store
from tests.services.test_semantic_compute import make_services

END = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


def put(
    store: Store,
    metric: str,
    ts: datetime,
    value: float,
    *,
    scope_type: str = "city",
    scope_id: str = "nyc",
    n: int = 1,
) -> None:
    store.execute(
        "INSERT INTO metric_samples VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, 'mta_subway', 'test')",
        [metric, scope_type, scope_id, ts, value, n],
    )


def seed_hourly(store: Store, hours: int = 72) -> None:
    for i in range(hours):
        put(store, "subway.trains_active", END - timedelta(hours=i + 1), float(i))


def section(ans: Any) -> Section:
    sec = ans.sections["history"]
    assert isinstance(sec, Section)
    return sec


def test_hourly_series_ordered_and_shaped(store: Store) -> None:
    seed_hourly(store)
    ans = history_query(
        make_services(store=store),
        metric="subway.trains_active",
        start=END - timedelta(hours=5),
        end=END,
    )
    d = section(ans).data
    assert d["unit"] == "trains" and d["bucket"] == "hour" and d["agg"] == "avg"
    series = d["series"]
    assert [p["value"] for p in series] == [4.0, 3.0, 2.0, 1.0, 0.0]
    assert series[0]["ts"] == "2026-09-08T07:00:00+00:00"
    assert all(p["n_samples"] == 1 for p in series)
    assert d["window"]["end"] == END.isoformat()
    assert ans.provenance[0].feed == "warehouse:metric_samples"
    assert ans.counts == {"points": 5}


def test_day_bucket_is_new_york_day_and_aggs(store: Store) -> None:
    # NY day 2026-09-07 starts 04:00Z. Three hourly rows inside it, one in the next day.
    d0 = datetime(2026, 9, 7, 4, 0, tzinfo=UTC)
    for h, v in ((0, 1.0), (5, 2.0), (23, 6.0), (24, 100.0)):
        put(store, "subway.trains_active", d0 + timedelta(hours=h), v)
    svc = make_services(store=store)
    kw: dict[str, Any] = {
        "metric": "subway.trains_active",
        "start": d0 - timedelta(days=1),
        "end": d0 + timedelta(days=2),
        "bucket": "day",
    }
    s = {
        a: section(history_query(svc, agg=a, **kw)).data["series"]
        for a in ("sum", "count", "median", "max")
    }
    assert s["sum"][0] == {"ts": d0.isoformat(), "value": 9.0, "n_samples": 3}
    assert s["sum"][1]["value"] == 100.0
    assert s["count"][0]["value"] == 3.0
    assert s["median"][0]["value"] == 2.0
    assert s["max"][0]["value"] == 6.0
    week = section(
        history_query(svc, bucket="week", **{k: v for k, v in kw.items() if k != "bucket"})
    ).data
    assert week["series"][0]["ts"] == "2026-09-07T04:00:00+00:00"  # Monday, NY midnight


def test_limit_truncates_and_notes(store: Store) -> None:
    seed_hourly(store, 10)
    ans = history_query(
        make_services(store=store),
        metric="subway.trains_active",
        start=END - timedelta(hours=20),
        end=END,
        limit=4,
    )
    sec = section(ans)
    assert sec.data["row_count"] == 4 and sec.data["truncated"] is True
    assert any("truncated" in n for n in sec.notes)


def test_default_window_is_last_seven_days(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nyc_live.services.semantic.history.now_utc", lambda: END)
    seed_hourly(store, 24 * 10)
    d = section(history_query(make_services(store=store), metric="subway.trains_active")).data
    assert d["window"]["start"] == (END - timedelta(days=7)).isoformat()
    assert d["row_count"] == 168


def test_no_rows_and_no_store_are_missing(store: Store) -> None:
    ans = history_query(make_services(store=store), metric="weather.temperature_c", end=END)
    m = ans.sections["history"]
    assert isinstance(m, Missing) and m.reason == "insufficient_history"
    none = history_query(make_services(store=None), metric="weather.temperature_c", end=END)
    m2 = none.sections["history"]
    assert isinstance(m2, Missing) and m2.reason == "no_store"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"metric": "nope"},
        {"metric": "subway.trains_active; DROP TABLE metric_samples"},
        {"metric": "weather.temperature_c", "scope_type": "route"},  # not a scope of the metric
        {"metric": "weather.temperature_c", "scope_type": "city' OR '1'='1"},
        {"metric": "weather.temperature_c", "agg": "avg(value); DROP TABLE metric_samples; --"},
        {"metric": "weather.temperature_c", "agg": "sum"[::-1]},
        {"metric": "weather.temperature_c", "bucket": "hour'; DROP TABLE x; --"},
        {"metric": "weather.temperature_c", "limit": MAX_ROWS + 1},
        {"metric": "weather.temperature_c", "limit": 0},
        {"metric": "weather.temperature_c", "start": END - timedelta(days=MAX_SPAN_DAYS + 1)},
        {"metric": "weather.temperature_c", "start": END, "end": END - timedelta(days=1)},
        {"metric": "weather.temperature_c", "start": datetime(2026, 1, 1)},  # naive
        {"metric": "weather.temperature_c", "scope_id": ""},
    ],
)
def test_invalid_inputs_raise_value_error(store: Store, kwargs: dict[str, Any]) -> None:
    kwargs.setdefault("end", END)
    with pytest.raises(ValueError):
        history_query(make_services(store=store), **kwargs)
    assert "metric_samples" in store.tables()


def test_hostile_scope_id_is_bound_not_executed(store: Store) -> None:
    put(store, "weather.temperature_c", END - timedelta(hours=1), 20.0)
    hostile = "'; DROP TABLE x; --"
    ans = history_query(
        make_services(store=store), metric="weather.temperature_c", scope_id=hostile, end=END
    )
    m = ans.sections["history"]
    assert isinstance(m, Missing) and m.reason == "insufficient_history"
    assert store.execute("SELECT count(*) FROM metric_samples")[0][0] == 1
    # and the real row is still readable
    ok = history_query(make_services(store=store), metric="weather.temperature_c", end=END)
    assert section(ok).data["series"][0]["value"] == 20.0

    # a hostile scope_id that is stored verbatim round-trips as data
    put(store, "weather.temperature_c", END - timedelta(hours=2), 5.0, scope_id=hostile)
    got = history_query(
        make_services(store=store), metric="weather.temperature_c", scope_id=hostile, end=END
    )
    assert section(got).data["series"][0]["value"] == 5.0
