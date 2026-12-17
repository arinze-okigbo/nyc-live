"""nyc-collect command line (lane collect-A owns run/retention/status; backfill calls
lane collect-B's `backfill`)."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import nyc_collect.backfill as backfill_mod
from nyc_collect.retention import RETENTION_DAYS, apply_retention
from nyc_collect.runner import TickReport, all_failed, collect_once, run
from nyc_live.config import get_settings
from nyc_live.http import make_client
from nyc_live.services import build_services
from nyc_live.services.registry import open_store_for_reader
from nyc_live.store import HISTORY_TIME_COLUMN, Store

_DURATION = re.compile(r"^(\d+(?:\.\d+)?)([smh]?)$")
_UNIT_S = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0}


def parse_duration(text: str) -> float:
    """'90', '30s', '5m', '2h' -> seconds. Raises ArgumentTypeError on anything else."""
    m = _DURATION.match(text.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError(
            f"invalid duration {text!r}; use seconds or an s/m/h suffix (e.g. 90, 30s, 5m, 2h)"
        )
    return float(m.group(1)) * _UNIT_S[m.group(2)]


def _parse_date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid date {text!r}; use YYYY-MM-DD") from None


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="nyc-collect", description=__doc__)
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="tick on an interval for a duration")
    r.add_argument("--duration", type=parse_duration, default=parse_duration("1h"))
    r.add_argument("--interval", type=parse_duration, default=parse_duration("5m"))

    sub.add_parser("once", help="one tick; prints the TickReport as JSON")

    b = sub.add_parser("backfill", help="Socrata backfill into metric_samples")
    b.add_argument("--weeks", type=int, default=10)
    b.add_argument("--end", type=_parse_date, default=None, help="YYYY-MM-DD (exclusive)")

    rt = sub.add_parser("retention", help="archive to Parquet, then delete past retention")
    rt.add_argument("--archive-dir", type=Path, default=None)

    sub.add_parser("status", help="row counts and newest timestamp per history table")
    return p


def _jsonable(obj: Any) -> Any:
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: _jsonable(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, datetime | date):
        return obj.isoformat()
    if isinstance(obj, Path):
        return str(obj)
    return obj


def _print(obj: Any) -> None:
    print(json.dumps(_jsonable(obj), indent=2, sort_keys=True))  # noqa: T201


async def _cmd_run(duration_s: float, interval_s: float) -> int:
    settings = get_settings()
    store = Store(settings.duckdb_path)
    services = build_services(settings, store=store)
    try:
        reports = await run(services, store, duration_s=duration_s, interval_s=interval_s)
    finally:
        await services.aclose()
        store.close()
    _print({"ticks": len(reports), "reports": reports})
    return 1 if reports and all(all_failed(r) for r in reports) else 0


async def _cmd_once() -> int:
    settings = get_settings()
    store = Store(settings.duckdb_path)
    services = build_services(settings, store=store)
    try:
        report: TickReport = await collect_once(services, store)
    finally:
        await services.aclose()
        store.close()
    _print(report)
    return 1 if all_failed(report) else 0


async def _cmd_backfill(weeks: int, end: date | None) -> int:
    settings = get_settings()
    store = Store(settings.duckdb_path)
    try:
        async with make_client(settings) as client:
            report = await backfill_mod.backfill(client, settings, store, weeks=weeks, end=end)
    finally:
        store.close()
    _print(report)
    return 1 if report.failures and not any(report.metric_rows.values()) else 0


def _cmd_retention(archive_dir: Path | None) -> int:
    settings = get_settings()
    target = archive_dir or settings.archive_dir
    store = Store(settings.duckdb_path)
    try:
        report = apply_retention(store, target, now=datetime.now(UTC))
    finally:
        store.close()
    _print({"archive_dir": target, **dataclasses.asdict(report)})
    return 0


def _cmd_status() -> int:
    settings = get_settings()
    store = open_store_for_reader(settings)
    if store is None:
        _print({"error": f"could not open {settings.duckdb_path}"})
        return 1
    try:
        out: dict[str, Any] = {}
        for table in RETENTION_DAYS:
            col = HISTORY_TIME_COLUMN[table]
            rows = store.execute(f"SELECT count(*), max({col}) FROM {table}")
            n, newest = rows[0]
            out[table] = {"rows": int(n), "newest": newest, "time_column": col}
    finally:
        store.close()
    _print(out)
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse exits on --help and on bad input
        return exc.code if isinstance(exc.code, int) else 1
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        return _dispatch(args)
    except ValueError as exc:  # e.g. run interval < 60 s
        print(f"nyc-collect: {exc}")  # noqa: T201
        return 2


def _dispatch(args: argparse.Namespace) -> int:
    command: str = args.command
    if command == "run":
        return asyncio.run(_cmd_run(args.duration, args.interval))
    if command == "once":
        return asyncio.run(_cmd_once())
    if command == "backfill":
        return asyncio.run(_cmd_backfill(args.weeks, args.end))
    if command == "retention":
        return _cmd_retention(args.archive_dir)
    return _cmd_status()
