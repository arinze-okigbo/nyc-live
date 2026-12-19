"""cli.main: argument parsing, exit codes and JSON output. Offline; services patched."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from nyc_collect import cli
from nyc_collect.backfill import BackfillReport
from nyc_collect.cli import main, parse_duration
from nyc_collect.runner import TickReport
from nyc_live.config import Settings
from nyc_live.store import Store

T0 = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


class FakeServices:
    closed = False

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def patched(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> FakeServices:
    fake = FakeServices()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "build_services", lambda s, store=None: fake)
    return fake


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("90", 90), ("30s", 30), ("5m", 300), ("2h", 7200), ("1.5h", 5400), (" 10M ", 600)],
)
def test_parse_duration_ok(text: str, seconds: float) -> None:
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "abc", "5x", "-5m", "m5", "1d", "5 m", "1h30m"])
def test_parse_duration_bad(text: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        parse_duration(text)


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "--duration", "soon"],
        ["run", "--interval", "5d"],
        ["backfill", "--end", "09/08/2026"],
        ["backfill", "--weeks", "x"],
        ["nope"],
        [],
    ],
)
def test_bad_arguments_exit_2(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == 2
    assert capsys.readouterr().err  # argparse explains itself


def test_run_interval_under_60s_is_exit_2(
    patched: FakeServices, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["run", "--duration", "10m", "--interval", "30s"]) == 2
    assert "interval_s" in capsys.readouterr().out
    assert patched.closed


def test_run_parses_and_reports(
    patched: FakeServices, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    async def fake_run(
        services: Any, store: Store, *, duration_s: float, interval_s: float
    ) -> list[TickReport]:
        seen.update(duration_s=duration_s, interval_s=interval_s, writable=not store.read_only)
        return [TickReport(started_at=T0, metric_rows=3)]

    monkeypatch.setattr(cli, "run", fake_run)
    assert main(["run", "--duration", "2h", "--interval", "5m"]) == 0
    assert seen == {"duration_s": 7200.0, "interval_s": 300.0, "writable": True}
    out = json.loads(capsys.readouterr().out)
    assert out["ticks"] == 1 and out["reports"][0]["metric_rows"] == 3
    assert patched.closed


def test_run_exits_nonzero_when_every_tick_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run(*a: Any, **k: Any) -> list[TickReport]:
        return [TickReport(started_at=T0, failures={"metrics:x": "down"})]

    monkeypatch.setattr(cli, "run", fake_run)
    assert main(["run"]) == 1


@pytest.mark.parametrize(("failures", "code"), [({}, 0), ({"events:x": "down"}, 0), ("all", 1)])
def test_once_prints_json_and_exit_code(
    failures: Any,
    code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if failures == "all":
        rep = TickReport(started_at=T0, failures={"metrics:x": "down"})
    else:
        rep = TickReport(started_at=T0, metric_rows=5, failures=failures)

    async def fake_collect(services: Any, store: Store) -> TickReport:
        return rep

    monkeypatch.setattr(cli, "collect_once", fake_collect)
    assert main(["once"]) == code
    out = json.loads(capsys.readouterr().out)
    assert out["started_at"] == T0.isoformat() and out["metric_rows"] == rep.metric_rows


def test_backfill_args_forwarded(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    async def fake_backfill(
        client: Any, settings: Settings, store: Store, *, weeks: int, end: date | None
    ) -> BackfillReport:
        seen.update(weeks=weeks, end=end)
        return BackfillReport(metric_rows={"nyc311.requests": 7}, days=[date(2026, 9, 1)])

    monkeypatch.setattr("nyc_collect.backfill.backfill", fake_backfill)
    assert main(["backfill", "--weeks", "3", "--end", "2026-09-08"]) == 0
    assert seen == {"weeks": 3, "end": date(2026, 9, 8)}
    out = json.loads(capsys.readouterr().out)
    assert out["metric_rows"] == {"nyc311.requests": 7} and out["days"] == ["2026-09-01"]


def test_backfill_exit_1_when_nothing_written(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_backfill(*a: Any, **k: Any) -> BackfillReport:
        return BackfillReport(failures={"nyc311": "HTTP 500"})

    monkeypatch.setattr("nyc_collect.backfill.backfill", fake_backfill)
    assert main(["backfill"]) == 1


def test_retention_default_and_explicit_archive_dir(
    settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["retention"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["archive_dir"] == str(settings.archive_dir)

    explicit = tmp_path / "elsewhere"
    assert main(["retention", "--archive-dir", str(explicit)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["archive_dir"] == str(explicit)
    assert set(out["deleted"]) >= {"subway_positions", "metric_samples"}


def test_status_counts_and_newest(settings: Settings, capsys: pytest.CaptureFixture[str]) -> None:
    with Store(settings.duckdb_path) as s:
        s.insert_rows(
            "bike_station_status",
            ("station_id", "ts"),
            [("a", T0), ("b", T0.replace(hour=13))],
        )
    assert main(["status"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["bike_station_status"]["rows"] == 2
    assert out["bike_station_status"]["newest"].startswith("2026-09-08T13:00:00")
    assert out["subway_positions"] == {"rows": 0, "newest": None, "time_column": "ts"}
    assert set(out) == {
        "subway_positions",
        "bike_station_status",
        "weather_observations",
        "service_requests_311",
        "metric_samples",
        "city_events_log",
    }
