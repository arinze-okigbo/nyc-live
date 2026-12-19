"""snapshot_items + observe_city_events across ticks. Offline; fake adapters only.

Records below are hand-built inputs for logic tests, not upstream fixtures.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from nyc_collect.events import EVENT_FEEDS, snapshot_items
from nyc_live.cache import CachedFeed, FeedRegistry
from nyc_live.config import Settings
from nyc_live.contracts import (
    ElevatorEquipmentType,
    ElevatorOutage,
    FeedName,
    FeedUnavailable,
    PermittedEvent,
    Snapshot,
    SubwayAlert,
    WeatherAlert,
    WeatherAlertSeverity,
    WeatherObservation,
    WeatherReport,
    now_utc,
)
from nyc_live.services import Services
from nyc_live.store import Store
from tests.mcp.conftest import DownAdapter, StaticAdapter, make_registry

T0 = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


class FlakyAdapter(StaticAdapter[Any]):
    """StaticAdapter that raises FeedUnavailable while `down` is set."""

    down = False

    async def fetch(self) -> Snapshot[Any]:
        if self.down:
            raise FeedUnavailable(self.name, "boom", url="https://fake.test/x")
        return await super().fetch()


def make_services(registry: FeedRegistry, store: Store | None, settings: Settings) -> Services:
    # client / frames are never touched by the collectors.
    return Services(
        settings=settings,
        client=httpx.AsyncClient(),
        registry=registry,
        frames=None,  # type: ignore[arg-type]
        store=store,
    )


def registry_of(*adapters: Any) -> FeedRegistry:
    return FeedRegistry(CachedFeed(a) for a in adapters)


def open_rows(store: Store, feed: FeedName) -> dict[str, tuple[Any, Any, Any]]:
    rows = store.execute(
        "SELECT item_id, first_seen, last_seen, cleared_at FROM city_events_log "
        "WHERE source_feed = ?",
        [feed.value],
    )
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


async def test_items_for_every_event_feed(settings: Settings) -> None:
    reg = make_registry(T0, phase2=True)
    items, failures = await snapshot_items(make_services(reg, None, settings))
    assert failures == {}
    assert set(items) == set(EVENT_FEEDS)
    assert sorted(i.item_id for i in items[FeedName.MTA_SUBWAY_ALERTS]) == ["a1", "a2"]
    assert [i.item_id for i in items[FeedName.COMMUTER_RAIL_ALERTS]] == ["ra1"]
    # ES2 is_upcoming=True -> not present yet
    assert [i.item_id for i in items[FeedName.MTA_ELEVATOR_OUTAGES]] == ["EL1"]
    el = items[FeedName.MTA_ELEVATOR_OUTAGES][0]
    assert (el.category, el.lat) == ("elevator", 40.7580)
    e1 = next(i for i in items[FeedName.NY511_EVENTS] if i.item_id == "e1")
    assert (e1.category, e1.severity, e1.title) == (
        "accidentsAndIncidents",
        "major",
        "Crash on FDR",
    )
    assert e1.lat is not None and e1.lon is not None
    p1 = next(i for i in items[FeedName.PERMITTED_EVENTS] if i.item_id.startswith("p1@"))
    assert p1.borough == "Manhattan"
    assert items[FeedName.WEATHER] == []  # no NWS alerts in the fixture report


async def test_weather_alert_item(settings: Settings) -> None:
    report = WeatherReport(
        station_id="KNYC",
        station_name="Central Park",
        lat=40.78,
        lon=-73.97,
        observation=WeatherObservation(observed_at=T0, text="Clear", temperature_c=20.0),
        alerts=[
            WeatherAlert(
                id="nws-1",
                event="Flood Watch",
                headline="Flood Watch until 6 PM",
                severity=WeatherAlertSeverity.MODERATE,
                effective=T0,
            )
        ],
    )
    reg = registry_of(StaticAdapter(FeedName.WEATHER, [report]))
    items, failures = await snapshot_items(make_services(reg, None, settings))
    (it,) = items[FeedName.WEATHER]
    assert (it.item_id, it.category, it.severity, it.title) == (
        "nws-1",
        "Flood Watch",
        "Moderate",
        "Flood Watch until 6 PM",
    )
    # every other event feed is absent from this registry -> failures, not items
    assert set(failures) == set(EVENT_FEEDS) - {FeedName.WEATHER}
    assert all(f not in items for f in failures)


async def test_failures_not_items(settings: Settings) -> None:
    reg = make_registry(
        T0,
        phase2=True,
        down={FeedName.MTA_SUBWAY_ALERTS},
        unconfigured={FeedName.NY511_EVENTS},
    )
    items, failures = await snapshot_items(make_services(reg, None, settings))
    assert set(failures) == {FeedName.MTA_SUBWAY_ALERTS, FeedName.NY511_EVENTS}
    assert FeedName.MTA_SUBWAY_ALERTS not in items and FeedName.NY511_EVENTS not in items
    assert "not_configured" in failures[FeedName.NY511_EVENTS]
    assert set(items) == set(EVENT_FEEDS) - set(failures)


async def test_permitted_event_ids_unique_per_start(settings: Settings, store: Store) -> None:
    # Same event_id, two occurrences (hand-built): the key must not collide.
    a = PermittedEvent(event_id="p9", name="Market", starts_at=T0 + timedelta(days=1))
    b = PermittedEvent(event_id="p9", name="Market", starts_at=T0 + timedelta(days=8))
    reg = registry_of(StaticAdapter(FeedName.PERMITTED_EVENTS, [a, b]))
    items, _ = await snapshot_items(make_services(reg, None, settings))
    ids = [i.item_id for i in items[FeedName.PERMITTED_EVENTS]]
    assert ids == [f"p9@{a.starts_at.isoformat()}", f"p9@{b.starts_at.isoformat()}"]
    assert len(set(ids)) == 2
    appeared, cleared = store.observe_city_events(
        "permitted_events", items[FeedName.PERMITTED_EVENTS], T0
    )
    assert (appeared, cleared) == (2, 0)


async def test_items_appear_and_clear_across_two_ticks(settings: Settings, store: Store) -> None:
    ad = StaticAdapter(
        FeedName.MTA_ELEVATOR_OUTAGES,
        [
            ElevatorOutage(
                equipment_id="EL1", equipment_type=ElevatorEquipmentType.ELEVATOR, station="A"
            ),
            ElevatorOutage(
                equipment_id="EL2", equipment_type=ElevatorEquipmentType.ELEVATOR, station="B"
            ),
        ],
    )
    reg = registry_of(ad)
    svc = make_services(reg, store, settings)
    feed = FeedName.MTA_ELEVATOR_OUTAGES

    items, _ = await snapshot_items(svc)
    assert store.observe_city_events(feed.value, items[feed], T0) == (2, 0)

    # EL2 is fixed
    ad.records = ad.records[:1]
    await reg.refresh_all()
    items, _ = await snapshot_items(svc)
    t1 = T0 + timedelta(minutes=5)
    assert store.observe_city_events(feed.value, items[feed], t1) == (0, 1)
    rows = open_rows(store, feed)
    assert rows["EL1"] == (T0, t1, None)  # still open, last_seen advanced
    assert rows["EL2"][2] == t1  # cleared_at


async def test_feed_down_does_not_clear_open_items(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ad = FlakyAdapter(FeedName.MTA_SUBWAY_ALERTS, [SubwayAlert(id="a1", header="Delays")])
    reg = registry_of(ad)
    svc = make_services(reg, store, settings)
    feed = FeedName.MTA_SUBWAY_ALERTS

    items, failures = await snapshot_items(svc)
    assert feed in items and feed not in failures
    store.observe_city_events(feed.value, items[feed], T0)

    # Let the cached snapshot expire, then fail the refresh: the cache serves "stale".
    ad.down = True
    later = now_utc() + ad.ttl + timedelta(seconds=1)
    monkeypatch.setattr("nyc_live.cache.now_utc", lambda: later)
    items, failures = await snapshot_items(svc)
    assert feed not in items and failures[feed].startswith("stale")

    # The runner only observes feeds in `items`, so the open row is untouched.
    assert open_rows(store, feed)["a1"] == (T0, T0, None)

    # A feed that never worked is a plain failure too.
    reg2 = registry_of(DownAdapter(feed))
    items2, failures2 = await snapshot_items(make_services(reg2, store, settings))
    assert feed not in items2 and feed in failures2
