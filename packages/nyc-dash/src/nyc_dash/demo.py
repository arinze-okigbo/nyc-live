"""Demo mode: record real envelopes once, replay them later without any network.

`nyc-dash record-demo --out <dir>` asks the live service layer for every dashboard feed
(with the same arguments the page sends), for the semantic answers the page requests,
and for the registry health, and writes them as gzipped JSON:

    manifest.json            recorded_at, per-feed status/record counts, the note
    feeds/<key>.json.gz      one Envelope per route key, exactly as /api/<key> serves it
    health.json.gz           the /api/health payload
    semantic.json.gz         [{name, args, key, answer}] for /api/semantic/*

`nyc-dash --demo [dir]` serves that directory. Envelopes are replayed byte for byte:
`fetched_at`, `stale_after` and `status` are the recorded ones, so a snapshot that is
a day old reads as stale. Nothing is ever re-stamped as fresh. The only change made at
record time is the record cap: more than `MAX_RECORDS` records are cut to the first
`MAX_RECORDS` and `truncated` is set.
"""

from __future__ import annotations

import gzip
import json
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from starlette.requests import Request

from nyc_dash import api, semantic
from nyc_dash.api import ROUTES, Params
from nyc_dash.stream import _wait, format_event
from nyc_live.contracts import now_utc
from nyc_live.services import Services
from nyc_live.services import semantic as sem
from nyc_live.services.semantic.metrics import METRICS_BY_NAME

log = logging.getLogger(__name__)

DEFAULT_DEMO_DIR = Path(__file__).parent / "demo_snapshot"
MAX_RECORDS = 600
MANIFEST_VERSION = 1
NOTE = (
    "Replaying a recorded snapshot of real feeds. Timestamps are the original ones, so "
    "feeds read as stale; nothing here is live."
)

# What static/js/map-layers.js asks for per feed (`FEEDS[].query`) and what data-sync.js
# falls back to (`limit=10`; the static subway shapes take no limit). Keep in step.
FRONTEND_QUERY: dict[str, str] = {
    "subway_arrivals": "limit=10000&horizon_s=1200",
    "citibike": "limit=3000",
    "nyc_311": "limit=1000",
    "density": "limit=500&window_s=900",
    "dot_cameras": "limit=2000",
    "mta_elevator_outages": "limit=500",
    "mta_bus": "limit=3000",
    "ny511_events": "limit=1000",
    "dohmh_inspections": "limit=1000",
    "mta_subway_shapes": "",
    "mta_subway_alerts": "limit=400",
}
FALLBACK_QUERY = "limit=10"


def route_params(key: str) -> Params:
    """The `Params` the page's request for `key` would produce."""
    route = api.ROUTE_BY_KEY[key]
    q = {k: v[0] for k, v in parse_qs(FRONTEND_QUERY.get(key, FALLBACK_QUERY)).items()}
    return Params(
        limit=int(q["limit"]) if "limit" in q else route.default_limit,
        horizon_s=int(q.get("horizon_s", 1800)),
        window_s=int(q.get("window_s", 300)),
    )


def _gz(data: bytes) -> bytes:
    return gzip.compress(data, compresslevel=9, mtime=0)


