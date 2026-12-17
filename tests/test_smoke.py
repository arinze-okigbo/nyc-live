"""Offline pins for `just smoke` exit semantics: skips are not failures, real faults are."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nyc_live import smoke
from nyc_live.contracts import (
    ErrorKind,
    FeedName,
    FeedNotConfigured,
    FeedUnavailable,
    Snapshot,
    WeatherReport,
)


class _Fake:
    def __init__(self, name: FeedName, *, configured: bool = True, outcome: Any = None) -> None:
        self.name = name
        self._configured = configured
        self._outcome = outcome

    def is_configured(self) -> bool:
        return self._configured

    async def fetch(self) -> Snapshot[WeatherReport]:
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        now = datetime(2026, 12, 17, 18, 0, tzinfo=UTC)
        return Snapshot[WeatherReport](
            feed=self.name,
            fetched_at=now,
            stale_after=now + timedelta(minutes=5),
            source_url="https://example.invalid/feed",
            records=[],
        )


def _run(monkeypatch: pytest.MonkeyPatch, adapters: list[_Fake]) -> int:
    monkeypatch.setattr(smoke, "load_adapters", lambda client, settings: adapters)
    return asyncio.run(smoke.run())


def test_unconfigured_and_not_configured_errors_are_skips(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    adapters = [
        _Fake(FeedName.WEATHER),
        _Fake(FeedName.MTA_BUS, configured=False),
        _Fake(
            FeedName.NY511_CAMERAS,
            outcome=FeedNotConfigured(FeedName.NY511_CAMERAS, "NY511_API_KEY"),
        ),
    ]
    assert _run(monkeypatch, adapters) == 0
    out = capsys.readouterr().out
    assert "OK    weather" in out
    assert out.count("SKIP") == 2
    assert "FAIL" not in out


def test_a_real_upstream_fault_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fault = FeedUnavailable(FeedName.NY511_EVENTS, "not JSON", kind=ErrorKind.UPSTREAM_PARSE)
    adapters = [_Fake(FeedName.WEATHER), _Fake(FeedName.NY511_EVENTS, outcome=fault)]
    assert _run(monkeypatch, adapters) == 1
    assert "FAIL  ny511_events           upstream_parse not JSON" in capsys.readouterr().out


def test_an_adapter_bug_is_one_fail_line_not_a_crash(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    adapters = [_Fake(FeedName.WEATHER), _Fake(FeedName.CITIBIKE, outcome=KeyError("station_id"))]
    assert _run(monkeypatch, adapters) == 1
    out = capsys.readouterr().out
    assert "OK    weather" in out
    assert "FAIL  citibike               internal KeyError" in out
