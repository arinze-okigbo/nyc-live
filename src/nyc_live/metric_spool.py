"""Lock-free metric spool: `metric_samples` rows as Parquet files on disk.

Same reason as `nyc_live.density_spool`: in production the dashboard holds the DuckDB file
read-only, so nothing in that process can INSERT into `metric_samples`, and no separate
collector runs there. Without rows, every "is this unusual?" answer is honestly
`insufficient_history` forever. The in-dashboard metric sampler drops one small Parquet
part per tick here, and the baseline, history and catalog readers union it with the
table (`Store.metric_relation`). Reading Parquet takes no DuckDB file lock.

Layout (UTC days of the *write*, not of the sample: a daily 311 sample is for yesterday)::

    <spool>/2026-12-18/part-<HHMMSSffffff>-<pid>.parquet   today's ticks
    <spool>/2026-12-17.parquet                             a finished day, compacted

Columns and types are exactly the `metric_samples` DDL. A key (metric, scope_type,
scope_id, ts) can appear in several files and in the table; the relation keeps one row
per key, preferring the table (a real collector) over the spool, and the newest spool
file over older ones. That is the same last-write-wins rule as `upsert_metric_samples`.
"""

from __future__ import annotations

import itertools
import logging
import os
import shutil
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb

from nyc_live.contracts import DUCKDB_SCHEMA

log = logging.getLogger(__name__)

TABLE = "metric_samples"
COLUMNS = "metric, scope_type, scope_id, ts, value, n, borough, nta, source_feed, collector"
KEY = "metric, scope_type, scope_id, ts"

_SEQ = itertools.count()
"""Per-process write sequence: two parts written with the same `at` (a backfill and the
live tick that follows it) get distinct names, and the later write sorts later, so the
newest-file-wins rule stays deterministic."""

_DDL = next(s for s in DUCKDB_SCHEMA if f"CREATE TABLE IF NOT EXISTS {TABLE}" in s)


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _glob(spool_dir: Path) -> str:
    return str(spool_dir / "**" / "*.parquet")


def has_data(spool_dir: Path | None) -> bool:
    if spool_dir is None or not spool_dir.is_dir():
        return False
    return next(spool_dir.rglob("*.parquet"), None) is not None


def relation_sql(spool_dir: Path | None) -> str:
    """The FROM-clause relation readers use: the table, plus the spool when it has files.

    The path is the operator's configured spool directory, never request input; it is
    still quoted as a SQL string literal.
    """
    if not has_data(spool_dir):
        return TABLE
    assert spool_dir is not None
    return (
        f"(SELECT {COLUMNS} FROM ("
        f"SELECT {COLUMNS}, 0 AS _src, '' AS _file FROM {TABLE} UNION ALL "
        f"SELECT {COLUMNS}, 1 AS _src, filename AS _file "
        f"FROM read_parquet({_sql_str(_glob(spool_dir))}, filename = true)"
        f") QUALIFY row_number() OVER (PARTITION BY {KEY} ORDER BY _src, _file DESC) = 1)"
    )


def _copy_out(con: duckdb.DuckDBPyConnection, query: str, out: Path) -> None:
    """COPY to a temp name, then rename: a reader never sees a half-written file."""
    tmp = out.with_name(out.name + ".tmp")
    con.execute(f"COPY ({query}) TO {_sql_str(str(tmp))} (FORMAT parquet)")
    os.replace(tmp, out)


def _row(r: Any) -> tuple[Any, ...]:
    return (
        r.metric, r.scope_type, r.scope_id, r.ts, float(r.value), int(r.n),
        r.borough, r.nta, r.source_feed, r.collector,
    )  # fmt: skip


def write_part(spool_dir: Path, rows: Sequence[Any], *, at: datetime) -> Path | None:
    """Write one tick's rows (MetricSample-like) as a new part under `at`'s UTC day."""
    if not rows:
        return None
    when = at.astimezone(UTC)
    day_dir = spool_dir / when.date().isoformat()
    day_dir.mkdir(parents=True, exist_ok=True)
    out = day_dir / f"part-{when.strftime('%H%M%S%f')}-{next(_SEQ):08d}-{os.getpid()}.parquet"
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET TimeZone = 'UTC'")
        con.execute(_DDL)
        deduped = list({v[:4]: v for v in map(_row, rows)}.values())
        con.executemany(
            f"INSERT OR REPLACE INTO {TABLE} ({COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            deduped,
        )
        _copy_out(con, f"SELECT {COLUMNS} FROM {TABLE} ORDER BY {KEY}", out)
    finally:
        con.close()
    return out


def compact(spool_dir: Path, today: date) -> list[Path]:
    """Fold each finished day's parts into `<day>.parquet` (newest value per key)."""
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
            # An existing compacted file is older than any part, so it sorts first ("" name).
            sources = ([str(out)] if out.exists() else []) + [str(p) for p in parts]
            con = duckdb.connect(":memory:")
            try:
                con.execute("SET TimeZone = 'UTC'")
                listing = ", ".join(_sql_str(s) for s in sources)
                order = "CASE WHEN filename = " + _sql_str(str(out)) + " THEN '' ELSE filename END"
                _copy_out(
                    con,
                    f"SELECT {COLUMNS} FROM read_parquet([{listing}], filename = true) "
                    f"QUALIFY row_number() OVER (PARTITION BY {KEY} ORDER BY {order} DESC) = 1 "
                    f"ORDER BY {KEY}",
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
