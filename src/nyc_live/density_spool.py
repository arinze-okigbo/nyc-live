"""Lock-free density spool: `density_samples` rows as Parquet files on disk.

Why this exists: DuckDB allows one writer per file across processes, and a process that
holds the file read-only (nyc-dash, nyc-mcp) blocks every writer. In a deployment where
the dashboard and the MCP server keep the warehouse open read-only all day, a separate
detector process can never insert a row. The spool sidesteps the lock: a writer drops
small Parquet files here, and every reader unions them with the `density_samples` table
(`Store.density_relation`). Reading Parquet from a read-only DuckDB connection takes no
file lock.

Layout (UTC days)::

    <spool>/2026-12-18/part-<HHMMSSffffff>-<pid>.parquet   today's ticks, one file each
    <spool>/2026-12-17.parquet                             a finished day, compacted

The columns and types are exactly the `density_samples` DDL from `contracts.py`, so the
union needs no casts. Rows are counts and box statistics only; no pixels are ever written.
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Sequence
from datetime import UTC, date, timedelta
from pathlib import Path

import duckdb

from nyc_live.contracts import DUCKDB_SCHEMA, DensitySample

log = logging.getLogger(__name__)

COLUMNS = (
    "camera_id, ts, class, count, confidence_mean, bbox_area_frac_mean, model, "
    "inference_ms, frame_w, frame_h"
)

_DDL = next(s for s in DUCKDB_SCHEMA if "CREATE TABLE IF NOT EXISTS density_samples" in s)


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _glob(spool_dir: Path) -> str:
    return str(spool_dir / "**" / "*.parquet")


def has_data(spool_dir: Path | None) -> bool:
    if spool_dir is None or not spool_dir.is_dir():
        return False
    return next(spool_dir.rglob("*.parquet"), None) is not None


def relation_sql(spool_dir: Path | None) -> str:
    """The FROM-clause relation readers use: the table, plus the spool when it has files."""
    if not has_data(spool_dir):
        return "density_samples"
    assert spool_dir is not None
    return (
        f"(SELECT {COLUMNS} FROM density_samples UNION ALL "
        f"SELECT {COLUMNS} FROM read_parquet({_sql_str(_glob(spool_dir))}))"
    )


def _copy_out(con: duckdb.DuckDBPyConnection, query: str, out: Path) -> None:
    """COPY to a temp name, then rename: a reader never sees a half-written file."""
    tmp = out.with_name(out.name + ".tmp")
    con.execute(f"COPY ({query}) TO {_sql_str(str(tmp))} (FORMAT parquet)")
    os.replace(tmp, out)


def write_part(spool_dir: Path, rows: Sequence[DensitySample]) -> Path | None:
    """Write one tick's rows as a new Parquet part under today's (UTC) directory."""
    if not rows:
        return None
    first = rows[0].ts.astimezone(UTC)
    day_dir = spool_dir / first.date().isoformat()
    day_dir.mkdir(parents=True, exist_ok=True)
    stamp = first.strftime("%H%M%S%f")
    out = day_dir / f"part-{stamp}-{os.getpid()}.parquet"
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET TimeZone = 'UTC'")
        con.execute(_DDL)
        con.executemany(
            "INSERT OR REPLACE INTO density_samples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    r.camera_id,
                    r.ts,
                    r.cls.value,
                    r.count,
                    r.confidence_mean,
                    r.bbox_area_frac_mean,
                    r.model,
                    r.inference_ms,
                    r.frame_w,
                    r.frame_h,
                )
                for r in rows
            ],
        )
        _copy_out(con, f"SELECT {COLUMNS} FROM density_samples ORDER BY ts, camera_id", out)
    finally:
        con.close()
    return out


def compact(spool_dir: Path, today: date) -> list[Path]:
    """Fold each finished day's parts into `<day>.parquet`; today's parts are left alone."""
    done: list[Path] = []
    if not spool_dir.is_dir():
        return done
    for day_dir in sorted(p for p in spool_dir.iterdir() if p.is_dir()):
        try:
            day = date.fromisoformat(day_dir.name)
        except ValueError:
            continue
        if day >= today:
            continue
        parts = sorted(day_dir.glob("*.parquet"))
        out = spool_dir / f"{day.isoformat()}.parquet"
        if parts:
            sources = [str(p) for p in parts]
            if out.exists():
                sources.append(str(out))
            con = duckdb.connect(":memory:")
            try:
                con.execute("SET TimeZone = 'UTC'")
                listing = ", ".join(_sql_str(s) for s in sources)
                _copy_out(
                    con,
                    f"SELECT DISTINCT ON (camera_id, ts, class) {COLUMNS} "
                    f"FROM read_parquet([{listing}]) ORDER BY ts, camera_id, class",
                    out,
                )
            finally:
                con.close()
            done.append(out)
        shutil.rmtree(day_dir, ignore_errors=True)
    return done


def prune(spool_dir: Path, today: date, keep_days: int) -> list[Path]:
    """Delete compacted days older than `keep_days` (today counts as day 1)."""
    removed: list[Path] = []
    if not spool_dir.is_dir() or keep_days <= 0:
        return removed
    cutoff = today - timedelta(days=keep_days - 1)
    for f in spool_dir.glob("*.parquet"):
        try:
            day = date.fromisoformat(f.stem)
        except ValueError:
            continue
        if day < cutoff:
            f.unlink(missing_ok=True)
            removed.append(f)
    return removed
