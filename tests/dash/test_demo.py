"""Demo mode: record real envelopes, replay the recorded bytes, never re-stamp."""

from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from nyc_dash import __main__ as cli
from nyc_dash import demo as demo_mod
from nyc_dash.__main__ import build_parser, main
from nyc_dash.api import FEED_KEYS
from nyc_dash.app import create_app
from nyc_live import services as svc_api
from nyc_live.config import Settings
from nyc_live.contracts import FeedName, ServiceRequest, now_utc
from tests.dash.conftest import Fakes, build_fakes, make_services


def many_311(n: int) -> list[ServiceRequest]:
    return [
        ServiceRequest(
            unique_key=str(i),
            created_at=now_utc(),
            closed_at=None,
            agency="NYPD",
            complaint_type="Noise",
            descriptor=None,
            status="Open",
            borough="MANHATTAN",
            lat=40.75,
            lon=-73.98,
        )
        for i in range(n)
    ]


@pytest.fixture
def recorded(
    tmp_path: Path, settings: Settings, http_client: httpx.AsyncClient, frozen_now
) -> tuple[Path, Fakes]:
    fakes = build_fakes(frozen_now, born_stale={FeedName.WEATHER}, down={FeedName.CITIBIKE})
    fakes.adapters[FeedName.NYC_311].records = many_311(demo_mod.MAX_RECORDS + 50)
    svc = make_services(settings, http_client, fakes, None)
    out = tmp_path / "snap"
    asyncio.run(demo_mod.record(svc, out))
    return out, fakes


def test_record_writes_gzipped_json_for_every_route(recorded: tuple[Path, Fakes]) -> None:
    out, _ = recorded
    manifest = json.loads((out / "manifest.json").read_text())
    assert set(manifest["feeds"]) == set(FEED_KEYS)
    for key in FEED_KEYS:
        raw = gzip.decompress((out / "feeds" / f"{key}.json.gz").read_bytes())
        assert json.loads(raw)["feed"]
    assert (out / "health.json.gz").is_file()
    assert (out / "semantic.json.gz").is_file()


def test_record_caps_records_and_flags_truncated(recorded: tuple[Path, Fakes]) -> None:
    out, _ = recorded
    env = json.loads(gzip.decompress((out / "feeds" / "nyc_311.json.gz").read_bytes()))
    assert len(env["records"]) == demo_mod.MAX_RECORDS
    assert env["truncated"] is True
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["feeds"]["nyc_311"]["truncated"] is True


def test_replay_serves_recorded_bytes(recorded: tuple[Path, Fakes]) -> None:
    out, _ = recorded
    with TestClient(create_app(demo=out)) as c:
        for key in ("nyc_311", "weather", "citibike", "subway_arrivals"):
            want = gzip.decompress((out / "feeds" / f"{key}.json.gz").read_bytes())
            r = c.get(f"/api/{key}", params={"limit": 3})
            assert r.status_code == 200
            assert r.content == want
        want_health = gzip.decompress((out / "health.json.gz").read_bytes())
        assert c.get("/api/health").content == want_health


def test_api_index_carries_demo_and_live_is_null(
    recorded: tuple[Path, Fakes], client: TestClient
) -> None:
    out, _ = recorded
    assert client.get("/api").json()["demo"] is None
    with TestClient(create_app(demo=out)) as c:
        demo = c.get("/api").json()["demo"]
    manifest = json.loads((out / "manifest.json").read_text())
    assert demo["enabled"] is True
    assert demo["recorded_at"] == manifest["recorded_at"]
    assert demo["source"] == str(out)
    assert demo["note"]


