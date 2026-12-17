"""WeatherAdapter hourly forecast (contracts 0.2.0 ``WeatherReport.hourly``).

Replays the real Central Park chain from tests/fixtures/civic/ plus
``weather_hourly_central_park.json``: a real ``/gridpoints/OKX/34,45/forecast/hourly``
response served at ``date: Thu, 17 Dec 2026 19:18:04 GMT``, trimmed to its first 30 of
156 periods. Its first period (18:00-19:00 UTC) had already ended when it was served,
which is the real "ended period" case. See RECORD.md.
"""

from __future__ import annotations

import copy
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from nyc_live.config import Settings
from nyc_live.contracts import FeedName, now_utc
from nyc_live.feeds.civic import WeatherAdapter
from nyc_live.feeds.weather import (
    DEFAULT_LOCATIONS,
    HOURLY_PERIODS,
    Location,
    parse_hourly,
    parse_wind_speed_kmh,
)
from nyc_live.http import make_client

FIXTURES = Path(__file__).parent.parent / "fixtures" / "civic"
CENTRAL_PARK = DEFAULT_LOCATIONS[0]

# The HTTP Date header of the recorded hourly response.
SERVED_AT = datetime(2026, 12, 17, 19, 18, 4, tzinfo=UTC)


def _load(name: str) -> Any:
    path = FIXTURES / name
    if not path.exists():
        pytest.skip(f"fixture not recorded yet: {path}")
    return json.loads(path.read_text())


def _hourly() -> dict[str, Any]:
    return _load("weather_hourly_central_park.json")


def _f_to_c(f: float) -> float:
    return round((f - 32.0) * 5.0 / 9.0, 1)


# ---------------------------------------------------------------------------
# parse_hourly (pure)
# ---------------------------------------------------------------------------


def test_parse_hourly_skips_ended_period_and_caps_at_24() -> None:
    body = _hourly()
    raw = body["properties"]["periods"]
    assert len(raw) == 30
    first_end = datetime.fromisoformat(raw[0]["endTime"])
    assert first_end <= SERVED_AT  # really ended when NWS served it

    out = parse_hourly(body, SERVED_AT)

    assert len(out) == HOURLY_PERIODS == 24
    assert out[0].start == datetime.fromisoformat(raw[1]["startTime"])
    assert all(p.end > SERVED_AT for p in out)
    assert [p.start for p in out] == sorted(p.start for p in out)
    assert out[-1].start == datetime.fromisoformat(raw[24]["startTime"])


def test_parse_hourly_in_progress_period_is_kept() -> None:
    body = _hourly()
    raw = body["properties"]["periods"]
    mid_second = datetime.fromisoformat(raw[1]["startTime"]) + timedelta(minutes=30)
    out = parse_hourly(body, mid_second)
    assert out[0].start == datetime.fromisoformat(raw[1]["startTime"])


def test_parse_hourly_all_ended_is_empty() -> None:
    body = _hourly()
    last_end = datetime.fromisoformat(body["properties"]["periods"][-1]["endTime"])
    assert parse_hourly(body, last_end) == []


def test_parse_hourly_units_match_upstream_values() -> None:
    body = _hourly()
    raw = body["properties"]["periods"][1]
    assert raw["temperatureUnit"] == "F"
    assert raw["dewpoint"]["unitCode"] == "wmoUnit:degC"
    assert raw["relativeHumidity"]["unitCode"] == "wmoUnit:percent"
    assert raw["probabilityOfPrecipitation"]["unitCode"] == "wmoUnit:percent"

    p = parse_hourly(body, SERVED_AT)[0]

    assert p.temperature_c == _f_to_c(raw["temperature"])  # 42 F -> 5.6 C
    assert p.dewpoint_c == raw["dewpoint"]["value"]
    assert p.humidity_pct == raw["relativeHumidity"]["value"]
    assert p.precip_probability_pct == raw["probabilityOfPrecipitation"]["value"]
    assert raw["windSpeed"] == "3 mph"
    assert p.wind_speed_kmh == pytest.approx(3 * 1.609344, abs=1e-3)
    assert p.wind_direction == raw["windDirection"]
    assert p.short_forecast == raw["shortForecast"]
    assert p.is_daytime is raw["isDaytime"]
    assert p.start.utcoffset() is not None


