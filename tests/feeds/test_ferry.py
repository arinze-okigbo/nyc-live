"""Offline tests for the NYC Ferry adapter.

The realtime bodies are the complete responses recorded 2026-12-17 19:16 UTC (24 trip
updates, 18 vehicle positions); the static zip is the real bundle trimmed to the rows those
reference (see tests/fixtures/transit/ferry/RECORD.md). The `*-header-only.pb` fixtures are
the same real responses with every entity removed, keeping the real header.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx

from nyc_live.config import Settings
from nyc_live.contracts import (
    DEFAULT_TTL,
    ErrorKind,
    FeedAdapter,
    FeedName,
    FeedUnavailable,
    TransitAgency,
)
from nyc_live.feeds.ferry import NycFerryAdapter, ferry_url
from nyc_live.feeds.rail import reset_static_cache
from nyc_live.feeds.transit import reset_raw_cache
from nyc_live.http import make_client

FIXTURES = Path(__file__).parent.parent / "fixtures" / "transit" / "ferry"
HEADER_TS = 1797534969  # both feeds, 2026-12-17 19:16:09 UTC (14:16 ET)


def _fx(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture(autouse=True)
def _fresh_caches() -> Iterator[None]:
    reset_raw_cache()
    reset_static_cache()
    yield
    reset_raw_cache()
    reset_static_cache()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        NYC_LIVE_DATA_DIR=tmp_path / "data",
        NYC_LIVE_HTTP_RETRIES=0,
        NYC_LIVE_USER_AGENT="nyc-live-tests/0.1 (https://github.com/arinze-okigbo/nyc-live)",
    )


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(settings) as c:
        yield c


@pytest.fixture
def mock() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        yield router


def _mock_ferry(
    mock: respx.MockRouter,
    settings: Settings,
    *,
    tu: httpx.Response | None = None,
    vp: httpx.Response | None = None,
) -> dict[str, respx.Route]:
    base = settings.nyc_ferry_gtfs_rt_base
    return {
        "tu": mock.get(ferry_url(base, "tripupdate")).mock(
            return_value=tu or httpx.Response(200, content=_fx("tripupdate.pb"))
        ),
        "vp": mock.get(ferry_url(base, "vehicleposition")).mock(
            return_value=vp or httpx.Response(200, content=_fx("vehicleposition.pb"))
        ),
        "static": mock.get(settings.nyc_ferry_static_gtfs_url).mock(
            return_value=httpx.Response(200, content=_fx("nycferry_gtfs_trimmed.zip"))
        ),
    }


def test_adapter_satisfies_protocol(client: httpx.AsyncClient, settings: Settings) -> None:
    adapter = NycFerryAdapter(client=client, settings=settings)
    assert isinstance(adapter, FeedAdapter)
    assert adapter.name is FeedName.NYC_FERRY
    assert adapter.ttl == DEFAULT_TTL[FeedName.NYC_FERRY]
    assert adapter.is_configured()


async def test_ferry_replay_merges_on_trip_id_and_joins_static(
    mock: respx.MockRouter,
    client: httpx.AsyncClient,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    routes = _mock_ferry(mock, settings)
    with caplog.at_level(logging.INFO, logger="nyc_live.feeds.ferry"):
        snap = await NycFerryAdapter(client=client, settings=settings).fetch()

    assert snap.feed is FeedName.NYC_FERRY
    assert snap.upstream_generated_at == datetime.fromtimestamp(HEADER_TS, UTC)
    assert snap.stale_after == snap.fetched_at + DEFAULT_TTL[FeedName.NYC_FERRY]
    # 24 trip updates; all 13 vehicles that carry a trip_id match one of them
    assert len(snap.records) == 24
    # 5 vehicles have an empty trip_id (boats between trips): dropped and counted
    assert "dropped 5 vehicle/trip entities with no trip_id" in caplog.text
    assert all(t.agency is TransitAgency.NYC_FERRY for t in snap.records)
    # upstream route_id is empty on every trip update; static trips.txt supplies it
    assert all(t.route_id and t.route_name for t in snap.records)
    assert all(t.headsign for t in snap.records)
    # NYC Ferry publishes no per-stop delay
    assert all(s.delay_s is None for t in snap.records for s in t.stop_times)
    assert all(s.stop_name for t in snap.records for s in t.stop_times)
    assert sum(t.lat is not None for t in snap.records) == 13

    t185 = next(t for t in snap.records if t.trip_id == "185")
    assert t185.route_id == "ER"
    assert t185.route_name == "East River"
    assert t185.vehicle_id == "5"
    assert t185.lat is not None and t185.lon is not None
    assert t185.position_at is not None
    assert routes["static"].call_count == 1


async def test_ferry_trip_update_without_vehicle_has_no_position(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    _mock_ferry(mock, settings)
    snap = await NycFerryAdapter(client=client, settings=settings).fetch()
    t187 = next(t for t in snap.records if t.trip_id == "187")  # its boat (24) has no trip_id
    assert t187.lat is None and t187.lon is None
    assert t187.vehicle_status is None
    assert t187.position_at is None
    assert t187.vehicle_id == "24"  # from the trip update's own vehicle descriptor


async def test_ferry_empty_feed_during_scheduled_service_raises(
    mock: respx.MockRouter,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the recorded time (14:16 ET Thursday): the static schedule has these trips under way
    monkeypatch.setattr(
        "nyc_live.feeds.ferry.now_utc", lambda: datetime.fromtimestamp(HEADER_TS, UTC)
    )
    _mock_ferry(
        mock,
        settings,
        tu=httpx.Response(200, content=_fx("tripupdate-header-only.pb")),
        vp=httpx.Response(200, content=_fx("vehicleposition-header-only.pb")),
    )
    with pytest.raises(FeedUnavailable) as ei:
        await NycFerryAdapter(client=client, settings=settings).fetch()
    assert ei.value.kind is ErrorKind.UPSTREAM_PARSE
    assert "static GTFS schedules" in ei.value.message


async def test_ferry_empty_feed_with_no_scheduled_service_is_genuine(
    mock: respx.MockRouter,
    client: httpx.AsyncClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 03:00 ET Friday: nothing in the (trimmed, afternoon-only) schedule is under way
    monkeypatch.setattr(
        "nyc_live.feeds.ferry.now_utc", lambda: datetime(2026, 12, 18, 8, 0, tzinfo=UTC)
    )
    _mock_ferry(
        mock,
        settings,
        tu=httpx.Response(200, content=_fx("tripupdate-header-only.pb")),
        vp=httpx.Response(200, content=_fx("vehicleposition-header-only.pb")),
    )
    with caplog.at_level(logging.INFO, logger="nyc_live.feeds.ferry"):
        snap = await NycFerryAdapter(client=client, settings=settings).fetch()
    assert snap.records == []
    assert snap.upstream_generated_at == datetime.fromtimestamp(HEADER_TS, UTC)
    assert "static GTFS schedules none now" in caplog.text


@pytest.mark.parametrize("which", ["tu", "vp"])
async def test_ferry_404_is_fatal_not_found(
    which: str, mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    _mock_ferry(mock, settings, **{which: httpx.Response(404)})
    with pytest.raises(FeedUnavailable) as ei:
        await NycFerryAdapter(client=client, settings=settings).fetch()
    assert ei.value.kind is ErrorKind.NOT_FOUND
    assert ei.value.upstream_status == 404


async def test_ferry_one_feed_down_is_not_partial(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    _mock_ferry(mock, settings, vp=httpx.Response(503))
    with pytest.raises(FeedUnavailable) as ei:
        await NycFerryAdapter(client=client, settings=settings).fetch()
    assert ei.value.kind is ErrorKind.UPSTREAM_HTTP
    assert "vehicleposition" in ei.value.message