def _dump(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()


def cap_envelope(data: dict[str, Any]) -> dict[str, Any]:
    """Cut `records` to MAX_RECORDS and flag it; every other field stays as recorded."""
    records = data.get("records") or []
    if len(records) <= MAX_RECORDS:
        return data
    capped = dict(data)
    capped["records"] = records[:MAX_RECORDS]
    capped["truncated"] = True
    if capped.get("total_before_filter") is None:
        capped["total_before_filter"] = len(records)
    return capped


def semantic_requests() -> list[tuple[str, dict[str, Any]]]:
    """The semantic queries recorded: the page's defaults plus one history per metric."""
    out: list[tuple[str, dict[str, Any]]] = [
        ("city_now", {}),
        ("transit_status", {"mode": "all"}),
        ("is_it_unusual", {}),
    ]
    for name, metric in METRICS_BY_NAME.items():
        if "city" in metric.scopes:
            # Same bucket and agg as the page's sparklines (insights.js SPARKS): daily
            # metrics are re-written as the day fills in, so the page asks for the max.
            daily = metric.cadence == "day"
            out.append(
                (
                    "history",
                    {
                        "metric": name,
                        "scope_type": "city",
                        "scope_id": "nyc",
                        "bucket": "day" if daily else "hour",
                        "agg": "max" if daily else "avg",
                        "limit": 500,
                    },
                )
            )
    return out


async def _ask(svc: Services, name: str, args: dict[str, Any]) -> Any:
    if name == "city_now":
        return await sem.city_now(svc, **args)
    if name == "transit_status":
        return await sem.transit_status(svc, **args)
    if name == "is_it_unusual":
        return await sem.is_it_unusual(svc, **args)
    return sem.history_query(svc, **args)


async def record(svc: Services, out: Path) -> dict[str, Any]:
    """Record the current live state into `out` and return the manifest."""
    (out / "feeds").mkdir(parents=True, exist_ok=True)
    feeds: dict[str, Any] = {}
    for route in ROUTES:
        try:
            env = await route.handler(svc, route_params(route.key))
            data = env.model_dump(mode="json")
        except Exception as exc:
            log.exception("recording %s failed", route.key)
            data = api.crashed(route.feed, exc).model_dump(mode="json")
        data = cap_envelope(data)
        (out / "feeds" / f"{route.key}.json.gz").write_bytes(_gz(_dump(data)))
        feeds[route.key] = {
            "status": data["status"],
            "fetched_at": data["fetched_at"],
            "records": len(data["records"]),
            "truncated": data["truncated"],
        }

    (out / "health.json.gz").write_bytes(_gz(_dump(api.health_payload(svc))))

    answers: list[dict[str, Any]] = []
    for name, args in semantic_requests():
        try:
            answer = (await _ask(svc, name, args)).model_dump(mode="json")
        except ValueError as exc:
            log.warning("semantic %s %s skipped: %s", name, args, exc)
            continue
        answers.append(
            {"name": name, "args": args, "key": semantic.cache_key(name, **args), "answer": answer}
        )
    (out / "semantic.json.gz").write_bytes(_gz(_dump(answers)))

    manifest = {
        "version": MANIFEST_VERSION,
        "recorded_at": now_utc().isoformat(),
        "max_records": MAX_RECORDS,
        "note": NOTE,
        "feeds": feeds,
        "semantic": [a["key"] for a in answers],
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


@dataclass
class DemoSnapshot:
    """A recorded snapshot loaded into memory: raw JSON bytes per feed, ready to serve."""

    source: Path
    manifest: dict[str, Any]
    feeds: dict[str, bytes]
    health: bytes | None
    answers: list[dict[str, Any]] = field(default_factory=list)

    @property
    def recorded_at(self) -> str:
        return str(self.manifest["recorded_at"])

    def info(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "recorded_at": self.recorded_at,
            "source": str(self.source),
            "note": str(self.manifest.get("note") or NOTE),
        }

    def envelope(self, key: str) -> dict[str, Any]:
        return json.loads(self.feeds[key])

    def semantic_answer(self, name: str, key: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Exact recorded query, else (history only) the recording for the same series.

        A history answer states its own bucket, agg and window in `data`, so serving the
        recorded series for the same metric and scope is honest about what it is.
        """
        for entry in self.answers:
            if entry["key"] == key:
                return entry["answer"]
        if name == "history":
            for entry in self.answers:
                ea = entry["args"]
                if entry["name"] == "history" and all(
                    ea.get(k) == args.get(k) for k in ("metric", "scope_type", "scope_id")
                ):
                    return entry["answer"]
        return None


def load(directory: Path | str | None = None) -> DemoSnapshot:
    root = Path(directory) if directory is not None else DEFAULT_DEMO_DIR
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(
            f"no demo snapshot at {root} (missing manifest.json); record one with "
            f"`nyc-dash record-demo --out {root}`"
        )
    manifest = json.loads(manifest_path.read_text())
    feeds = {
        p.name.removesuffix(".json.gz"): gzip.decompress(p.read_bytes())
        for p in sorted((root / "feeds").glob("*.json.gz"))
    }
    health_path = root / "health.json.gz"
    sem_path = root / "semantic.json.gz"
    return DemoSnapshot(
        source=root,
        manifest=manifest,
        feeds=feeds,
        health=gzip.decompress(health_path.read_bytes()) if health_path.is_file() else None,
        answers=json.loads(gzip.decompress(sem_path.read_bytes())) if sem_path.is_file() else [],
    )


async def demo_event_stream(
    request: Request,
    snapshot: DemoSnapshot,
    keys: Sequence[str],
    *,
    interval_s: float,
    cycles: int = 0,
) -> AsyncIterator[str]:
    """`/api/stream` over a recording: the same wire format, the recorded bytes."""
    yield format_event(
        "ready",
        {
            "feeds": list(keys),
            "interval_s": interval_s,
            "cycles": cycles or None,
            "server_time": now_utc().isoformat(),
            "demo": True,
        },
    )
    done = 0
    while True:
        for key in keys:
            if await request.is_disconnected():
                return
            yield f"event: {key}\ndata: {snapshot.feeds[key].decode()}\n\n"
        if snapshot.health is not None:
            yield f"event: health\ndata: {snapshot.health.decode()}\n\n"
        done += 1
        if cycles and done >= cycles:
            return
        async for frame in _wait(request, interval_s):
            yield frame
        if await request.is_disconnected():
            return