def test_timestamps_and_status_are_never_restamped(recorded: tuple[Path, Fakes]) -> None:
    out, _ = recorded
    stale_env = json.loads(gzip.decompress((out / "feeds" / "weather.json.gz").read_bytes()))
    # born_stale adapter: recorded as it was, a fetched_at older than its TTL.
    with TestClient(create_app(demo=out)) as c:
        got = c.get("/api/weather").json()
        down = c.get("/api/citibike").json()
        stream = c.get("/api/stream?feeds=weather&cycles=1&interval_s=0.5").text
    assert got["fetched_at"] == stale_env["fetched_at"]
    assert got["stale_after"] == stale_env["stale_after"]
    assert got["status"] == stale_env["status"]
    assert down["status"] == "error" and down["fetched_at"] is None
    assert json.dumps(stale_env["fetched_at"]) in stream


def test_stream_replays_recorded_events(recorded: tuple[Path, Fakes]) -> None:
    out, _ = recorded
    with TestClient(create_app(demo=out)) as c:
        text = c.get("/api/stream?feeds=nyc_311,weather&cycles=1&interval_s=0.5").text
    assert "event: ready" in text
    assert "event: nyc_311" in text and "event: weather" in text and "event: health" in text
    want = gzip.decompress((out / "feeds" / "nyc_311.json.gz").read_bytes()).decode()
    assert f"event: nyc_311\ndata: {want}\n\n" in text


def test_semantic_replay_and_unrecorded_query(recorded: tuple[Path, Fakes]) -> None:
    out, _ = recorded
    answers = json.loads(gzip.decompress((out / "semantic.json.gz").read_bytes()))
    with TestClient(create_app(demo=out)) as c:
        got = c.get("/api/semantic/city_now").json()
        want = next(a["answer"] for a in answers if a["name"] == "city_now")
        assert got == want
        assert got["asked_at"] == want["asked_at"]
        assert c.get("/api/semantic/city_now", params={"borough": "BROOKLYN"}).status_code == 404
        metric = next(a["args"]["metric"] for a in answers if a["name"] == "history")
        h = c.get("/api/semantic/history", params={"metric": metric, "limit": 24})
        assert h.status_code == 200
        assert h.json()["tool"] == "history_query"


def test_grid_in_demo_uses_recorded_311(recorded: tuple[Path, Fakes]) -> None:
    out, _ = recorded
    with TestClient(create_app(demo=out)) as c:
        body = c.get("/api/nyc_311/grid", params={"zoom": 12}).json()
    assert body["total_records"] == demo_mod.MAX_RECORDS
    assert sum(x["count"] for x in body["cells"]) == body["located_records"]


def test_demo_never_builds_services(recorded: tuple[Path, Fakes], monkeypatch) -> None:
    out, _ = recorded

    def boom(*a: object, **k: object) -> None:
        raise AssertionError("demo mode must not build live services")

    monkeypatch.setattr(svc_api, "build_services", boom)
    with TestClient(create_app(demo=out)) as c:
        assert c.get("/api/weather").status_code == 200


def test_missing_snapshot_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="record-demo"):
        demo_mod.load(tmp_path / "nope")


def test_bundled_snapshot_loads_and_stays_small() -> None:
    snap = demo_mod.load()
    assert set(snap.feeds) <= set(FEED_KEYS)
    assert snap.manifest["max_records"] == demo_mod.MAX_RECORDS
    total = sum(p.stat().st_size for p in demo_mod.DEFAULT_DEMO_DIR.rglob("*") if p.is_file())
    assert total < 3_000_000
    for key, raw in snap.feeds.items():
        env = json.loads(raw)
        assert len(env["records"]) <= demo_mod.MAX_RECORDS, key
        if env["status"] == "fresh":
            assert env["fetched_at"] and env["stale_after"], key


def test_cli_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert build_parser().parse_args([]).demo is None
    assert build_parser().parse_args(["--demo"]).demo == str(demo_mod.DEFAULT_DEMO_DIR)
    assert build_parser().parse_args(["--demo", "x"]).demo == "x"
    served: list[object] = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: served.append(app))
    main(["--demo", "--port", "9111"])
    assert hasattr(served[0], "routes")
    with pytest.raises(SystemExit):
        main(["--demo", str(tmp_path / "missing")])
    with pytest.raises(SystemExit):
        main(["--demo", "--reload"])
