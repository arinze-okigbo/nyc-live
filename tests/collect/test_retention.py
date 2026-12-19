"""apply_retention: archive complete UTC days to Parquet, then delete. Offline."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from nyc_collect.retention import RETENTION_DAYS, apply_retention
from nyc_live.store import Store

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
SUBWAY_COLS = ("trip_id", "ts", "route_id")


def put_subway(store: Store, *stamps: datetime) -> None:
    store.insert_rows(
        "subway_positions", SUBWAY_COLS, [(f"t{i}", ts, "1") for i, ts in enumerate(stamps)]
    )


def parquet_rows(store: Store, path: Path) -> int:
    return int(store.execute(f"SELECT count(*) FROM read_parquet('{path}')")[0][0])


def n(store: Store, table: str) -> int:
    return int(store.execute(f"SELECT count(*) FROM {table}")[0][0])


def test_archives_old_days_then_deletes(store: Store, tmp_path: Path) -> None:
    # subway retention is 7 days -> cutoff = 2026-09-01T00:00Z
    d1 = datetime(2026, 8, 29, 10, 0, tzinfo=UTC)
    d2a = datetime(2026, 8, 30, 0, 30, tzinfo=UTC)  # just after UTC midnight
    d2b = datetime(2026, 8, 30, 23, 30, tzinfo=UTC)
    keep = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)  # exactly at cutoff: kept
    put_subway(store, d1, d2a, d2b, keep, NOW - timedelta(hours=1))

    rep = apply_retention(store, tmp_path, now=NOW)

    paths = rep.archived["subway_positions"]
    assert [p.name for p in paths] == ["2026-08-29.parquet", "2026-08-30.parquet"]
    assert [parquet_rows(store, p) for p in paths] == [1, 2]
    assert rep.deleted["subway_positions"] == 3
    assert n(store, "subway_positions") == 2

    again = apply_retention(store, tmp_path, now=NOW)  # idempotent
    assert again.archived == {}
    assert again.deleted["subway_positions"] == 0
    assert n(store, "subway_positions") == 2


def test_late_rows_for_archived_day_go_to_a_part_file(store: Store, tmp_path: Path) -> None:
    put_subway(store, datetime(2026, 8, 29, 10, 0, tzinfo=UTC))
    existing = tmp_path / "subway_positions" / "2026-08-29.parquet"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"sentinel")

    rep = apply_retention(store, tmp_path, now=NOW)
    assert existing.read_bytes() == b"sentinel"  # never overwritten
    (part,) = rep.archived["subway_positions"]
    assert part.name == "2026-08-29.1.parquet"
    assert parquet_rows(store, part) == 1  # late row archived, not dropped
    assert rep.deleted["subway_positions"] == 1


def test_non_archived_tables_are_deleted_without_parquet(store: Store, tmp_path: Path) -> None:
    old = NOW - timedelta(days=RETENTION_DAYS["service_requests_311"] + 3)
    new = NOW - timedelta(days=1)
    store.insert_rows(
        "service_requests_311",
        ("unique_key", "created_at", "last_seen_at"),
        [("old", old, old), ("new", new, new)],
    )
    store.execute(
        "INSERT INTO city_events_log (source_feed, item_id, first_seen, last_seen) "
        "VALUES ('f', 'old', ?, ?), ('f', 'new', ?, ?)",
        [old, old, new, new],
    )
    store.upsert_metric_samples(
        [
            SimpleNamespace(
                metric="m", scope_type="city", scope_id="nyc", ts=ts, value=1.0, n=1,
                borough=None, nta=None, source_feed="f", collector="c",
            )
            for ts in (NOW - timedelta(days=RETENTION_DAYS["metric_samples"] + 2), new)
        ]
    )  # fmt: skip

    rep = apply_retention(store, tmp_path, now=NOW)

    assert rep.deleted["service_requests_311"] == 1
    assert rep.deleted["city_events_log"] == 1
    assert rep.deleted["metric_samples"] == 1
    assert "service_requests_311" not in rep.archived
    assert "city_events_log" not in rep.archived
    assert [p.name for p in rep.archived["metric_samples"]] == [
        f"{(NOW - timedelta(days=RETENTION_DAYS['metric_samples'] + 2)).date()}.parquet"
    ]
    assert n(store, "service_requests_311") == 1 and n(store, "city_events_log") == 1
    assert not (tmp_path / "service_requests_311").exists()


def test_nothing_to_do(store: Store, tmp_path: Path) -> None:
    rep = apply_retention(store, tmp_path, now=NOW)
    assert rep.archived == {}
    assert set(rep.deleted) == set(RETENTION_DAYS)
    assert all(v == 0 for v in rep.deleted.values())