def test_parse_hourly_nulls_stay_none() -> None:
    # In-test mutation of a real period: NWS sends null quantities; never fill them.
    body = copy.deepcopy(_hourly())
    raw = body["properties"]["periods"][1]
    raw["temperature"] = None
    raw["dewpoint"]["value"] = None
    raw["relativeHumidity"] = None
    raw["probabilityOfPrecipitation"]["value"] = None
    raw["windSpeed"] = None
    raw["windDirection"] = ""
    p = parse_hourly(body, SERVED_AT)[0]
    assert p.temperature_c is None
    assert p.dewpoint_c is None
    assert p.humidity_pct is None
    assert p.precip_probability_pct is None
    assert p.wind_speed_kmh is None
    assert p.wind_direction is None


def test_parse_hourly_unknown_unit_raises() -> None:
    body = copy.deepcopy(_hourly())
    body["properties"]["periods"][1]["dewpoint"]["unitCode"] = "wmoUnit:furlong"
    with pytest.raises(ValueError, match="unknown unit"):
        parse_hourly(body, SERVED_AT)


# ---------------------------------------------------------------------------
# wind strings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "mph"),
    [
        # Every form below was served live by api.weather.gov on 2026-12-17 (hourly:
        # "N mph"; 12 h forecast for OKX/34,45 and OKX/43,38: "N to M mph").
        ("0 mph", 0),
        ("3 mph", 3),
        ("17 mph", 17),
        ("5 to 10 mph", 10),  # a range reports its upper bound
        ("18 to 26 mph", 26),
    ],
)
def test_parse_wind_speed_real_forms(raw: str, mph: float) -> None:
    assert parse_wind_speed_kmh(raw) == pytest.approx(mph * 1.609344, abs=1e-3)


def test_parse_wind_speed_other_units() -> None:
    assert parse_wind_speed_kmh("10 km/h") == 10.0
    assert parse_wind_speed_kmh("10 kt") == pytest.approx(18.52)


@pytest.mark.parametrize("raw", [None, "", "Calm", "10", "fast mph", "5 - 10 mph", 7, "10 m/s"])
def test_parse_wind_speed_unparseable_is_none(raw: object) -> None:
    assert parse_wind_speed_kmh(raw) is None


# ---------------------------------------------------------------------------
# adapter replay
# ---------------------------------------------------------------------------


def _adapter(settings: Settings) -> tuple[WeatherAdapter, httpx.AsyncClient]:
    client = make_client(settings)
    adapter = WeatherAdapter(client=client, settings=settings)
    adapter.backoff_s = 0.0
    adapter.locations = (CENTRAL_PARK,)
    return adapter, client


def _mock_chain(
    mock: respx.MockRouter,
    settings: Settings,
    loc: Location,
    *,
    points: dict[str, Any] | None = None,
    hourly: httpx.Response | None = None,
) -> dict[str, Any]:
    if points is None:
        points = _load("weather_points_central_park.json")
    assert points is not None
    stations = _load("weather_stations_central_park.json")
    base = settings.weather_base
    station_id = stations["features"][0]["properties"]["stationIdentifier"]
    mock.get(f"{base}/points/{loc.lat:.4f},{loc.lon:.4f}").mock(
        return_value=httpx.Response(200, json=points)
    )
    mock.get(points["properties"]["observationStations"]).mock(
        return_value=httpx.Response(200, json=stations)
    )
    mock.get(f"{base}/stations/{station_id}/observations/latest").mock(
        return_value=httpx.Response(200, json=_load("weather_observation_latest.json"))
    )
    mock.get(points["properties"]["forecast"]).mock(
        return_value=httpx.Response(200, json=_load("weather_forecast.json"))
    )
    mock.get(f"{base}/alerts/active?point={loc.lat:.4f},{loc.lon:.4f}").mock(
        return_value=httpx.Response(200, json=_load("weather_alerts_central_park.json"))
    )
    hourly_url = points["properties"].get("forecastHourly")
    if hourly_url:
        mock.get(hourly_url).mock(
            return_value=hourly if hourly is not None else httpx.Response(200, json=_hourly())
        )
    return points


