"""GET /api/places/neighborhoods: the small NTA search index behind neighbourhood search.

Boundary polygons are real: the trimmed `tests/fixtures/civic/boundaries_*.json` responses,
parsed with the production row parsers (see tests/services/test_places.py).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from nyc_dash.api import neighborhoods_payload
from nyc_dash.app import create_app
from nyc_live.config import Settings
from nyc_live.contracts import FeedName
from tests.mcp.conftest import DownAdapter, StaticAdapter
from tests.services.test_places import make_services, real_boundaries


async def test_index_lists_ntas_only_with_point_bbox_and_provenance(settings: Settings) -> None:
    svc = make_services(settings, [StaticAdapter(FeedName.BOUNDARIES, real_boundaries())])
    body = await neighborhoods_payload(svc)
    assert body["status"] == "fresh"
    assert body["fetched_at"] and body["stale_after"]
    ntas = [b for b in real_boundaries() if b.kind == "nta"]
    assert body["count"] == len(ntas) == len(body["neighborhoods"])
    names = [h["name"] for h in body["neighborhoods"]]
    assert names == sorted(names)
    assert not any(b.name in names for b in real_boundaries() if b.kind == "borough")
    for hood in body["neighborhoods"]:
        west, south, east, north = hood["bbox"]
        assert west < east and south < north
        assert set(hood) == {"id", "name", "borough", "lat", "lon", "bbox"}  # no polygons


async def test_down_feed_is_an_empty_error_never_a_remembered_list(settings: Settings) -> None:
    svc = make_services(settings, [DownAdapter(FeedName.BOUNDARIES)])
    body = await neighborhoods_payload(svc)
    assert body["status"] == "error"
    assert body["neighborhoods"] == [] and body["count"] == 0
    assert body["error"] is not None


async def test_unregistered_feed_says_so(settings: Settings) -> None:
    body = await neighborhoods_payload(make_services(settings, []))
    assert body["status"] == "error"
    assert body["error"]["kind"] == "not_configured"


@pytest.mark.parametrize("down", [False, True])
def test_route_and_cache_header(settings: Settings, down: bool) -> None:
    adapter = (
        DownAdapter(FeedName.BOUNDARIES)
        if down
        else StaticAdapter(FeedName.BOUNDARIES, real_boundaries())
    )
    app = create_app(make_services(settings, [adapter]))
    with TestClient(app) as client:
        assert client.get("/api").json()["neighborhoods"] == "/api/places/neighborhoods"
        resp = client.get("/api/places/neighborhoods")
    assert resp.status_code == 200
    expected = "no-store" if down else "public, max-age=3600"
    assert resp.headers["cache-control"] == expected
