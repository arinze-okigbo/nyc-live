"""data_catalog and feed_health_report, offline. Inputs are labelled synthetic fakes."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any, cast

import httpx
import pytest

from nyc_live.cache import CachedFeed, FeedRegistry
from nyc_live.config import Settings
from nyc_live.contracts import ErrorKind, FeedName, now_utc
from nyc_live.feeds import ADAPTER_SPECS
from nyc_live.services.registry import Services
from nyc_live.services.semantic.catalog import TOOLS, data_catalog, feed_health_report
from nyc_live.services.semantic.metrics import METRICS
from nyc_live.services.semantic.types import Missing, Section
from nyc_live.store import Store
from tests.mcp.conftest import DownAdapter, StaticAdapter

KEY_GATED = {FeedName.MTA_BUS, FeedName.NY511_CAMERAS}


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as c:
        yield c


def make_services(
    settings: Settings,
    http: httpx.AsyncClient,
    *,
    down: dict[FeedName, ErrorKind] | None = None,
    store: Store | None = None,
    drop: frozenset[FeedName] = frozenset(),
) -> tuple[Services, list[Any]]:
    down = down or {}
    adapters: list[Any] = []
    for spec in ADAPTER_SPECS:
        if spec.feed in drop:
            continue
        if spec.feed in down:
            adapters.append(DownAdapter(spec.feed, kind=down[spec.feed]))
        else:
            adapters.append(StaticAdapter(spec.feed, [], configured=spec.feed not in KEY_GATED))
    svc = Services(
        settings=settings,
        client=http,
        registry=FeedRegistry(CachedFeed(a) for a in adapters),
        frames=cast(Any, None),
        store=store,
    )
    return svc, adapters


def sec(ans: Any, name: str) -> Section:
    s = ans.sections[name]
    assert isinstance(s, Section), s
    return s


# -- data_catalog ---------------------------------------------------------------------


def test_catalog_lists_all_22_registered_feeds(settings: Settings, http: httpx.AsyncClient) -> None:
    assert len(ADAPTER_SPECS) == 22
    svc, _ = make_services(settings, http)
    ans = data_catalog(svc)
    feeds = sec(ans, "feeds").data["feeds"]
    assert [f["feed"] for f in feeds] == [s.feed.value for s in ADAPTER_SPECS]
    assert len({f["feed"] for f in feeds}) == 22
    assert all(f["registered"] for f in feeds)
    assert all(f["owner"].startswith(("feed-", "orchestrator")) for f in feeds)
    assert ans.counts["feeds"] == 22
    bus = next(f for f in feeds if f["feed"] == "mta_bus")
    assert (bus["needs_key"], bus["key_env"], bus["configured"]) == (
        True,
        "MTA_BUS_TIME_API_KEY",
        False,
    )
    assert bus["status"] == "not_configured"
    sub = next(f for f in feeds if f["feed"] == "mta_subway")
    assert sub["needs_key"] is False and sub["ttl_s"] == 30.0
    assert sub["status"] == "never_fetched" and sub["last_ok_at"] is None


async def test_catalog_feed_health_reflects_fetch_and_failure(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    svc, _ = make_services(settings, http, down={FeedName.CITIBIKE: ErrorKind.UPSTREAM_HTTP})
    await svc.registry[FeedName.MTA_SUBWAY].get()
    await svc.registry[FeedName.CITIBIKE].get()
    feeds = {f["feed"]: f for f in sec(data_catalog(svc), "feeds").data["feeds"]}
    assert feeds["mta_subway"]["status"] == "fresh"
    assert feeds["mta_subway"]["record_count"] == 0
    assert feeds["mta_subway"]["last_ok_at"] is not None
    assert feeds["citibike"]["status"] == "error"


def test_catalog_unregistered_feed_still_listed(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    svc, _ = make_services(settings, http, drop=frozenset({FeedName.COLLISIONS}))
    feeds = sec(data_catalog(svc), "feeds").data["feeds"]
    assert len(feeds) == 22
    c = next(f for f in feeds if f["feed"] == "collisions")
    assert c["registered"] is False and c["status"] == "not_configured"


def test_catalog_metrics_tables_tools_with_store(
    settings: Settings, http: httpx.AsyncClient, store: Store
) -> None:
    t0 = now_utc().replace(minute=0, second=0, microsecond=0)
    for i in range(3):
        store.execute(
            "INSERT INTO metric_samples VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                "subway.trains_active",
                "city",
                "nyc",
                t0 - timedelta(hours=i),
                100.0 + i,
                5,
                None,
                None,
                "mta_subway",
                "test",
            ],
        )
    svc, _ = make_services(settings, http, store=store)
    ans = data_catalog(svc)

    m = sec(ans, "metrics")
    assert m.data["metrics_total"] == len(METRICS) == len(m.data["metrics"])
    by_name = {r["name"]: r for r in m.data["metrics"]}
    s = by_name["subway.trains_active"]["samples"]
    assert s["rows"] == 3
    assert s["oldest_ts"] < s["newest_ts"]
    assert by_name["subway.headway_s_median"]["proxy_note"]
    assert by_name["nyc311.requests"]["lag_note"]
    assert by_name["weather.temperature_c"]["samples"] == {
        "rows": 0,
        "oldest_ts": None,
        "newest_ts": None,
    }
    assert m.data["samples_total"] == 3

    t = sec(ans, "tables")
    tables = {r["table"]: r["rows"] for r in t.data["tables"]}
    assert tables["metric_samples"] == 3
    assert tables["cameras"] == 0
    assert len(tables) == t.data["tables_total"] == 10
    assert all(p.feed.startswith("warehouse:") for p in t.provenance)

    tools = sec(ans, "tools").data["tools"]
    assert [x["tool"] for x in tools] == [n for n, _ in TOOLS]
    assert {x["tool"] for x in tools} == {
        "city_now",
        "what_changed",
        "near_me",
        "transit_status",
        "crowd_level",
        "is_it_unusual",
        "history_query",
        "feed_health",
        "data_catalog",
    }
    assert all(x["purpose"] for x in tools)
    assert any("3 samples" in line for line in ans.summary)


def test_catalog_store_none_keeps_metric_definitions_and_misses_tables(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    svc, _ = make_services(settings, http, store=None)
    ans = data_catalog(svc)
    t = ans.sections["tables"]
    assert isinstance(t, Missing) and t.reason == "no_store"
    m = sec(ans, "metrics")  # definitions are static: still listed, coverage unknown (null)
    assert m.data["metrics_total"] == len(METRICS)
    assert m.data["samples_total"] is None
    assert all(row["samples"] is None for row in m.data["metrics"])
    assert m.provenance[0].status == "error" and "no_store" in (m.provenance[0].error or "")
    assert len(sec(ans, "feeds").data["feeds"]) == 22  # feeds still works
    assert "tools" in ans.sections and isinstance(ans.sections["tools"], Section)
    assert ans.counts["metrics"] == len(METRICS)
    assert any("coverage unknown" in line for line in ans.summary)


# -- feed_health_report ---------------------------------------------------------------


async def test_health_report_before_any_fetch(settings: Settings, http: httpx.AsyncClient) -> None:
    svc, adapters = make_services(settings, http)
    ans = await feed_health_report(svc)
    d = sec(ans, "feeds").data
    assert d["by_status"] == {
        "fresh": 0,
        "stale": 0,
        "error": 0,
        "not_configured": 2,
        "never_fetched": 20,
    }
    assert sum(d["by_status"].values()) == d["total"] == 22
    assert all(a.fetches == 0 for a in adapters)
    assert ans.scope == {"refresh": False}
    assert len(sec(ans, "feeds").provenance) == 22


async def test_health_report_refresh_fetches_every_feed(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    svc, adapters = make_services(settings, http)
    ans = await feed_health_report(svc, refresh=True)
    assert all(a.fetches == (0 if a.name in KEY_GATED else 1) for a in adapters)
    by = sec(ans, "feeds").data["by_status"]
    assert by["fresh"] == 20 and by["not_configured"] == 2 and by["never_fetched"] == 0
    assert ans.scope == {"refresh": True}


async def test_health_report_names_errored_feeds_with_kind(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    svc, _ = make_services(
        settings,
        http,
        down={
            FeedName.MTA_SUBWAY: ErrorKind.UPSTREAM_TIMEOUT,
            FeedName.LIRR: ErrorKind.UPSTREAM_PARSE,
        },
    )
    ans = await feed_health_report(svc, refresh=True)
    d = sec(ans, "feeds").data
    assert d["by_status"]["error"] == 2
    assert "mta_subway is in error (upstream_timeout)." in ans.summary
    assert "lirr is in error (upstream_parse)." in ans.summary
    row = next(f for f in d["feeds"] if f["feed"] == "mta_subway")
    assert row["status"] == "error" and row["error_kind"] == "upstream_timeout"
    assert row["consecutive_failures"] == 1
    assert row["error"].startswith("upstream_timeout:")
    p = next(p for p in sec(ans, "feeds").provenance if p.feed == "lirr")
    assert p.status == "error" and p.record_count == 0
    assert ans.counts["error"] == 2


async def test_health_report_counts_consecutive_failures(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    svc, _ = make_services(settings, http, down={FeedName.NYC_311: ErrorKind.UPSTREAM_HTTP})
    await feed_health_report(svc, refresh=True)
    ans = await feed_health_report(svc, refresh=True)
    row = next(f for f in sec(ans, "feeds").data["feeds"] if f["feed"] == "nyc_311")
    assert row["consecutive_failures"] == 2


async def test_health_report_not_configured_is_not_an_error_line(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    svc, _ = make_services(settings, http)
    ans = await feed_health_report(svc, refresh=True)
    assert not any("in error" in line for line in ans.summary)
    bus = next(f for f in sec(ans, "feeds").data["feeds"] if f["feed"] == "mta_bus")
    assert bus["status"] == "not_configured"


async def test_health_report_unregistered_feed_listed_as_not_configured(
    settings: Settings, http: httpx.AsyncClient
) -> None:
    svc, _ = make_services(settings, http, drop=frozenset({FeedName.BOUNDARIES}))
    ans = await feed_health_report(svc)
    row = next(f for f in sec(ans, "feeds").data["feeds"] if f["feed"] == "boundaries")
    assert row["registered"] is False and row["status"] == "not_configured"