@pytest.fixture
def served_now(monkeypatch: pytest.MonkeyPatch) -> datetime:
    monkeypatch.setattr("nyc_live.feeds.weather.now_utc", lambda: SERVED_AT)
    return SERVED_AT


async def test_replay_hourly_fills_report(settings: Settings, served_now: datetime) -> None:
    adapter, client = _adapter(settings)
    async with client, respx.mock(assert_all_called=True) as mock:
        points = _mock_chain(mock, settings, CENTRAL_PARK)
        snap = await adapter.fetch()
    assert points["properties"]["forecastHourly"].endswith("/gridpoints/OKX/34,45/forecast/hourly")
    (report,) = snap.records
    assert len(report.hourly) == 24
    assert report.hourly[0].end > served_now
    assert report.forecast  # the 12 h forecast is untouched


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(503, text="Service Unavailable"),
        httpx.Response(404, text="Not Found"),
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, json={"properties": {"periods": "nope"}}),
    ],
    ids=["503", "404", "non-json", "bad-shape"],
)
async def test_hourly_failure_is_isolated_to_hourly(
    settings: Settings,
    served_now: datetime,
    caplog: pytest.LogCaptureFixture,
    failure: httpx.Response,
) -> None:
    adapter, client = _adapter(settings)
    with caplog.at_level(logging.WARNING, logger="nyc_live.feeds.weather"):
        async with client, respx.mock() as mock:
            _mock_chain(mock, settings, CENTRAL_PARK, hourly=failure)
            snap = await adapter.fetch()
    (report,) = snap.records
    assert report.hourly == []
    assert report.forecast
    assert report.observation.observed_at.tzinfo is not None
    assert any("hourly" in rec.message and "hourly=[]" in rec.message for rec in caplog.records)


async def test_points_without_forecast_hourly_gives_empty_hourly(
    settings: Settings, served_now: datetime, caplog: pytest.LogCaptureFixture
) -> None:
    # In-test mutation of the real /points body: drop the forecastHourly link.
    points = copy.deepcopy(_load("weather_points_central_park.json"))
    del points["properties"]["forecastHourly"]
    adapter, client = _adapter(settings)
    with caplog.at_level(logging.WARNING, logger="nyc_live.feeds.weather"):
        async with client, respx.mock(assert_all_called=True) as mock:
            _mock_chain(mock, settings, CENTRAL_PARK, points=points)
            snap = await adapter.fetch()
    assert snap.records[0].hourly == []
    assert any("no forecastHourly" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# live
# ---------------------------------------------------------------------------


@pytest.mark.live
async def test_live_weather_hourly(settings: Settings) -> None:
    async with make_client(settings) as client:
        snap = await WeatherAdapter(client=client, settings=settings).fetch()
    assert snap.feed is FeedName.WEATHER
    now = now_utc()
    with_hourly = [r for r in snap.records if r.hourly]
    assert with_hourly, "no station got an hourly forecast"
    for r in with_hourly:
        assert 1 <= len(r.hourly) <= HOURLY_PERIODS
        assert all(p.end > now - timedelta(minutes=5) for p in r.hourly)
        assert [p.start for p in r.hourly] == sorted(p.start for p in r.hourly)
        # first kept period starts no later than ~1 h from now
        assert r.hourly[0].start <= now + timedelta(hours=1)
        for p in r.hourly:
            if p.temperature_c is not None:
                assert -40 < p.temperature_c < 50
            if p.precip_probability_pct is not None:
                assert 0 <= p.precip_probability_pct <= 100
