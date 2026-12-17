"""collect_once and run. Offline; frozen `now`; fake adapters behind the real cache."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from nyc_collect import runner
from nyc_collect.runner import TickReport, all_failed, collect_once, run
from nyc_live.config import Settings
from nyc_live.contracts import FeedName
from nyc_live.store import Store
from tests.collect.test_events import make_services
from tests.mcp.conftest import make_registry

T0 = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "now_utc", lambda: T0)


def count(store: Store, table: str) -> int:
    return int(store.execute(f"SELECT count(*) FROM {table}")[0][0])


async def test_collect_once_writes_all_four_kinds(settings: Settings, store: Store) -> None:
    svc = make_services(make_registry(T0, phase2=True), store, settings)
    rep = await collect_once(svc, store)

    assert rep.started_at == T0
    assert rep.metric_rows > 0
    assert count(store, "metric_samples") == rep.metric_rows
    assert {r[0] for r in store.execute("SELECT DISTINCT collector FROM metric_samples")} == {
        "nyc-collect/live"
    }
    # 2 subway alerts + 1 rail alert + 1 elevator (upcoming excluded) + 2 ny511 + 3 permitted
    assert rep.events_appeared == 9 and rep.events_cleared == 0
    assert rep.table_rows == {
        "bike_station_status": 2,
        "weather_observations": 1,
        "service_requests_311": 2,
        "subway_positions": 0,
    }
    assert rep.elapsed_s >= 0
    assert all(f.startswith(("metrics:", "events:", "table:")) for f in rep.failures)
    assert not all_failed(rep)


async def test_second_tick_is_idempotent(settings: Settings, store: Store) -> None:
    svc = make_services(make_registry(T0, phase2=True), store, settings)
    first = await collect_once(svc, store)
    before = {
        t: count(store, t)
        for t in (
            "metric_samples",
            "city_events_log",
            "bike_station_status",
            "weather_observations",
            "service_requests_311",
        )
    }
    second = await collect_once(svc, store)  # cache is still fresh: identical snapshots
    after = {t: count(store, t) for t in before}
    assert after == before
    assert (second.events_appeared, second.events_cleared) == (0, 0)
    assert second.metric_rows == first.metric_rows


async def test_one_failing_source_never_aborts_the_tick(settings: Settings, store: Store) -> None:
    down = {FeedName.CITIBIKE, FeedName.MTA_SUBWAY_ALERTS, FeedName.NYC_311}
    svc = make_services(make_registry(T0, phase2=True, down=down), store, settings)
    rep = await collect_once(svc, store)
    assert "table:bike_station_status" in rep.failures
    assert "table:service_requests_311" in rep.failures
    assert "events:mta_subway_alerts" in rep.failures
    assert "bike_station_status" not in rep.table_rows
    assert rep.table_rows["weather_observations"] == 1
    assert rep.events_appeared > 0
    assert not all_failed(rep)


async def test_every_source_down_reports_all_failed(settings: Settings, store: Store) -> None:
    svc = make_services(make_registry(T0, phase2=True, down=set(FeedName)), store, settings)
    rep = await collect_once(svc, store)
    assert rep.metric_rows == 0 and rep.events_appeared == 0 and not rep.table_rows
    assert rep.failures
    assert all_failed(rep)
    assert count(store, "metric_samples") == 0 and count(store, "city_events_log") == 0


async def test_store_error_is_a_failure_not_a_crash(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> int:
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "insert_rows", boom)
    svc = make_services(make_registry(T0, phase2=True), store, settings)
    rep = await collect_once(svc, store)
    assert rep.failures["table:bike_station_status"] == "RuntimeError: disk full"
    assert rep.metric_rows > 0 and rep.events_appeared > 0


async def test_run_rejects_short_interval(settings: Settings, store: Store) -> None:
    svc = make_services(make_registry(T0), store, settings)
    with pytest.raises(ValueError, match="interval_s"):
        await run(svc, store, duration_s=600, interval_s=59)


async def test_run_two_ticks_with_patched_sleep(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    ticks: list[int] = []

    async def fake_collect(services: Any, st: Store) -> TickReport:
        ticks.append(1)
        return TickReport(started_at=T0)

    monkeypatch.setattr(runner, "asyncio", SimpleNamespace(sleep=fake_sleep))
    monkeypatch.setattr(runner, "collect_once", fake_collect)
    svc = make_services(make_registry(T0), store, settings)

    reports = await run(svc, store, duration_s=60, interval_s=60)
    assert len(reports) == 2 and len(ticks) == 2
    assert len(sleeps) == 1 and 0 < sleeps[0] <= 60


async def test_run_duration_zero_still_ticks_once(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_collect(services: Any, st: Store) -> TickReport:
        return TickReport(started_at=T0)

    monkeypatch.setattr(runner, "collect_once", fake_collect)
    svc = make_services(make_registry(T0), store, settings)
    assert len(await run(svc, store, duration_s=0, interval_s=300)) == 1
    assert len(await run(svc, store, duration_s=299, interval_s=300)) == 1
