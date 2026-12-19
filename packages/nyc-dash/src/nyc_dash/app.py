"""nyc-dash: FastAPI app serving the live NYC dashboard over the nyc-live service layer.

Endpoints
---------
* `GET /api` — the route table (key, label, feed, geo support, description).
* `GET /api/<feed>` — the feed's `contracts.Envelope`, serialised unchanged:
  `status`, `fetched_at`, `stale_after`, `records`, `error`, `query`,
  `total_before_filter`, `truncated`. Optional `lat`/`lon`/`radius_m`/`limit`
  wherever the service layer supports filtering, plus per-feed extras
  (`stop_id`, `horizon_s`, `complaint_type`, `camera_id`, `window_s`).
  A down feed is HTTP 200 with `status="error"`, not an HTTP error: the browser
  needs the envelope to render the layer's status pill. HTTP 4xx is reserved for
  a bad request (unknown feed key, lat without lon, geo filter on a feed whose
  records have no coordinates).
* `GET /api/health` — `FeedRegistry.health()` plus the DuckDB store state.
* `GET /api/ledger` — every feed's state, provenance and in-memory refresh history.
* `GET /api/stream` — Server-Sent Events. Takes the same arguments as the feed
  endpoints, flatly (applying to every streamed feed) or prefixed per feed as
  `<feed_key>.<name>=<value>` — `?feeds=mta_bus,density&mta_bus.limit=3000&
  density.window_s=900` — because one flat `limit=` cannot express a different
  page size per feed, and a stream that quietly used the route defaults would
  shrink a layer the client had already fetched at a larger size. See
  `nyc_dash.stream` for the full wire format and the polling fallback.
* `/` — the static single-page dashboard (`static/index.html`, `static/js/*.js`,
  `static/css/*.css` -- no build step, plain scripts/stylesheets loaded in dependency
  order; see the `<head>` comment in `index.html`).

This process never touches an upstream directly: it reads `nyc_live.services`
only, and every refresh decision belongs to `CachedFeed`. Records are never
fabricated; a feed with no usable data comes back empty with the error attached.

Construction: `create_app()` builds the `Services` (one httpx client, the feed
registry, the frame source, the DuckDB store) in the lifespan and closes them on
shutdown. Tests pass a pre-built `Services` so no network or on-disk DuckDB is
touched. `nyc_dash.app:app` is the import string for `uvicorn --reload`.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from nyc_dash import api, semantic
from nyc_dash import demo as demo_mod
from nyc_dash.api import FEED_KEYS, ROUTE_BY_KEY, ROUTES, FeedRoute, Params
from nyc_dash.density_sampler import DensitySampler
from nyc_dash.grid import (
    MAX_ZOOM,
    MIN_ZOOM,
    grid_payload,
    meta_from_envelope,
    meta_from_json,
    rows_from_envelope,
    rows_from_json,
)
from nyc_dash.metric_sampler import MetricSampler
from nyc_dash.stream import (
    DEFAULT_INTERVAL_S,
    MAX_INTERVAL_S,
    MIN_INTERVAL_S,
    SSE_HEADERS,
    FeedParamOverrides,
    event_stream,
    parse_feed_overrides,
)
from nyc_dash.warmer import FeedWarmer
from nyc_live import services as svc_api
from nyc_live.config import Settings
from nyc_live.contracts import Envelope, FeedName, GeoQuery
from nyc_live.services import Services
from nyc_live.services.semantic.now import normalize_borough

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

TITLE = "nyc-dash"
DESCRIPTION = (
    "Live NYC civic data over the nyc-live service layer. Every /api/<feed> response is a "
    'contracts.Envelope: check `status` ("fresh", "stale", "error"). "stale" means `records` '
    "is the last good snapshot taken at `fetched_at` and `error` says why it could not be "
    'refreshed; "error" means there is no usable data and `records` is empty. Nothing is ever '
    "filled in with placeholder data."
)


class _State:
    """Holds the Services for the routes; built lazily by the lifespan unless injected."""

    def __init__(self, services: Services | None, settings: Settings | None) -> None:
        self.services = services
        self.settings = settings
        self.owned = services is None

    def get(self) -> Services:
        if self.services is None:
            self.services = svc_api.build_services(self.settings)
        return self.services

    async def close(self) -> None:
        if self.owned and self.services is not None:
            await self.services.aclose()
            self.services = None


GZIP_MIN_BYTES = 1000
"""Below this, the gzip header costs more than it saves."""


class _SelectiveGZipMiddleware(GZipMiddleware):
    """GZip everything except the SSE stream.

    Measured on this app: no endpoint sent Content-Encoding at all, and a cold load
    pulled 7.13-7.90 MB of which 92% was `/api/*`. Real gzip ratios here are 6-17%
    (`mta_subway_shapes` 3,451,286 -> 209,406 B, i.e. 6.1%), so this is the single
    largest available win for anyone not on localhost.

    `/api/stream` is excluded deliberately: Starlette's GZipMiddleware buffers a
    streaming response, which would defeat the point of server-sent events by holding
    each push until the buffer flushed. Compressing the stream needs per-event
    compression instead, which is a separate change.
    """

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and scope.get("path", "").startswith("/api/stream"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


CACHEABLE_TTL = timedelta(hours=1)
"""A feed whose TTL is at least this long may be cached by the browser for what
remains of that TTL. Below it, `no-store` stays: a live feed must never be served
from cache, since the whole point is that the value changed."""


def _cache_control(env: Envelope[Any]) -> str:
    """Honest caching, derived from the envelope's own freshness window.

    `mta_subway_shapes` is 3.45 MB of static GTFS geometry on a 24 hour TTL that was
    being re-downloaded in full on every page load because every feed was blanket
    `no-store` -- measured at 48% of the cold-load payload, and blocking it took first
    paint from 312ms to 56ms. The response is valid until `stale_after`, so that is
    exactly how long it may be cached, and no longer.

    Errors and stale snapshots are never cached: re-asking is the point.
    """
    if env.status != "fresh" or env.stale_after is None or env.fetched_at is None:
        return "no-store"
    if env.stale_after - env.fetched_at < CACHEABLE_TTL:
        return "no-store"
    remaining = int((env.stale_after - datetime.now(UTC)).total_seconds())
    if remaining <= 0:
        return "no-store"
    return f"private, max-age={remaining}"


def _envelope_response(env: Envelope[Any]) -> JSONResponse:
    return JSONResponse(env.model_dump(mode="json"), headers={"cache-control": _cache_control(env)})


def _recorded(body: bytes) -> Response:
    """A recorded JSON body, byte for byte."""
    return Response(body, media_type="application/json", headers={"cache-control": "no-store"})


def _resolve(feed: str) -> FeedRoute:
    route = ROUTE_BY_KEY.get(feed)
    if route is None:
        raise HTTPException(
            status_code=404,
            detail=f"unknown feed {feed!r}; available feeds: {', '.join(FEED_KEYS)}",
        )
    return route


DEFAULT_HORIZON_S = 1800
"""subway_arrivals: how far ahead to look when the caller does not say."""
DEFAULT_WINDOW_S = 300
"""density: trailing aggregation window when the caller does not say."""


def _params(
    route: FeedRoute,
    *,
    lat: float | None,
    lon: float | None,
    radius_m: float | None,
    limit: int | None,
    stop_id: str | None = None,
    camera_id: str | None = None,
    complaint_type: str | None = None,
    horizon_s: int = DEFAULT_HORIZON_S,
    window_s: int = DEFAULT_WINDOW_S,
) -> Params:
    try:
        query = svc_api.geo_query(lat, lon, radius_m if radius_m is not None else None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if query is not None and radius_m is None:
        query = GeoQuery(lat=query.lat, lon=query.lon, radius_m=route.default_radius_m)
    if query is not None and not route.geo:
        raise HTTPException(
            status_code=400,
            detail=(
                f"feed {route.key!r} has no located records; lat/lon filtering is not "
                "supported for it"
            ),
        )
    return Params(
        query=query,
        limit=limit if limit is not None else route.default_limit,
        stop_id=stop_id,
        camera_id=camera_id,
        complaint_type=complaint_type,
        horizon_s=horizon_s,
        window_s=window_s,
    )


def _stream_params(route: FeedRoute, feed: FeedParamOverrides, flat: FeedParamOverrides) -> Params:
    """One streamed feed's `Params`: its own overrides, else the flat ones, else defaults.

    `flat` carries `/api/stream`'s unprefixed `lat`/`lon`/`radius_m`/`limit`, which apply
    to every feed on the stream; `feed` carries that one feed's `<feed_key>.<name>`
    arguments. Both are already validated by `FeedParamOverrides`, so this only chooses.
    """

    def pick[T](specific: T | None, shared: T | None) -> T | None:
        return specific if specific is not None else shared

    return _params(
        route,
        lat=pick(feed.lat, flat.lat),
        lon=pick(feed.lon, flat.lon),
        radius_m=pick(feed.radius_m, flat.radius_m),
        limit=pick(feed.limit, flat.limit),
        stop_id=feed.stop_id,
        camera_id=feed.camera_id,
        complaint_type=feed.complaint_type,
        horizon_s=feed.horizon_s if feed.horizon_s is not None else DEFAULT_HORIZON_S,
        window_s=feed.window_s if feed.window_s is not None else DEFAULT_WINDOW_S,
    )


def create_app(  # noqa: PLR0915
    services: Services | None = None,
    *,
    settings: Settings | None = None,
    static_dir: Path | None = None,
    demo: demo_mod.DemoSnapshot | Path | str | None = None,
    density_sampler: bool | None = None,
    warm_feeds: bool | None = None,
    metric_sampler: bool | None = None,
) -> FastAPI:
    """Build the dashboard app. Pass `services` to bypass the lifespan (tests).

    `demo` (a loaded snapshot or its directory) switches to replay mode: `/api/<feed>`,
    `/api/stream`, `/api/health` and `/api/semantic/*` serve the recorded envelopes and no
    `Services` are ever built, so nothing touches the network.

    `density_sampler` starts the in-process camera density sampler
    (`nyc_dash.density_sampler`). Default: on when the lifespan builds its own `Services`
    (a real run), off when tests inject them. It still obeys `NYC_DASH_DENSITY=off`.

    `warm_feeds` starts `nyc_dash.warmer.FeedWarmer`, which refreshes expired feeds so they
    recover without page traffic. Same default as the sampler; `NYC_DASH_WARM_INTERVAL_S=0`
    switches it off.

    `metric_sampler` starts `nyc_dash.metric_sampler.MetricSampler`, which spools catalog
    metric samples so `is_it_unusual` gains baseline history. Same default;
    `NYC_DASH_METRIC_INTERVAL_S=0` switches it off.
    """
    state = _State(services, settings)
    snapshot = (
        demo if isinstance(demo, demo_mod.DemoSnapshot) or demo is None else demo_mod.load(demo)
    )
    static = static_dir if static_dir is not None else STATIC_DIR

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if snapshot is not None:
            log.info("nyc-dash demo mode: replaying %s", snapshot.source)
            yield
            return
        sampler: DensitySampler | None = None
        warmer: FeedWarmer | None = None
        metrics: MetricSampler | None = None
        try:
            svc = state.get()
            log.info(
                "nyc-dash ready: %d feeds, store=%s",
                len(svc.registry.names()),
                "none" if svc.store is None else ("read-only" if svc.store.read_only else "rw"),
            )
            run_sampler = density_sampler if density_sampler is not None else state.owned
            if run_sampler:
                sampler = DensitySampler(svc)
                sampler.start()
            if warm_feeds if warm_feeds is not None else state.owned:
                warmer = FeedWarmer(svc)
                warmer.start()
            if metric_sampler if metric_sampler is not None else state.owned:
                metrics = MetricSampler(svc)
                metrics.start()
            yield
        finally:
            if metrics is not None:
                await metrics.stop()
            if warmer is not None:
                await warmer.stop()
            if sampler is not None:
                await sampler.stop()
            await state.close()

    app = FastAPI(title=TITLE, description=DESCRIPTION, version="0.1.0", lifespan=lifespan)
    app.state.dash = state
    app.add_middleware(_SelectiveGZipMiddleware, minimum_size=GZIP_MIN_BYTES)

    app.include_router(
        semantic.build_router(
            state.get,
            semantic.AnswerCache(),
            snapshot.semantic_answer if snapshot is not None else None,
        )
    )

    @app.get("/api", summary="List the dashboard feed endpoints")
    async def index() -> JSONResponse:
        return JSONResponse(
            {
                "feeds": [
                    {
                        "key": r.key,
                        "label": r.label,
                        "feed": r.feed.value,
                        "path": f"/api/{r.key}",
                        "geo": r.geo,
                        "aliases": list(r.aliases),
                        "default_limit": r.default_limit,
                        "description": r.description,
                    }
                    for r in ROUTES
                ],
                "health": "/api/health",
                "ledger": "/api/ledger",
                "neighborhoods": "/api/places/neighborhoods",
                "stream": "/api/stream",
                "stream_default_feeds": list(api.DEFAULT_STREAM_KEYS),
                "demo": snapshot.info() if snapshot is not None else None,
            }
        )

    @app.get("/api/health", summary="Feed registry health (never fetches anything)")
    async def health() -> Response:
        if snapshot is not None:
            if snapshot.health is None:
                raise HTTPException(status_code=404, detail="no health in the demo snapshot")
            return _recorded(snapshot.health)
        return JSONResponse(api.health_payload(state.get()), headers={"cache-control": "no-store"})

    @app.get("/api/ledger", summary="Every feed's state, provenance and refresh history")
    async def ledger() -> Response:
        if snapshot is not None:
            if snapshot.health is None:
                raise HTTPException(status_code=404, detail="no health in the demo snapshot")
            return _recorded(snapshot.health)  # recorded health: same feeds, no history
        return JSONResponse(api.ledger_payload(state.get()), headers={"cache-control": "no-store"})

    @app.get(
        "/api/places/neighborhoods",
        summary="Search index of NYC neighborhoods (NTA 2020): name, borough, point, bbox",
    )
    async def neighborhoods() -> Response:
        if snapshot is not None:
            raise HTTPException(status_code=404, detail="no boundaries in the demo snapshot")
        body = await api.neighborhoods_payload(state.get())
        # Reference geometry with a 7-day TTL: let the browser keep it for an hour.
        cache = "public, max-age=3600" if body["status"] == "fresh" else "no-store"
        return JSONResponse(body, headers={"cache-control": cache})

    @app.get(
        "/api/stream",
        summary="Server-Sent Events push of every dashboard feed",
        description=(
            "Pushes one Envelope per feed per cycle. lat/lon/radius_m/limit below apply to "
            "every streamed feed; to give one feed its own arguments (a different page size, "
            "window or horizon than the rest) prefix any /api/<feed> query parameter with "
            "that feed's key, e.g. `?feeds=mta_bus,density&mta_bus.limit=3000"
            "&density.window_s=900`. An unknown prefixed name, an out-of-range value, or a "
            "prefix naming a feed that is not in `feeds` is a 400."
        ),
    )
    async def stream(
        request: Request,
        *,
        feeds: str | None = Query(
            None, description="Comma-separated feed keys; defaults to the map layers."
        ),
        interval_s: float = Query(
            DEFAULT_INTERVAL_S, ge=MIN_INTERVAL_S, le=MAX_INTERVAL_S, description="Cycle period."
        ),
        cycles: int = Query(
            0, ge=0, le=100_000, description="Stop after N cycles; 0 streams until disconnect."
        ),
        lat: float | None = Query(None, ge=-90, le=90, description="Applies to every feed."),
        lon: float | None = Query(None, ge=-180, le=180, description="Applies to every feed."),
        radius_m: float | None = Query(None, gt=0, le=50_000, description="Applies to every feed."),
        limit: int | None = Query(
            None, ge=1, le=50_000, description="Applies to every feed; `<feed>.limit` beats it."
        ),
    ) -> StreamingResponse:
        keys = (
            [k.strip() for k in feeds.split(",") if k.strip()]
            if feeds is not None
            else list(api.DEFAULT_STREAM_KEYS)
        )
        if not keys:
            raise HTTPException(status_code=400, detail="feeds must name at least one feed")
        try:
            overrides = parse_feed_overrides(request.query_params, keys)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # Arguments differ per feed (a 3000-bus page next to a 500-row density page), so
        # each route streams with its own Params: its `<feed_key>.<name>` overrides first,
        # then the flat argument, then the route's own default.
        flat = FeedParamOverrides(lat=lat, lon=lon, radius_m=radius_m, limit=limit)
        pairs = [
            (route, _stream_params(route, overrides[key], flat))
            for key, route in ((k, _resolve(k)) for k in keys)
        ]
        if snapshot is not None:
            missing = [k for k in keys if k not in snapshot.feeds]
            if missing:
                raise HTTPException(
                    status_code=400,
                    detail=f"not in the recorded demo snapshot: {', '.join(missing)}",
                )
            body = demo_mod.demo_event_stream(
                request, snapshot, keys, interval_s=interval_s, cycles=cycles
            )
            return StreamingResponse(body, media_type="text/event-stream", headers=SSE_HEADERS)
        body = event_stream(request, state.get, pairs, interval_s=interval_s, cycles=cycles)
        return StreamingResponse(body, media_type="text/event-stream", headers=SSE_HEADERS)

    @app.get(
        "/api/nyc_311/grid",
        summary="The whole 311 snapshot binned into the map's cluster grid",
    )
    async def nyc_311_grid(
        zoom: int = Query(11, ge=MIN_ZOOM, le=MAX_ZOOM, description="Integer map zoom."),
        borough: str | None = Query(None, description="Keep one borough (bk, Brooklyn, ...)."),
    ) -> JSONResponse:
        try:
            boro = normalize_borough(borough)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if snapshot is not None:
            if "nyc_311" not in snapshot.feeds:
                raise HTTPException(status_code=404, detail="nyc_311 is not in the demo snapshot")
            data = snapshot.envelope("nyc_311")
            meta, rows = meta_from_json(data), rows_from_json(data)
        else:
            env = await api.cached(state.get(), FeedName.NYC_311)
            meta, rows = meta_from_envelope(env), rows_from_envelope(env)
        return JSONResponse(
            grid_payload(meta, rows, zoom=zoom, borough=boro),
            headers={"cache-control": "no-store"},
        )

    @app.get("/api/{feed}", summary="One feed's Envelope, unchanged")
    async def feed_endpoint(
        feed: str,
        *,
        lat: float | None = Query(None, ge=-90, le=90),
        lon: float | None = Query(None, ge=-180, le=180),
        radius_m: float | None = Query(None, gt=0, le=50_000),
        limit: int | None = Query(None, ge=1, le=50_000),
        stop_id: str | None = Query(None, description="subway_arrivals: platform or station id"),
        horizon_s: int = Query(
            DEFAULT_HORIZON_S, ge=0, le=86_400, description="subway_arrivals: ETA horizon"
        ),
        complaint_type: str | None = Query(None, description="nyc_311: substring match"),
        camera_id: str | None = Query(None, description="density: one camera"),
        window_s: int = Query(
            DEFAULT_WINDOW_S, ge=1, le=86_400, description="density: trailing window"
        ),
    ) -> Response:
        route = _resolve(feed)
        if snapshot is not None:
            if feed not in snapshot.feeds:
                raise HTTPException(
                    status_code=404, detail=f"feed {feed!r} is not in the recorded demo snapshot"
                )
            return _recorded(snapshot.feeds[feed])
        params = _params(
            route,
            lat=lat,
            lon=lon,
            radius_m=radius_m,
            limit=limit,
            stop_id=stop_id,
            camera_id=camera_id,
            complaint_type=complaint_type,
            horizon_s=horizon_s,
            window_s=window_s,
        )
        try:
            env = await route.handler(state.get(), params)
        except Exception as exc:  # one broken handler must not take down the API
            log.exception("handler for %s failed", route.key)
            env = api.crashed(route.feed, exc)
        return _envelope_response(env)

    if static.is_dir():
        app.mount("/", StaticFiles(directory=static, html=True), name="static")
    else:  # pragma: no cover - only when the package is installed without its assets
        log.warning("static directory %s is missing; only the API is served", static)

    return app


app = create_app()
"""Module-level app for `uvicorn nyc_dash.app:app --reload`. Services are built in the lifespan."""
