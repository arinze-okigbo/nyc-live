"""Shared helpers for the tool modules (kept out of server.py to avoid import cycles)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastmcp.exceptions import ToolError
from pydantic import BaseModel

from nyc_live import services as svc_api
from nyc_live.contracts import (
    Envelope,
    ErrorKind,
    FeedName,
    FeedUnavailable,
    GeoQuery,
    now_utc,
)
from nyc_live.services import Services

GetServices = Callable[[], Services]


def dump(env: Envelope[Any]) -> dict[str, Any]:
    return env.model_dump(mode="json")


def geo(lat: float | None, lon: float | None, radius_m: float | None) -> GeoQuery | None:
    try:
        return svc_api.geo_query(lat, lon, radius_m)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    except Exception as exc:  # pydantic range validation on GeoQuery
        raise ToolError(f"invalid lat/lon/radius_m: {exc}") from exc


def error_env(
    feed: FeedName, message: str, kind: ErrorKind, model: type[BaseModel]
) -> Envelope[Any]:
    return Envelope[model](
        feed=feed,
        status="error",
        fetched_at=None,
        stale_after=None,
        records=[],
        error=FeedUnavailable(feed, message, kind=kind).to_model(),
    )


def keep(env: Envelope[Any], predicate: Callable[[Any], bool]) -> Envelope[Any]:
    """Apply an attribute filter to a non-error envelope, preserving total_before_filter."""
    if env.status == "error":
        return env
    total = env.total_before_filter if env.total_before_filter is not None else len(env.records)
    return env.model_copy(
        update={"records": [r for r in env.records if predicate(r)], "total_before_filter": total}
    )


async def get_feed(svc: Services, feed: FeedName, model: type[BaseModel]) -> Envelope[Any]:
    """Fetch a feed through the cache; a feed missing from the registry is `not_configured`."""
    if feed not in svc.registry:
        return error_env(
            feed,
            f"feed {feed.value} is not registered in this server's feed registry",
            ErrorKind.NOT_CONFIGURED,
            model,
        )
    return await svc.registry[feed].get()


def aware(dt: datetime | None) -> datetime | None:
    """Treat a naive datetime from a tool caller as UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


def legacy_feed_health(svc: Any) -> dict[str, Any]:
    """The pre-0.3 feed_health shape: `{checked_at, store, feeds}`. Kept verbatim."""
    store = svc.store
    return {
        "checked_at": now_utc().isoformat(),
        "store": {
            "path": str(svc.settings.duckdb_path),
            "open": store is not None,
            "read_only": store.read_only if store is not None else None,
        },
        "feeds": [h.model_dump(mode="json") for h in svc.registry.health()],
    }
