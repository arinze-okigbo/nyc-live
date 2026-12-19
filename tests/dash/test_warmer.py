"""The dashboard's feed warmer refreshes expired feeds on its own."""

from __future__ import annotations

import pytest

from nyc_dash.warmer import FeedWarmer
from nyc_live.services import Services


async def test_cycle_refreshes_expired_feeds(services: Services) -> None:
    before = {h.feed: h.status for h in services.registry.health()}
    assert "never_fetched" in before.values()
    warmer = FeedWarmer(services, interval_s=30, startup_delay_s=0)
    await warmer.cycle()
    after = {h.feed: h.status for h in services.registry.health()}
    configured = {h.feed for h in services.registry.health() if h.configured}
    assert all(after[f] != "never_fetched" for f in configured)
    assert warmer.cycles == 1


def test_env_switch_and_bad_values(monkeypatch: pytest.MonkeyPatch, services: Services) -> None:
    monkeypatch.setenv("NYC_DASH_WARM_INTERVAL_S", "0")
    assert not FeedWarmer(services).enabled
    monkeypatch.setenv("NYC_DASH_WARM_INTERVAL_S", "nope")
    assert FeedWarmer(services).interval_s == 30.0
