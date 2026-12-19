"""The dashboard's metric sampler spools catalog metrics so baselines can accumulate."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nyc_collect import backfill as backfill_mod
from nyc_dash import metric_sampler
from nyc_dash.metric_sampler import BACKFILL_MARKER, COLLECTOR, MetricSampler
from nyc_live.services import Services
from nyc_live.services.semantic.metrics import MetricSample
from nyc_live.store import Store

NOW = datetime(2026, 12, 19, 17, 0, tzinfo=UTC)


async def test_tick_spools_samples_and_skips_unchanged(services: Services) -> None:
    sampler = MetricSampler(services, interval_s=600, startup_delay_s=0, backfill_weeks=0)
    written = await sampler.tick()
    assert written > 0
    assert sampler.status.last_rows_computed >= written
    assert sampler.status.ticks == 1
    # Same cached feeds, same buckets, same values: nothing new to write.
    assert await sampler.tick() == 0
    assert sampler.status.last_rows_written == 0

    spool = services.settings.metric_spool_dir
    with Store(":memory:", metric_spool_dir=spool) as reader:
        rel = reader.metric_relation()
        assert rel != "metric_samples"
        (n, collectors) = reader.execute(f"SELECT count(*), list(DISTINCT collector) FROM {rel}")[0]
    assert n == written
    assert collectors == [COLLECTOR]


async def test_down_feed_is_a_gap_not_a_zero(services: Services) -> None:
    sampler = MetricSampler(services, interval_s=600, startup_delay_s=0, backfill_weeks=0)
    await sampler.tick()
    spool = services.settings.metric_spool_dir
    with Store(":memory:", metric_spool_dir=spool) as reader:
        metrics = {
            r[0] for r in reader.execute(f"SELECT DISTINCT metric FROM {reader.metric_relation()}")
        }
    # Density has no store-backed samples in this fixture set: reported missing, never written.
    assert not any(m.startswith("density.") for m in metrics)
    assert any("density" in m for m in sampler.status.last_missing)


async def test_status_registry_and_env_switch(
    monkeypatch: pytest.MonkeyPatch, services: Services
) -> None:
    assert metric_sampler.status_for(services)["message"] == "not started in this process"
    monkeypatch.setenv("NYC_DASH_METRIC_INTERVAL_S", "0")
    off = MetricSampler(services)
    off.start()
    try:
        status = metric_sampler.status_for(services)
        assert status["state"] == "off"
        assert "NYC_DASH_METRIC_INTERVAL_S=0" in status["message"]
        assert off._task is None
    finally:
        await off.stop()
    assert metric_sampler.status_for(services)["state"] == "off"
    monkeypatch.setenv("NYC_DASH_METRIC_INTERVAL_S", "soon")
    assert MetricSampler(services).interval_s == 600.0
    monkeypatch.delenv("NYC_DASH_METRIC_INTERVAL_S")
    assert MetricSampler(services).enabled
    assert MetricSampler(services).backfill_weeks == 0  # opt-in since the 1 GB stall
    monkeypatch.setenv("NYC_DASH_METRIC_RETENTION_DAYS", "-4")
    assert MetricSampler(services).retention_days == 1


async def test_started_sampler_waits_then_reports(services: Services) -> None:
    sampler = MetricSampler(services, interval_s=600, startup_delay_s=3600)
    sampler.start()
    try:
        status = metric_sampler.status_for(services)
        assert status["interval_s"] == 600
        assert status["spool_dir"] == str(services.settings.metric_spool_dir)
    finally:
        await sampler.stop()


def _fake_backfill(failures: dict[str, str]) -> Any:
    calls: list[int] = []

    async def fake(_client: Any, _settings: Any, store: Any, *, weeks: int) -> Any:
        calls.append(weeks)
        report = backfill_mod.BackfillReport()
        rows = [
            MetricSample(
                metric="nyc311.requests", scope_type="city", scope_id="nyc",
                ts=NOW - timedelta(days=d), value=9000.0 + d, n=1, borough=None, nta=None,
                source_feed="nyc_311", collector=backfill_mod.BACKFILL_COLLECTOR,
            )
            for d in range(1, 8)
        ]  # fmt: skip
        if not failures:
            # Two writes, like the real backfill (one per metric): both must survive.
            report.metric_rows["nyc311.requests"] = store.upsert_metric_samples(rows[:3])
            report.metric_rows["nyc311.requests"] += store.upsert_metric_samples(rows[3:])
            report.days = [r.ts.date() for r in rows]
        report.failures.update(failures)
        return report

    fake.calls = calls  # type: ignore[attr-defined]
    return fake


async def test_backfill_seeds_spool_once(
    monkeypatch: pytest.MonkeyPatch, services: Services
) -> None:
    fake = _fake_backfill({})
    monkeypatch.setattr(backfill_mod, "backfill", fake)
    sampler = MetricSampler(services, interval_s=600, startup_delay_s=0, backfill_weeks=10)
    await sampler.seed_history(NOW)
    spool = services.settings.metric_spool_dir
    marker = json.loads((spool / BACKFILL_MARKER).read_text(encoding="utf-8"))
    assert marker["rows"] == {"nyc311.requests": 7}
    assert sampler.status.backfill.startswith("done: 7 rows")
    with Store(":memory:", metric_spool_dir=spool) as reader:
        (n,) = reader.execute(
            f"SELECT count(*) FROM {reader.metric_relation()} WHERE collector = ?",
            [backfill_mod.BACKFILL_COLLECTOR],
        )[0]
    assert n == 7
    # A restart (new sampler, same data dir) does not backfill again.
    again = MetricSampler(services, interval_s=600, startup_delay_s=0, backfill_weeks=10)
    await again.seed_history(NOW + timedelta(hours=2))
    assert fake.calls == [10]
    assert again.status.backfill.startswith("done earlier")


async def test_backfill_failure_leaves_no_marker_and_retries_hourly(
    monkeypatch: pytest.MonkeyPatch, services: Services
) -> None:
    fake = _fake_backfill({"nyc311": "upstream_5xx: 503"})
    monkeypatch.setattr(backfill_mod, "backfill", fake)
    sampler = MetricSampler(services, interval_s=600, startup_delay_s=0, backfill_weeks=10)
    await sampler.seed_history(NOW)
    assert not (services.settings.metric_spool_dir / BACKFILL_MARKER).exists()
    assert sampler.status.backfill.startswith("incomplete, retrying after")
    await sampler.seed_history(NOW + timedelta(minutes=10))  # too soon: skipped
    await sampler.seed_history(NOW + timedelta(minutes=61))
    assert fake.calls == [10, 10]
