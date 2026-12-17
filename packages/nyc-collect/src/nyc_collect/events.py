"""Discrete-item snapshots for city_events_log (lane collect-A). Frozen signature."""

from __future__ import annotations

from nyc_live.contracts import FeedName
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


async def snapshot_items(
    services: Services,
) -> tuple[dict[FeedName, list[CityEventItem]], dict[FeedName, str]]:
    """Current items per feed for feeds that fetched OK; failures as {feed: reason}.

    A feed in error or not configured is NOT in the first dict (so nothing gets cleared).
    """
    raise NotImplementedError
