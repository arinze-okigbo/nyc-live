"""511NY is disabled while `NY511_API_KEY` is unset, and comes back when it is set.

Owner request 2026-12-19: while NYSDOT issues the key, the two 511NY feeds must not show
as permanent errors in health, the ledger or the dashboard. They stay registered so that
setting the key and restarting re-enables them with no code change.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nyc_dash.api import health_payload, ledger_payload
from nyc_dash.app import create_app
from nyc_live.config import Settings
from nyc_live.contracts import FeedName
from nyc_live.feeds import KEY_PENDING_FEEDS
from nyc_live.services import Services, build_services

NY511 = {FeedName.NY511_CAMERAS, FeedName.NY511_EVENTS}


def _settings(tmp_path: Path, key: str | None) -> Settings:
    extra = {"NY511_API_KEY": key} if key is not None else {}
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        NYC_LIVE_DATA_DIR=tmp_path / "data",
        **extra,
    )


@pytest.fixture
async def no_key(tmp_path: Path) -> AsyncIterator[Services]:
    svc = build_services(_settings(tmp_path, None), open_store=False)
    yield svc
    await svc.aclose()


@pytest.fixture
async def with_key(tmp_path: Path) -> AsyncIterator[Services]:
    svc = build_services(_settings(tmp_path, "test-key-not-real"), open_store=False)
    yield svc
    await svc.aclose()


def test_the_pending_set_is_exactly_511ny() -> None:
    assert KEY_PENDING_FEEDS == NY511


async def test_without_key_511ny_is_absent_from_health_ledger_and_warmup(
    no_key: Services,
) -> None:
    reg = no_key.registry
    assert set(reg.names()) >= NY511  # still registered: code paths intact
    assert not NY511 & {h.feed for h in reg.health()}
    assert not NY511 & set(reg.enabled_names())
    assert not NY511 & {f.name for f in reg.due()}
    assert all(reg[n].disabled for n in NY511)
    health_feeds = {f["feed"] for f in health_payload(no_key)["feeds"]}
    ledger_feeds = {f["feed"] for f in ledger_payload(no_key)["feeds"]}
    assert not {n.value for n in NY511} & (health_feeds | ledger_feeds)
    # Nothing else is hidden: every other registered feed is still reported.
    assert health_feeds == {n.value for n in reg.names()} - {n.value for n in NY511}


async def test_without_key_a_direct_request_is_honest_and_never_fetches(
    no_key: Services,
) -> None:
    feed = no_key.registry[FeedName.NY511_EVENTS]
    env = await feed.get()
    assert env.status == "error" and env.records == []
    assert env.error is not None and env.error.kind.value == "not_configured"
    assert feed.history() == []  # no fetch attempt recorded
    assert feed.disabled  # still hidden from health after the request


async def test_with_key_511ny_is_back_in_health_and_due(with_key: Services) -> None:
    reg = with_key.registry
    by_feed = {h.feed: h for h in reg.health()}
    for name in NY511:
        assert not reg[name].disabled
        assert by_feed[name].configured and by_feed[name].status == "never_fetched"
    assert {f.name for f in reg.due()} >= NY511
    assert set(reg.enabled_names()) >= NY511


def test_mta_bus_without_key_still_reports_not_configured(no_key: Services) -> None:
    # Only 511NY is disabled; the Bus Time gate keeps its existing honest error.
    by_feed = {h.feed: h for h in no_key.registry.health()}
    bus = by_feed[FeedName.MTA_BUS]
    assert bus.status == "error" and not bus.configured


def test_dashboard_endpoints_without_key(no_key: Services) -> None:
    with TestClient(create_app(no_key)) as c:
        health = c.get("/api/health").json()
        assert not {"ny511_cameras", "ny511_events"} & {f["feed"] for f in health["feeds"]}
        ledger = c.get("/api/ledger").json()
        assert not {"ny511_cameras", "ny511_events"} & {f["feed"] for f in ledger["feeds"]}
        env = c.get("/api/ny511_events").json()
        assert env["status"] == "error" and env["error"]["kind"] == "not_configured"


def test_sidebar_hides_the_pending_layer() -> None:
    js = (
        Path(__file__).parents[2] / "packages/nyc-dash/src/nyc_dash/static/js/status-panel.js"
    ).read_text()
    assert 'const KEY_PENDING_LAYERS = new Set(["ny511_events"]);' in js
    assert "row.hidden = pending;" in js
