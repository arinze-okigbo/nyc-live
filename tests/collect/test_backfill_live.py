"""backfill against the real Socrata endpoints (NYC_LIVE_TESTS=1)."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from nyc_collect.backfill import backfill
from nyc_live.config import Settings
from nyc_live.http import make_client
from nyc_live.services.semantic.metrics import BOROUGHS
from nyc_live.store import Store

NY = ZoneInfo("America/New_York")

pytestmark = pytest.mark.live


async def test_backfill_one_week_live() -> None:
    settings = Settings()
    with Store(":memory:") as store:
        async with make_client(settings) as client:
            report = await backfill(client, settings, store, weeks=1)
        assert report.failures == {}
        assert report.requests > 0

        weekdays = store.execute(
            "SELECT count(DISTINCT dayofweek(ts AT TIME ZONE 'America/New_York')), count(*), min(value) "
            "FROM metric_samples WHERE metric='nyc311.requests' AND scope_type='city'"
        )
        assert weekdays[0][0] == 7  # every weekday in the 7-day window
        assert weekdays[0][1] == 7
        assert weekdays[0][2] > 0

        for metric in ("nyc311.requests", "collisions.crashes", "collisions.injured"):
            over = store.execute(
                "SELECT count(*) FROM metric_samples b JOIN metric_samples c "
                "ON c.metric=b.metric AND c.ts=b.ts AND c.scope_type='city' "
                "WHERE b.metric=? AND b.scope_type='borough' AND b.value > c.value",
                [metric],
            )
            assert over[0][0] == 0
            boroughs = {
                r[0]
                for r in store.execute(
                    "SELECT DISTINCT scope_id FROM metric_samples "
                    "WHERE metric=? AND scope_type='borough'",
                    [metric],
                )
            }
            assert boroughs == set(BOROUGHS)

        newest = store.execute("SELECT max(ts) FROM metric_samples")[0][0]
        today_midnight = datetime.now(NY).replace(hour=0, minute=0, second=0, microsecond=0)
        assert newest < today_midnight
