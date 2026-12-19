"""Static GTFS warm-up regressions from prod (2026-12-19).

`mta_subway_stops` and `mta_elevator_outages` stayed "never_fetched" for the life of the
process while the box was starved:

* the warmer cancelled the stops refresh after 60 s, but the parse runs in a worker thread
  that cancellation cannot stop, so every retry started another parse of the same zip
  (and the elevator feed's station index started yet another);
* a cancelled download left the raw-bytes cache's 24 h rate-limit stamp behind, so the next
  attempt would sleep for a day while holding the per-URL lock.

Replays the recorded trimmed bundle (`tests/fixtures/transit/gtfs_subway_trimmed.zip`).
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

import nyc_live.feeds.transit as transit_mod
from nyc_live.config import Settings
from nyc_live.contracts import FeedName
from nyc_live.feeds.transit import (
    StaticGtfsParse,
    SubwayStopsAdapter,
    parse_static_gtfs,
    raw_cache,
    reset_raw_cache,
)
from nyc_live.http import make_client

FIXTURE = Path(__file__).parent.parent / "fixtures" / "transit" / "gtfs_subway_trimmed.zip"


@pytest.fixture(autouse=True)
def _fresh_raw_cache() -> Iterator[None]:
    reset_raw_cache()
    yield
    reset_raw_cache()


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


async def test_cancelled_download_does_not_lock_out_the_next_attempt(
    settings: Settings, client: httpx.AsyncClient, mock: respx.MockRouter
) -> None:
    body = FIXTURE.read_bytes()
    calls = 0

    async def slow_then_fast(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(30)  # cancelled long before this returns
        return httpx.Response(200, content=body)

    mock.get(settings.mta_static_gtfs_url).mock(side_effect=slow_then_fast)
    adapter = SubwayStopsAdapter(client=client, settings=settings)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(adapter.fetch(), timeout=0.05)
    # Before the fix this waited out the 24 h cadence floor stamped by the cancelled try.
    snap = await asyncio.wait_for(adapter.fetch(), timeout=5)
    assert snap.records and calls == 2


async def test_stops_and_station_index_share_one_parse(
    settings: Settings,
    client: httpx.AsyncClient,
    mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock.get(settings.mta_static_gtfs_url).mock(
        return_value=httpx.Response(200, content=FIXTURE.read_bytes())
    )
    parses = 0

    def counting(body: bytes, *, feed: FeedName, url: str) -> StaticGtfsParse:
        nonlocal parses
        parses += 1
        return parse_static_gtfs(body, feed=feed, url=url)

    monkeypatch.setattr(transit_mod, "parse_static_gtfs", counting)
    a = SubwayStopsAdapter(client=client, settings=settings)
    b = SubwayStopsAdapter(client=client, settings=settings)  # e.g. the elevator index's
    first, second = await asyncio.gather(a.fetch(), b.fetch())
    third = await a.fetch()
    assert parses == 1
    assert first.records == second.records == third.records


async def test_cancelled_caller_does_not_restart_a_running_parse(
    settings: Settings,
    client: httpx.AsyncClient,
    mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock.get(settings.mta_static_gtfs_url).mock(
        return_value=httpx.Response(200, content=FIXTURE.read_bytes())
    )
    started = 0
    release = threading.Event()

    def slow(body: bytes, *, feed: FeedName, url: str) -> StaticGtfsParse:
        nonlocal started
        started += 1
        release.wait(10)
        return parse_static_gtfs(body, feed=feed, url=url)

    monkeypatch.setattr(transit_mod, "parse_static_gtfs", slow)
    adapter = SubwayStopsAdapter(client=client, settings=settings)

    with pytest.raises(TimeoutError):  # the warmer giving up on a slow parse
        await asyncio.wait_for(adapter.fetch(), timeout=0.05)
    retry = asyncio.create_task(adapter.fetch())
    await asyncio.sleep(0.05)
    assert started == 1  # the retry joined the running parse instead of starting another
    release.set()
    snap = await asyncio.wait_for(retry, timeout=5)
    assert snap.records and started == 1


async def test_failed_parse_is_not_cached(
    settings: Settings,
    client: httpx.AsyncClient,
    mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock.get(settings.mta_static_gtfs_url).mock(
        return_value=httpx.Response(200, content=FIXTURE.read_bytes())
    )
    outcomes: list[Any] = [RuntimeError("transient"), None]

    def flaky(body: bytes, *, feed: FeedName, url: str) -> StaticGtfsParse:
        exc = outcomes.pop(0)
        if exc is not None:
            raise exc
        return parse_static_gtfs(body, feed=feed, url=url)

    monkeypatch.setattr(transit_mod, "parse_static_gtfs", flaky)
    adapter = SubwayStopsAdapter(client=client, settings=settings)
    with pytest.raises(RuntimeError):
        await adapter.fetch()
    assert raw_cache().peek(settings.mta_static_gtfs_url) is not None  # bytes kept
    snap = await adapter.fetch()
    assert snap.records
