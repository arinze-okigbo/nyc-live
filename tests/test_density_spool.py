"""The lock-free density spool: Parquet parts that read-only readers union with the table."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb

from nyc_live import density_spool
from nyc_live.contracts import Camera, CameraSource, DensitySample, DetectionClass
from nyc_live.services.density import density_history, density_now
from nyc_live.store import Store

T0 = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)

CAM = Camera(
    id="camA",
    source=CameraSource.NYC_DOT,
    name="Broadway @ 34 St",
    is_online=True,
    image_url="https://cams.test/camA",
    lat=40.7498,
    lon=-73.9877,
)


def rows(ts: datetime, persons: int, camera_id: str = "camA") -> list[DensitySample]:
    return [
        DensitySample(
            camera_id=camera_id, ts=ts, cls=DetectionClass.PERSON, count=persons, model="m"
        ),
        DensitySample(camera_id=camera_id, ts=ts, cls=DetectionClass.CAR, count=3, model="m"),
    ]


def make_db(path: Path) -> None:
    Store(path).close()  # applies the frozen schema, then releases the write lock


def test_empty_spool_reads_the_table_only(tmp_path: Path) -> None:
    assert density_spool.relation_sql(None) == "density_samples"
    assert density_spool.relation_sql(tmp_path / "missing") == "density_samples"


def test_read_only_reader_sees_spooled_samples(tmp_path: Path) -> None:
    db, spool = tmp_path / "w.duckdb", tmp_path / "spool"
    make_db(db)
    with Store(db, read_only=True, density_spool_dir=spool) as reader:
        # The writer appends while the reader holds the file: no DuckDB lock involved.
        density_spool.write_part(spool, rows(T0 - timedelta(minutes=2), 4))
        density_spool.write_part(spool, rows(T0 - timedelta(minutes=1), 8))
        env = density_now(reader, cameras=[CAM], now=T0)
    assert env.status != "error", env.error
    (rec,) = env.records
    assert rec.camera_id == "camA"
    assert rec.sample_count == 2
    assert rec.person_mean == 6.0
    assert rec.vehicle_mean == 3.0


def test_spool_unions_with_table_rows(tmp_path: Path) -> None:
    db, spool = tmp_path / "w.duckdb", tmp_path / "spool"
    with Store(db) as w:
        w.insert_density_samples(rows(T0 - timedelta(minutes=3), 2))
    density_spool.write_part(spool, rows(T0 - timedelta(minutes=1), 10))
    with Store(db, read_only=True, density_spool_dir=spool) as reader:
        env = density_now(reader, cameras=[CAM], now=T0)
    (rec,) = env.records
    assert rec.sample_count == 2
    assert rec.person_mean == 6.0


def test_compact_folds_finished_days_and_keeps_today(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    yesterday = T0 - timedelta(days=1)
    for m in range(3):
        density_spool.write_part(spool, rows(yesterday + timedelta(minutes=m), m))
    density_spool.write_part(spool, rows(T0, 1))
    out = density_spool.compact(spool, T0.date())
    assert out == [spool / f"{yesterday.date().isoformat()}.parquet"]
    assert not (spool / yesterday.date().isoformat()).exists()
    assert len(list((spool / T0.date().isoformat()).glob("*.parquet"))) == 1
    n = duckdb.sql(f"SELECT COUNT(*) FROM read_parquet('{out[0]}')").fetchone()
    assert n == (6,)
    # Readers still see both days through the same glob.
    db = tmp_path / "w.duckdb"
    make_db(db)
    with Store(db, read_only=True, density_spool_dir=spool) as reader:
        hist = density_history(
            reader, cameras=[CAM], window=timedelta(days=2), now=T0 + timedelta(minutes=1)
        )
    assert sum(r.sample_count for r in hist.records) == 4


def test_prune_drops_days_past_retention(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    for d in (date(2026, 10, 1), date(2026, 12, 10), date(2026, 12, 17)):
        (spool / f"{d.isoformat()}.parquet").write_bytes(b"x")
    removed = density_spool.prune(spool, date(2026, 12, 18), keep_days=10)
    assert [p.name for p in removed] == ["2026-10-01.parquet"]
    assert sorted(p.name for p in spool.glob("*.parquet")) == [
        "2026-12-10.parquet",
        "2026-12-17.parquet",
    ]


def test_parts_never_contain_pixels(tmp_path: Path) -> None:
    spool = tmp_path / "spool"
    part = density_spool.write_part(spool, rows(T0, 1))
    assert part is not None
    cols = [r[0] for r in duckdb.sql(f"DESCRIBE SELECT * FROM read_parquet('{part}')").fetchall()]
    assert cols == [
        "camera_id",
        "ts",
        "class",
        "count",
        "confidence_mean",
        "bbox_area_frac_mean",
        "model",
        "inference_ms",
        "frame_w",
        "frame_h",
    ]
