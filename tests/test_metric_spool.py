"""The lock-free metric spool: Parquet parts that read-only readers union with the table."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb

from nyc_live import metric_spool
from nyc_live.services.semantic.metrics import MIN_BASELINE_SAMPLES, MetricSample
from nyc_live.services.semantic.unusual import baseline
from nyc_live.store import Store

# Thursday 2026-12-17 15:00 UTC = 10:00 America/New_York.
NOW = datetime(2026, 12, 17, 15, 0, tzinfo=UTC)


def sample(ts: datetime, value: float, collector: str = "nyc-dash/live") -> MetricSample:
    return MetricSample(
        metric="subway.trains_active",
        scope_type="city",
        scope_id="nyc",
        ts=ts,
        value=value,
        n=1,
        borough=None,
        nta=None,
        source_feed="mta_subway",
        collector=collector,
    )


def make_db(path: Path) -> None:
    Store(path).close()  # applies the frozen schema, then releases the write lock


def weekly(n: int, value: float) -> list[MetricSample]:
    """`n` same-slot (same hour-of-week) samples, one per previous week."""
    return [sample(NOW - timedelta(weeks=k), value) for k in range(1, n + 1)]


def test_empty_spool_reads_the_table_only(tmp_path: Path) -> None:
    assert metric_spool.relation_sql(None) == "metric_samples"
    assert metric_spool.relation_sql(tmp_path / "missing") == "metric_samples"
    assert Store(":memory:").metric_relation() == "metric_samples"


def test_read_only_reader_builds_baseline_from_spool(tmp_path: Path) -> None:
    db, spool = tmp_path / "w.duckdb", tmp_path / "spool"
    make_db(db)
    with Store(db, read_only=True, metric_spool_dir=spool) as reader:
        assert baseline(reader, "subway.trains_active", "city", "nyc", NOW) is None
        # The writer appends while the reader holds the file: no DuckDB lock involved.
        metric_spool.write_part(spool, weekly(MIN_BASELINE_SAMPLES, 400.0), at=NOW)
        b = baseline(reader, "subway.trains_active", "city", "nyc", NOW)
    assert b is not None
    assert b.n_samples == MIN_BASELINE_SAMPLES
    assert b.median == 400.0


def test_one_row_per_key_newest_spool_file_wins(tmp_path: Path) -> None:
    db, spool = tmp_path / "w.duckdb", tmp_path / "spool"
    make_db(db)
    ts = NOW - timedelta(weeks=1)
    metric_spool.write_part(spool, [sample(ts, 100.0)], at=NOW - timedelta(minutes=20))
    metric_spool.write_part(spool, [sample(ts, 120.0)], at=NOW - timedelta(minutes=10))
    with Store(db, read_only=True, metric_spool_dir=spool) as reader:
        rows = reader.execute(f"SELECT value FROM {reader.metric_relation()}")
    assert rows == [(120.0,)]


def test_parts_written_with_the_same_at_are_all_kept(tmp_path: Path) -> None:
    db, spool = tmp_path / "w.duckdb", tmp_path / "spool"
    make_db(db)
    ts = NOW - timedelta(weeks=1)
    # A backfill and the live tick after it share one `at`; neither may overwrite the other.
    metric_spool.write_part(spool, [sample(ts - timedelta(days=1), 1.0)], at=NOW)
    metric_spool.write_part(spool, [sample(ts, 2.0)], at=NOW)
    metric_spool.write_part(spool, [sample(ts, 3.0)], at=NOW)
    assert len(list(spool.rglob("*.parquet"))) == 3
    with Store(db, read_only=True, metric_spool_dir=spool) as reader:
        rows = reader.execute(f"SELECT value FROM {reader.metric_relation()} ORDER BY ts")
    assert rows == [(1.0,), (3.0,)]


def test_table_row_beats_spool_row_for_the_same_key(tmp_path: Path) -> None:
    db, spool = tmp_path / "w.duckdb", tmp_path / "spool"
    ts = NOW - timedelta(weeks=1)
    with Store(db) as w:
        w.upsert_metric_samples([sample(ts, 7.0, collector="nyc-collect/live")])
    metric_spool.write_part(spool, [sample(ts, 9.0), sample(ts - timedelta(hours=1), 5.0)], at=NOW)
    with Store(db, read_only=True, metric_spool_dir=spool) as reader:
        rows = reader.execute(
            f"SELECT value, collector FROM {reader.metric_relation()} ORDER BY ts"
        )
    assert rows == [(5.0, "nyc-dash/live"), (7.0, "nyc-collect/live")]


def test_compact_keeps_newest_value_and_today(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    yesterday = NOW - timedelta(days=1)
    ts = yesterday.replace(minute=0)
    metric_spool.write_part(spool, [sample(ts, 1.0)], at=yesterday)
    metric_spool.write_part(spool, [sample(ts, 2.0)], at=yesterday + timedelta(minutes=10))
    metric_spool.write_part(spool, [sample(NOW, 3.0)], at=NOW)
    out = metric_spool.compact(spool, NOW.date())
    assert out == [spool / f"{yesterday.date().isoformat()}.parquet"]
    assert not (spool / yesterday.date().isoformat()).exists()
    got = duckdb.sql(f"SELECT value FROM read_parquet('{out[0]}')").fetchall()
    assert got == [(2.0,)]
    # A later part for the compacted day (a write that raced midnight) still wins on re-compact.
    metric_spool.write_part(spool, [sample(ts, 4.0)], at=yesterday + timedelta(minutes=20))
    metric_spool.compact(spool, NOW.date())
    got = duckdb.sql(f"SELECT value FROM read_parquet('{out[0]}')").fetchall()
    assert got == [(4.0,)]
    assert len(list((spool / NOW.date().isoformat()).glob("*.parquet"))) == 1


def test_prune_drops_days_past_retention(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    for d in (date(2026, 10, 1), date(2026, 12, 10), date(2026, 12, 17)):
        (spool / f"{d.isoformat()}.parquet").write_bytes(b"x")
    removed = metric_spool.prune(spool, date(2026, 12, 17), keep_days=63)
    assert [p.name for p in removed] == ["2026-10-01.parquet"]


def test_write_part_ignores_empty_ticks(tmp_path: Path) -> None:
    assert metric_spool.write_part(tmp_path / "spool", [], at=NOW) is None
    assert not (tmp_path / "spool").exists()
