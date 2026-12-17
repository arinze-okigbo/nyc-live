"""Discrete-item snapshots for city_events_log (lane collect-A). Frozen signature."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from nyc_live.contracts import (
    ElevatorOutage,
    Envelope,
    FeedName,
    NY511Event,
    PermittedEvent,
    SubwayAlert,
    TransitAlert,
    WeatherReport,
)
from nyc_live.services.registry import Services
from nyc_live.store import CityEventItem

EVENT_FEEDS: tuple[FeedName, ...] = (
    FeedName.MTA_SUBWAY_ALERTS,
    FeedName.COMMUTER_RAIL_ALERTS,
    FeedName.MTA_ELEVATOR_OUTAGES,
    FeedName.WEATHER,  # NWS alerts inside WeatherReport
    FeedName.NY511_EVENTS,
    FeedName.PERMITTED_EVENTS,  # item_id = f"{event_id}@{starts_at.isoformat()}"
)

_TITLE_MAX = 300


def _clip(text: str | None) -> str | None:
    if text is None:
        return None
    return text if len(text) <= _TITLE_MAX else text[: _TITLE_MAX - 1] + "\u2026"


def failure_reason(feed: FeedName, env: Envelope[Any] | None) -> str | None:
    """Why `env` must not be written (None when it is usable).

    Error envelopes, absent feeds and stale envelopes are all "no evidence": a stale
    envelope replays the last good records, so writing it would refresh `last_seen`
    for things nobody has observed since.
    """
    if env is None:
        return "not_configured: feed is not in the registry"
    if env.status == "error":
        err = env.error
        return f"{err.kind.value}: {err.message}" if err else "error"
    if env.status == "stale":
        return "stale: serving cached data, no fresh observation"
    return None


async def fetch_envelopes(
    services: Services, feeds: tuple[FeedName, ...]
) -> dict[FeedName, Envelope[Any] | None]:
    """Fetch `feeds` concurrently through the cache; absent feeds map to None."""
    present = [f for f in feeds if f in services.registry]
    got = await asyncio.gather(*(services.registry[f].get() for f in present))
    by_feed: dict[FeedName, Envelope[Any] | None] = dict.fromkeys(feeds)
    by_feed.update(zip(present, got, strict=True))
    return by_feed


def _subway_alert(a: SubwayAlert) -> CityEventItem:
    return CityEventItem(item_id=a.id, category=a.effect, title=_clip(a.header))


def _rail_alert(a: TransitAlert) -> CityEventItem:
    return CityEventItem(item_id=a.id, category=a.effect, title=_clip(a.header))


def _elevator(o: ElevatorOutage) -> CityEventItem:
    return CityEventItem(
        item_id=o.equipment_id,
        category=o.equipment_type.value,
        title=_clip(f"{o.station}: {o.serving or o.equipment_type.value}"),
        lat=o.lat,
        lon=o.lon,
    )


def _weather_items(reports: list[WeatherReport]) -> list[CityEventItem]:
    out: list[CityEventItem] = []
    for r in reports:
        for a in r.alerts:
            out.append(
                CityEventItem(
                    item_id=a.id,
                    category=a.event,
                    severity=a.severity.value,
                    title=_clip(a.headline or a.event),
                )
            )
    return out


def _ny511(e: NY511Event) -> CityEventItem:
    return CityEventItem(
        item_id=e.id,
        category=e.event_type,
        severity=e.severity.value,
        title=_clip(e.description),
        lat=e.lat,
        lon=e.lon,
    )


def _permitted(p: PermittedEvent) -> CityEventItem:
    return CityEventItem(
        item_id=f"{p.event_id}@{p.starts_at.isoformat()}",
        category=p.event_type,
        title=_clip(p.name),
        borough=p.borough,
        lat=p.lat,
        lon=p.lon,
    )


_BUILDERS: dict[FeedName, Callable[[list[Any]], list[CityEventItem]]] = {
    FeedName.MTA_SUBWAY_ALERTS: lambda rs: [_subway_alert(r) for r in rs],
    FeedName.COMMUTER_RAIL_ALERTS: lambda rs: [_rail_alert(r) for r in rs],
    # Upcoming outages are planned, not present: they appear when they start.
    FeedName.MTA_ELEVATOR_OUTAGES: lambda rs: [_elevator(r) for r in rs if not r.is_upcoming],
    FeedName.WEATHER: _weather_items,
    FeedName.NY511_EVENTS: lambda rs: [_ny511(r) for r in rs],
    FeedName.PERMITTED_EVENTS: lambda rs: [_permitted(r) for r in rs],
}


async def snapshot_items(
    services: Services,
) -> tuple[dict[FeedName, list[CityEventItem]], dict[FeedName, str]]:
    """Current items per feed for feeds that fetched OK; failures as {feed: reason}.

    A feed in error or not configured is NOT in the first dict (so nothing gets cleared).
    """
    envs = await fetch_envelopes(services, EVENT_FEEDS)
    items: dict[FeedName, list[CityEventItem]] = {}
    failures: dict[FeedName, str] = {}
    for feed, env in envs.items():
        reason = failure_reason(feed, env)
        if reason is not None or env is None:
            failures[feed] = reason or "unavailable"
            continue
        items[feed] = _BUILDERS[feed](env.records)
    return items, failures
