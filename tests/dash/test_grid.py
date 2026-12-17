"""/api/nyc_311/grid: the whole snapshot binned like the frontend's city clusters."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from nyc_dash.app import create_app
from nyc_dash.grid import CLUSTER_CELL_PX, mercator_px
from nyc_live.config import Settings
from nyc_live.contracts import FeedName, ServiceRequest, now_utc
from tests.dash.conftest import Fakes, build_fakes, make_services


def rec(key: str, lat: float | None, lon: float | None, ctype: str, boro: str | None):
    return ServiceRequest(
        unique_key=key,
        created_at=now_utc(),
        closed_at=None,
        agency="NYPD",
        complaint_type=ctype,
        descriptor=None,
        status="Open",
        borough=boro,
        lat=lat,
        lon=lon,
    )


def records() -> list[ServiceRequest]:
    out = [rec(f"m{i}", 40.7580 + i * 1e-5, -73.9855, "Noise", "MANHATTAN") for i in range(5)]
    out += [rec("m5", 40.7580, -73.9855, "Heat", "MANHATTAN")]
    out += [rec(f"b{i}", 40.6500, -73.9500, "Pothole", "BROOKLYN") for i in range(3)]
    out += [rec("nolocation", None, None, "Noise", "BROOKLYN")]
    return out


def make_client(settings: Settings, http: httpx.AsyncClient, fakes: Fakes) -> TestClient:
    fakes.adapters[FeedName.NYC_311].records = records()
    return TestClient(create_app(make_services(settings, http, fakes, None)))


@pytest.fixture
def grid_client(settings: Settings, http_client: httpx.AsyncClient, fakes: Fakes):
    with make_client(settings, http_client, fakes) as c:
        yield c


def test_counts_sum_to_located_records(grid_client: TestClient) -> None:
    body = grid_client.get("/api/nyc_311/grid", params={"zoom": 10}).json()
    assert body["feed"] == "nyc_311"
    assert body["status"] == "fresh"
    assert body["total_records"] == 10
    assert body["located_records"] == 9
    assert sum(c["count"] for c in body["cells"]) == body["located_records"]
    assert body["zoom"] == 10
    assert body["error"] is None and body["fetched_at"] and body["stale_after"]


def test_top_type_and_centroid(grid_client: TestClient) -> None:
    body = grid_client.get("/api/nyc_311/grid", params={"zoom": 8}).json()
    by_type = {c["top_type"]: c for c in body["cells"]}
    assert set(by_type) == {"Noise", "Pothole"}
    assert by_type["Noise"]["count"] == 6
    assert by_type["Noise"]["lat"] == pytest.approx(40.7580, abs=1e-4)
    assert by_type["Noise"]["lon"] == pytest.approx(-73.9855)


def test_zoom_splits_cells_like_the_frontend(grid_client: TestClient) -> None:
    low = grid_client.get("/api/nyc_311/grid", params={"zoom": 8}).json()
    high = grid_client.get("/api/nyc_311/grid", params={"zoom": 16}).json()
    assert len(high["cells"]) >= len(low["cells"])
    # Same arithmetic as map-layers.js gridClusters(): 512px tiles, 80px cells.
    scale = 512 * 2**16
    x, y = mercator_px(-73.9855, 40.7580, scale)
    assert 0 <= x < scale and 0 <= y < scale
    assert CLUSTER_CELL_PX == 80


def test_borough_filter(grid_client: TestClient) -> None:
    body = grid_client.get("/api/nyc_311/grid", params={"zoom": 10, "borough": "bk"}).json()
    assert body["total_records"] == 4
    assert body["located_records"] == 3
    assert [c["top_type"] for c in body["cells"]] == ["Pothole"]
    assert grid_client.get("/api/nyc_311/grid", params={"borough": "Atlantis"}).status_code == 422


def test_zoom_bounds(grid_client: TestClient) -> None:
    assert grid_client.get("/api/nyc_311/grid", params={"zoom": 7}).status_code == 422
    assert grid_client.get("/api/nyc_311/grid", params={"zoom": 17}).status_code == 422


def test_error_envelope_has_no_cells(settings: Settings, http_client: httpx.AsyncClient) -> None:
    fakes = build_fakes(now_utc(), down={FeedName.NYC_311})
    with TestClient(create_app(make_services(settings, http_client, fakes, None))) as c:
        body = c.get("/api/nyc_311/grid", params={"zoom": 11}).json()
    assert body["status"] == "error"
    assert body["error"]["message"]
    assert body["cells"] == []
    assert body["total_records"] == 0 and body["located_records"] == 0


def test_uses_whole_snapshot_not_a_page(grid_client: TestClient) -> None:
    page = grid_client.get("/api/nyc_311", params={"limit": 2}).json()
    assert len(page["records"]) == 2
    body = grid_client.get("/api/nyc_311/grid", params={"zoom": 10}).json()
    assert body["total_records"] == 10
