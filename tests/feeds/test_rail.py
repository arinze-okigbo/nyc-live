"""Offline tests for the LIRR / Metro-North / commuter-rail-alerts adapters.

Every protobuf and static GTFS body replayed here is a trimmed copy of a real response
recorded 2026-12-17 (see tests/fixtures/transit/rail/RECORD.md): whole entities and
byte-identical CSV lines only. Error paths (404, 5xx) use respx status codes, never bodies
made up to look like an upstream. `test_metro_sanity_box_discards_implausible_position`
feeds literal coordinates to a pure function and says so.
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
    TransitTrip,
    VehicleStatus,
)
from nyc_live.feeds.rail import (
    LIRR_ALERTS_SLUG,
    LIRR_RT_SLUG,
    MNR_ALERTS_SLUG,
    MNR_RT_SLUG,
    CommuterRailAlertsAdapter,
    LirrAdapter,
    MetroNorthAdapter,
    apply_commuter_rail_bbox,
    in_metro_sanity_box,
    mta_feed_url,
    reset_static_cache,
)
from nyc_live.feeds.transit import reset_raw_cache
from nyc_live.http import make_client

FIXTURES = Path(__file__).parent.parent / "fixtures" / "transit" / "rail"
LIRR_HEADER_TS = 1797534971
MNR_HEADER_TS = 1797534963
LIRR_ALERTS_HEADER_TS = 1797518438
MNR_ALERTS_HEADER_TS = 1797527395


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


def _url(settings: Settings, slug: str) -> str:
    return mta_feed_url(settings.mta_gtfs_base, slug)


def _mock_lirr(mock: respx.MockRouter, settings: Settings) -> tuple[respx.Route, respx.Route]:
    rt = mock.get(_url(settings, LIRR_RT_SLUG)).mock(
        return_value=httpx.Response(200, content=_fx("lirr-gtfs-lirr.pb"))
    )
    st = mock.get(settings.lirr_static_gtfs_url).mock(
        return_value=httpx.Response(200, content=_fx("gtfslirr_trimmed.zip"))
    )
    return rt, st


def _mock_mnr(mock: respx.MockRouter, settings: Settings) -> None:
    mock.get(_url(settings, MNR_RT_SLUG)).mock(
        return_value=httpx.Response(200, content=_fx("mnr-gtfs-mnr.pb"))
    )
    mock.get(settings.mnr_static_gtfs_url).mock(
        return_value=httpx.Response(200, content=_fx("gtfsmnr_trimmed.zip"))
    )


def _by_id(trips: list[TransitTrip]) -> dict[str, TransitTrip]:
    return {t.trip_id: t for t in trips}


def test_adapters_satisfy_protocol(client: httpx.AsyncClient, settings: Settings) -> None:
    for cls, feed in (
        (LirrAdapter, FeedName.LIRR),
        (MetroNorthAdapter, FeedName.METRO_NORTH),
        (CommuterRailAlertsAdapter, FeedName.COMMUTER_RAIL_ALERTS),
    ):
        adapter = cls(client=client, settings=settings)
        assert isinstance(adapter, FeedAdapter)
        assert adapter.name is feed
        assert adapter.ttl == DEFAULT_TTL[feed]
        assert adapter.is_configured()


# --- LIRR ------------------------------------------------------------------------------


async def test_lirr_replay_maps_trips_and_drops_non_nyc(
    mock: respx.MockRouter,
    client: httpx.AsyncClient,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _mock_lirr(mock, settings)
    with caplog.at_level(logging.INFO, logger="nyc_live.feeds.rail"):
        snap = await LirrAdapter(client=client, settings=settings).fetch()

    assert snap.feed is FeedName.LIRR
    assert snap.source_url == _url(settings, LIRR_RT_SLUG)
    assert snap.upstream_generated_at == datetime.fromtimestamp(LIRR_HEADER_TS, UTC)
    assert snap.stale_after == snap.fetched_at + DEFAULT_TTL[FeedName.LIRR]
    trips = _by_id(snap.records)
    # GO203_26_93 and GO203_26_74 serve only Suffolk/Nassau stops outside the NYC bbox
    assert set(trips) == {"GO203_26_8", "GO203_26_452_2971_METS", "GO203_26_1752"}
    assert "dropped 2 of 5 trips serving no stop inside the NYC bbox" in caplog.text
    assert all(t.agency is TransitAgency.LIRR for t in snap.records)

    mets = trips["GO203_26_452_2971_METS"]
    assert mets.route_id == "9"
    assert mets.route_name == "Port Washington Branch"
    assert mets.headsign is not None
    assert mets.direction_id is not None
    assert mets.vehicle_id == "7552_452"
    assert mets.vehicle_status is VehicleStatus.STOPPED_AT
    assert mets.current_stop_id == "11"
    assert mets.position_at == datetime.fromtimestamp(1797534913, UTC)
    assert mets.lat == pytest.approx(40.7617, abs=1e-4)
    assert mets.lon == pytest.approx(-73.8018, abs=1e-4)
    first = mets.stop_times[0]
    assert first.stop_id == "349"
    assert first.stop_name == "Grand Central"
    assert first.lat is not None and first.lon is not None
    assert first.track is None


async def test_lirr_delay_present_and_absent(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    _mock_lirr(mock, settings)
    trips = _by_id((await LirrAdapter(client=client, settings=settings).fetch()).records)

    # first stop of the METS train publishes departure.delay = 94 (no arrival block)
    first = trips["GO203_26_452_2971_METS"].stop_times[0]
    assert first.arrival is None
    assert first.departure is not None
    assert first.delay_s == 94
    assert all(s.delay_s is not None for s in trips["GO203_26_452_2971_METS"].stop_times)

    # stop 102 on GO203_26_8 is a NO_DATA update: no times, so no delay -- None, not 0
    no_data = next(s for s in trips["GO203_26_8"].stop_times if s.stop_id == "102")
    assert no_data.arrival is None and no_data.departure is None
    assert no_data.delay_s is None


async def test_lirr_position_outside_nyc_kept_inside_metro_box(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    _mock_lirr(mock, settings)
    trips = _by_id((await LirrAdapter(client=client, settings=settings).fetch()).records)
    montauk = trips["GO203_26_8"]  # reported near Montauk, serves at least one NYC stop
    assert montauk.lat == pytest.approx(40.9799, abs=1e-4)
    assert montauk.lon == pytest.approx(-72.1228, abs=1e-4)


def test_metro_sanity_box_discards_implausible_position() -> None:
    """Pure-function test with literal coordinates (no upstream has produced this case)."""
    assert in_metro_sanity_box(40.98, -72.12)  # Montauk
    assert in_metro_sanity_box(41.71, -73.94)  # Poughkeepsie
    assert not in_metro_sanity_box(38.90, -77.04)  # Washington DC
    nyc_stop = {"stop_id": "349", "lat": 40.7553, "lon": -73.9754}
    implausible = TransitTrip.model_validate(
        {
            "agency": "lirr",
            "trip_id": "unit-test",
            "lat": 38.90,
            "lon": -77.04,
            "stop_times": [nyc_stop],
        }
    )
    kept, stats = apply_commuter_rail_bbox([implausible])
    assert len(kept) == 1
    assert kept[0].lat is None and kept[0].lon is None
    assert stats.position_discarded == 1


async def test_lirr_header_only_feed_is_upstream_fault(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    mock.get(_url(settings, LIRR_RT_SLUG)).mock(
        return_value=httpx.Response(200, content=_fx("lirr-gtfs-lirr-header-only.pb"))
    )
    mock.get(settings.lirr_static_gtfs_url).mock(
        return_value=httpx.Response(200, content=_fx("gtfslirr_trimmed.zip"))
    )
    with pytest.raises(FeedUnavailable) as ei:
        await LirrAdapter(client=client, settings=settings).fetch()
    assert ei.value.kind is ErrorKind.UPSTREAM_PARSE
    assert "zero trips" in ei.value.message


async def test_lirr_404_is_fatal_not_found(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    mock.get(_url(settings, LIRR_RT_SLUG)).mock(return_value=httpx.Response(404))
    mock.get(settings.lirr_static_gtfs_url).mock(
        return_value=httpx.Response(200, content=_fx("gtfslirr_trimmed.zip"))
    )
    with pytest.raises(FeedUnavailable) as ei:
        await LirrAdapter(client=client, settings=settings).fetch()
    assert ei.value.kind is ErrorKind.NOT_FOUND
    assert ei.value.upstream_status == 404
    assert LIRR_RT_SLUG in ei.value.message


async def test_static_404_is_fatal_not_found(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    mock.get(_url(settings, LIRR_RT_SLUG)).mock(
        return_value=httpx.Response(200, content=_fx("lirr-gtfs-lirr.pb"))
    )
    mock.get(settings.lirr_static_gtfs_url).mock(return_value=httpx.Response(404))
    with pytest.raises(FeedUnavailable) as ei:
        await LirrAdapter(client=client, settings=settings).fetch()
    assert ei.value.kind is ErrorKind.NOT_FOUND
    assert ei.value.url == settings.lirr_static_gtfs_url


async def test_lirr_cache_serves_within_ttl(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    rt, st = _mock_lirr(mock, settings)
    adapter = LirrAdapter(client=client, settings=settings)
    a = await adapter.fetch()
    b = await adapter.fetch()
    assert rt.call_count == 1
    assert st.call_count == 1
    assert a.fetched_at == b.fetched_at


# --- Metro-North -----------------------------------------------------------------------


async def test_mnr_replay_pairs_per_entity_and_position_absent_is_none(
    mock: respx.MockRouter,
    client: httpx.AsyncClient,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _mock_mnr(mock, settings)
    with caplog.at_level(logging.INFO, logger="nyc_live.feeds.rail"):
        snap = await MetroNorthAdapter(client=client, settings=settings).fetch()

    assert snap.feed is FeedName.METRO_NORTH
    assert snap.upstream_generated_at == datetime.fromtimestamp(MNR_HEADER_TS, UTC)
    trips = _by_id(snap.records)
    # 3297239 (train 1734, New Canaan branch) serves no stop inside the NYC bbox
    assert "3297239" not in trips
    assert {"3296955", "3296997", "3297001"} <= set(trips)
    assert "trips serving no stop inside the NYC bbox" in caplog.text
    assert all(t.agency is TransitAgency.METRO_NORTH for t in snap.records)

    # train 1244: vehicle entity without position/status -> None, never 0.0
    t1244 = trips["3296955"]
    assert t1244.vehicle_id == "1244"
    assert t1244.lat is None and t1244.lon is None
    assert t1244.vehicle_status is None
    assert t1244.position_at is None
    # realtime trip_id is not a static trip_id; headsign comes via the train number
    assert t1244.headsign == "Harrison"
    assert t1244.direction_id == 0
    assert t1244.route_name == "New Haven"

    # train 1336 publishes a real position inside NYC
    t1336 = trips["3297001"]
    assert t1336.lat is not None and t1336.lon is not None
    assert t1336.vehicle_status is not None
    assert t1336.position_at == datetime.fromtimestamp(MNR_HEADER_TS, UTC)


async def test_mnr_delay_present_vs_absent(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    _mock_mnr(mock, settings)
    trips = _by_id((await MetroNorthAdapter(client=client, settings=settings).fetch()).records)
    assert trips["3296997"].stop_times[0].delay_s == 180  # train 1332 publishes delay
    assert all(s.delay_s is None for s in trips["3296955"].stop_times)  # train 1244 does not
    assert all(s.arrival is not None for s in trips["3296955"].stop_times)


async def test_mnr_unknown_train_number_gets_no_headsign(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    _mock_mnr(mock, settings)
    trips = _by_id((await MetroNorthAdapter(client=client, settings=settings).fetch()).records)
    unknown = trips["3297586"]  # train 5163 is absent from static trips.txt
    assert unknown.vehicle_id == "5163"
    assert unknown.headsign is None
    assert unknown.direction_id is None
    assert unknown.route_name == "New Haven"  # the route still joins


# --- Alerts ----------------------------------------------------------------------------


def _mock_alerts(
    mock: respx.MockRouter,
    settings: Settings,
    *,
    lirr: httpx.Response | None = None,
    mnr: httpx.Response | None = None,
) -> None:
    mock.get(_url(settings, LIRR_ALERTS_SLUG)).mock(
        return_value=lirr or httpx.Response(200, content=_fx("lirr-alerts.pb"))
    )
    mock.get(_url(settings, MNR_ALERTS_SLUG)).mock(
        return_value=mnr or httpx.Response(200, content=_fx("mnr-alerts.pb"))
    )


async def test_alerts_merge_both_agencies(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    _mock_alerts(mock, settings)
    snap = await CommuterRailAlertsAdapter(client=client, settings=settings).fetch()
    by_agency: dict[TransitAgency, int] = {}
    for a in snap.records:
        by_agency[a.agency] = by_agency.get(a.agency, 0) + 1
    assert by_agency == {TransitAgency.LIRR: 8, TransitAgency.METRO_NORTH: 13}
    # oldest of the two headers; alert headers are routinely hours old
    assert snap.upstream_generated_at == datetime.fromtimestamp(LIRR_ALERTS_HEADER_TS, UTC)
    first = next(a for a in snap.records if a.id == "lmm:planned_work:37125")
    assert first.header == "Some trains will make added stops at Elmont-UBS Arena"
    assert first.description is not None and "<p>" not in first.description
    assert set(first.routes) == {"10", "4"}
    assert first.stop_ids == ["359"]
    assert first.active_from is not None and first.active_until is not None
    assert first.updated_at is None


async def test_alerts_one_agency_down_serves_the_other(
    mock: respx.MockRouter,
    client: httpx.AsyncClient,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _mock_alerts(mock, settings, lirr=httpx.Response(503))
    with caplog.at_level(logging.WARNING, logger="nyc_live.feeds.rail"):
        snap = await CommuterRailAlertsAdapter(client=client, settings=settings).fetch()
    assert {a.agency for a in snap.records} == {TransitAgency.METRO_NORTH}
    assert len(snap.records) == 13
    assert snap.source_url == _url(settings, MNR_ALERTS_SLUG)
    assert snap.upstream_generated_at == datetime.fromtimestamp(MNR_ALERTS_HEADER_TS, UTC)
    assert "serving partial alerts; lirr feed failed" in caplog.text


async def test_alerts_both_down_raises(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    _mock_alerts(mock, settings, lirr=httpx.Response(503), mnr=httpx.Response(502))
    with pytest.raises(FeedUnavailable) as ei:
        await CommuterRailAlertsAdapter(client=client, settings=settings).fetch()
    assert ei.value.kind is ErrorKind.UPSTREAM_HTTP
    assert "both alert feeds failed" in ei.value.message


async def test_alerts_404_on_one_agency_is_fatal(
    mock: respx.MockRouter, client: httpx.AsyncClient, settings: Settings
) -> None:
    _mock_alerts(mock, settings, mnr=httpx.Response(404))
    with pytest.raises(FeedUnavailable) as ei:
        await CommuterRailAlertsAdapter(client=client, settings=settings).fetch()
    assert ei.value.kind is ErrorKind.NOT_FOUND
    assert MNR_ALERTS_SLUG in ei.value.message
