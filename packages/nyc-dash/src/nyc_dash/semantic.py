"""`/api/semantic/*`: the agent-question layer over HTTP, with a 30 s per-query cache.

Each endpoint calls `nyc_live.services.semantic` with the app's `Services` and returns
`SemanticAnswer.model_dump(mode="json")`, byte-for-byte what the MCP tools return.
A `ValueError` from the service layer is HTTP 422. With no DuckDB store the answers
still come back 200 with Missing sections (`no_store`); nothing is invented.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from nyc_live.services import Services
from nyc_live.services import semantic as sem
from nyc_live.services.semantic.history import Agg, Bucket
from nyc_live.services.semantic.metrics import ScopeType
from nyc_live.services.semantic.transit import TransitMode

CACHE_TTL_S = 30.0
MAX_CACHE_ENTRIES = 256


def aware(dt: datetime | None) -> datetime | None:
    """A naive datetime from a caller means UTC (same rule as `nyc_mcp._helpers.aware`)."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


class AnswerCache:
    """In-process TTL cache keyed by the distinct query. Errors are never cached."""

    def __init__(self, ttl_s: float = CACHE_TTL_S, clock: Callable[[], float] = time.monotonic):
        self.ttl_s = ttl_s
        self.clock = clock
        self._items: dict[str, tuple[float, dict[str, Any]]] = {}

    async def get(
        self, key: str, compute: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        now = self.clock()
        hit = self._items.get(key)
        if hit is not None and now - hit[0] < self.ttl_s:
            return hit[1]
        value = await compute()
        if len(self._items) >= MAX_CACHE_ENTRIES:
            self._items = {k: v for k, v in self._items.items() if now - v[0] < self.ttl_s}
            if len(self._items) >= MAX_CACHE_ENTRIES:
                self._items.clear()
        self._items[key] = (now, value)
        return value


def cache_key(name: str, **args: Any) -> str:
    """Canonical text for one distinct query (None-valued arguments dropped)."""
    parts = [
        f"{k}={v.isoformat() if isinstance(v, datetime) else v}"
        for k, v in sorted(args.items())
        if v is not None
    ]
    return f"{name}?{'&'.join(parts)}"


Replay = Callable[[str, str, dict[str, Any]], dict[str, Any] | None]
"""(tool name, cache key, arguments) -> recorded answer, or None if never recorded."""


def build_router(
    get: Callable[[], Services], cache: AnswerCache, replay: Replay | None = None
) -> APIRouter:
    router = APIRouter(prefix="/api/semantic", tags=["semantic"])

    async def answer(
        name: str, args: dict[str, Any], call: Callable[[], Awaitable[Any]]
    ) -> JSONResponse:
        key = cache_key(name, **args)
        if replay is not None:
            recorded = replay(name, key, args)
            if recorded is None:
                raise HTTPException(
                    status_code=404, detail=f"{key!r} is not in the recorded demo snapshot"
                )
            return JSONResponse(recorded, headers={"cache-control": "no-store"})

        async def compute() -> dict[str, Any]:
            return (await call()).model_dump(mode="json")

        try:
            payload = await cache.get(key, compute)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return JSONResponse(payload, headers={"cache-control": "no-store"})

    @router.get("/city_now", summary="What is happening in NYC right now")
    async def city_now(borough: Annotated[str | None, Query()] = None) -> JSONResponse:
        return await answer(
            "city_now",
            {"borough": borough},
            lambda: sem.city_now(get(), borough=borough),
        )

    @router.get("/transit_status", summary="Per-line service status")
    async def transit_status(
        line: Annotated[str | None, Query()] = None,
        mode: Annotated[TransitMode, Query()] = "all",
    ) -> JSONResponse:
        return await answer(
            "transit_status",
            {"line": line, "mode": mode},
            lambda: sem.transit_status(get(), mode=mode, line=line),
        )

    @router.get("/is_it_unusual", summary="Values compared with same-slot baselines")
    async def is_it_unusual(
        metric: Annotated[str | None, Query()] = None,
        borough: Annotated[str | None, Query()] = None,
        at: Annotated[datetime | None, Query(description="ISO-8601; naive means UTC")] = None,
    ) -> JSONResponse:
        when = aware(at)
        return await answer(
            "is_it_unusual",
            {"metric": metric, "borough": borough, "at": when},
            lambda: sem.is_it_unusual(get(), metric=metric, borough=borough, at=when),
        )

    @router.get("/history", summary="Bucketed time series from the warehouse")
    async def history(
        *,
        metric: Annotated[str, Query()],
        scope_type: Annotated[ScopeType, Query()] = "city",
        scope_id: Annotated[str, Query()] = "nyc",
        bucket: Annotated[Bucket, Query()] = "hour",
        agg: Annotated[Agg, Query()] = "avg",
        start: Annotated[datetime | None, Query(description="ISO-8601; naive means UTC")] = None,
        end: Annotated[datetime | None, Query(description="ISO-8601; naive means UTC")] = None,
        limit: Annotated[int, Query(ge=1)] = 500,
    ) -> JSONResponse:
        start_at, end_at = aware(start), aware(end)

        async def call() -> Any:
            return sem.history_query(
                get(),
                metric=metric,
                scope_type=scope_type,
                scope_id=scope_id,
                start=start_at,
                end=end_at,
                bucket=bucket,
                agg=agg,
                limit=limit,
            )

        return await answer(
            "history",
            {
                "metric": metric,
                "scope_type": scope_type,
                "scope_id": scope_id,
                "bucket": bucket,
                "agg": agg,
                "start": start_at,
                "end": end_at,
                "limit": limit,
            },
            call,
        )

    return router
