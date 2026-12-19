"""/api/semantic/*: the SemanticAnswer over HTTP, 422 mapping, 30 s cache, no-store path."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from nyc_dash import semantic
from nyc_dash.app import create_app
from nyc_live.config import Settings
from nyc_live.services import Services
from nyc_live.services import semantic as sem
from tests.dash.conftest import Fakes, make_services

ANSWER_KEYS = {
    "semantic_version",
    "tool",
    "asked_at",
    "scope",
    "summary",
    "sections",
    "provenance",
    "counts",
}


def test_city_now_is_a_semantic_answer(client: TestClient) -> None:
    body = client.get("/api/semantic/city_now").json()
    assert set(body) >= ANSWER_KEYS
    assert body["tool"] == "city_now"
    assert body["sections"]


def test_transit_status_line_and_mode(client: TestClient) -> None:
    body = client.get("/api/semantic/transit_status", params={"line": "1"}).json()
    assert body["tool"] == "transit_status"
    assert set(body) >= ANSWER_KEYS


def test_is_it_unusual_and_history_are_answers(client: TestClient) -> None:
    unusual = client.get("/api/semantic/is_it_unusual")
    assert unusual.status_code == 200
    assert set(unusual.json()) >= ANSWER_KEYS
    hist = client.get(
        "/api/semantic/history", params={"metric": "citibike.bikes_available", "limit": 5}
    )
    assert hist.status_code == 200
    assert hist.json()["tool"] == "history_query"


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/api/semantic/city_now", {"borough": "Atlantis"}),
        ("/api/semantic/transit_status", {"line": "NOPE"}),
        ("/api/semantic/is_it_unusual", {"metric": "no.such.metric"}),
        ("/api/semantic/history", {"metric": "no.such.metric"}),
    ],
)
def test_value_error_is_422_with_detail(
    client: TestClient, path: str, params: dict[str, str]
) -> None:
    r = client.get(path, params=params)
    assert r.status_code == 422
    assert isinstance(r.json()["detail"], str)
    assert r.json()["detail"]


def test_history_requires_metric_and_validates_enums(client: TestClient) -> None:
    assert client.get("/api/semantic/history").status_code == 422
    r = client.get("/api/semantic/history", params={"metric": "x", "bucket": "fortnight"})
    assert r.status_code == 422


def test_no_store_returns_200_with_missing_sections(
    settings: Settings, http_client: httpx.AsyncClient, fakes: Fakes
) -> None:
    services = make_services(settings, http_client, fakes, None)
    with TestClient(create_app(services)) as c:
        r = c.get("/api/semantic/history", params={"metric": "citibike.bikes_available"})
        assert r.status_code == 200
        sections = r.json()["sections"]
        reasons = {s.get("reason") for s in sections.values() if s["kind"] == "missing"}
        assert "no_store" in reasons
        assert c.get("/api/semantic/is_it_unusual").status_code == 200


@pytest.fixture
def counted(services: Services, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    calls: list[int] = []
    real = sem.city_now

    async def spy(*a: Any, **k: Any) -> Any:
        calls.append(1)
        return await real(*a, **k)

    monkeypatch.setattr(sem, "city_now", spy)
    yield calls


def test_answers_are_cached_per_distinct_query(client: TestClient, counted: list[int]) -> None:
    client.get("/api/semantic/city_now")
    client.get("/api/semantic/city_now")
    assert len(counted) == 1
    client.get("/api/semantic/city_now", params={"borough": "BROOKLYN"})
    assert len(counted) == 2


def test_cache_expires_after_ttl() -> None:
    now = [0.0]
    cache = semantic.AnswerCache(ttl_s=30.0, clock=lambda: now[0])
    calls: list[int] = []

    async def compute() -> dict[str, Any]:
        calls.append(1)
        return {"n": len(calls)}

    async def run() -> list[dict[str, Any]]:
        out = [await cache.get("k", compute)]
        now[0] = 29.9
        out.append(await cache.get("k", compute))
        now[0] = 30.1
        out.append(await cache.get("k", compute))
        return out

    assert asyncio.run(run()) == [{"n": 1}, {"n": 1}, {"n": 2}]


def test_errors_are_not_cached(client: TestClient) -> None:
    for _ in range(2):
        assert (
            client.get("/api/semantic/city_now", params={"borough": "Atlantis"}).status_code == 422
        )


def test_aware_treats_naive_as_utc() -> None:
    naive = datetime(2026, 1, 2, 3, 4)
    assert semantic.aware(naive) == naive.replace(tzinfo=UTC)
    assert semantic.aware(None) is None
    zoned = datetime(2026, 1, 2, tzinfo=UTC)
    assert semantic.aware(zoned) is zoned


def test_naive_at_reaches_service_as_utc(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[datetime | None] = []
    real = sem.is_it_unusual

    async def spy(svc: Services, **kw: Any) -> Any:
        seen.append(kw["at"])
        return await real(svc, **kw)

    monkeypatch.setattr(sem, "is_it_unusual", spy)
    client.get("/api/semantic/is_it_unusual", params={"at": "2026-01-02T03:04:00"})
    assert seen == [datetime(2026, 1, 2, 3, 4, tzinfo=UTC)]
