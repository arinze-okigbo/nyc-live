"""Lane HERO: the hero strip (clock + city sentence), honest freshness wording, Pause
updates (WCAG 2.2.2) and the single polite live region.

Static checks read the shipped JS/CSS. Browser checks drive the real page against the
`app` fixture (tests/dash/conftest.py: fake adapters, MTA Bus and 511NY cameras not
configured). The CDN and the SSE stream are blocked, as in test_layout_tabs.py, so the
page runs offline on its first GETs and the polling fallback.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi import FastAPI

from nyc_dash import STATIC_DIR
from tests.dash.test_first_paint import BLOCKED_PATTERNS, launch_chromium, playwright_api, serve

JS = STATIC_DIR / "js"
CSS = STATIC_DIR / "css"
HERO_JS = (JS / "hero.js").read_text()
DATA_SYNC_JS = (JS / "data-sync.js").read_text()
STATUS_JS = (JS / "status-panel.js").read_text()
CHROME_CSS = (CSS / "chrome.css").read_text()
HERO_CSS = (CSS / "hero.css").read_text()


# --- static ---------------------------------------------------------------------------


def test_clock_is_new_york_time_via_intl() -> None:
    assert 'const HERO_TZ = "America/New_York";' in HERO_JS
    assert "new Intl.DateTimeFormat(" in HERO_JS
    assert "timeZone: HERO_TZ" in HERO_JS
    # Seconds stop under prefers-reduced-motion and while paused.
    assert "prefers-reduced-motion: reduce" in HERO_JS
    assert "return !updatesPaused && !(heroReducedMotion && heroReducedMotion.matches);" in HERO_JS


def test_pause_drops_pushes_and_polls_and_resume_refetches() -> None:
    # SSE frames and polled envelopes are dropped while paused...
    assert "if (updatesPaused && key !== SUBWAY_SHAPES_KEY) return;" in DATA_SYNC_JS
    assert DATA_SYNC_JS.count("if (updatesPaused) return;") >= 3
    # ...and resuming fetches everything now instead of replaying the paused state.
    resume = DATA_SYNC_JS[DATA_SYNC_JS.index("function setUpdatesPaused") :]
    resume = resume[: resume.index("\n}\n")]
    assert "updatesPaused = next;" in resume
    assert "return refreshAll();" in resume


def test_live_dot_is_static_amber() -> None:
    assert '#connection-badge[data-mode="live"]::before { background: var(--brand); }' in CHROME_CSS
    assert "live-pulse" not in CHROME_CSS


def test_status_vocabulary_has_awaiting_key_for_not_configured() -> None:
    assert (
        'const STATE_WORD = { live: "Live", stale: "Stale", down: "Down", awaiting: "Awaiting key" };'
        in STATUS_JS
    )
    assert 'error.kind === "not_configured"' in STATUS_JS
    assert "f.configured === false || isNotConfigured(f.last_error)" in STATUS_JS
    # The old vague wording is gone.
    assert "feeds fresh" not in STATUS_JS


def test_repeated_no_history_line_is_hidden_on_tiles_only() -> None:
    assert '.now-tile .now-spark[data-state="missing"] { display: none; }' in CHROME_CSS


def test_hero_summary_clamps_to_two_lines() -> None:
    assert "-webkit-line-clamp: 2;" in HERO_CSS  # desktop; phones clamp to one (below)


# --- browser ----------------------------------------------------------------------------


@contextmanager
def open_page(
    app: FastAPI,
    *,
    viewport: tuple[int, int] = (1440, 900),
    mobile: bool = False,
    reduced_motion: bool = False,
) -> Iterator[tuple[Any, list[str], list[str]]]:
    api: Any = playwright_api()
    with serve(app) as base, api.sync_playwright() as pw:
        browser: Any = launch_chromium(pw)
        try:
            context = browser.new_context(
                viewport={"width": viewport[0], "height": viewport[1]},
                is_mobile=mobile,
                has_touch=mobile,
                reduced_motion="reduce" if reduced_motion else "no-preference",
            )
            page = context.new_page()
            errors: list[str] = []
            requests: list[str] = []
            page.on(
                "console",
                lambda m: (
                    errors.append(m.text)
                    if m.type == "error" and "Failed to load resource" not in m.text
                    else None
                ),
            )
            page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
            page.on("request", lambda r: requests.append(r.url))
            for pattern in (*BLOCKED_PATTERNS, "**/api/stream**"):
                page.route(pattern, lambda route: route.abort())
            page.goto(base + "/", wait_until="load")
            page.wait_for_selector('#hero-summary[data-state="ready"]', timeout=15_000)
            page.wait_for_function(
                "() => document.getElementById('health-badge').dataset.status !== 'loading'"
            )
            yield page, errors, requests
        finally:
            browser.close()


@pytest.mark.slow
def test_hero_sentence_and_freshness_say_awaiting_key_not_down(app: FastAPI) -> None:
    with open_page(app) as (page, errors, _requests):
        summary = page.text_content("#hero-summary") or ""
        health = page.text_content("#health-badge") or ""
        clock = page.text_content("#hero-clock") or ""
        assert "trains on" in summary, summary
        # MTA Bus is not configured in the fixture: it is left out of the sentence, never
        # called down. (Air quality is not registered in the fixture at all, so the
        # page honestly says that one is down.)
        assert "buses" not in summary.lower(), summary
        assert "Air quality down" in summary, summary
        assert re.search(r"\d+ of \d+ feeds current", health), health
        assert "awaiting key" in health, health
        assert "down" not in health, health
        assert "ET" in clock and re.search(r"\d{1,2}:\d{2}", clock), clock
        # Numbers are strong, and each segment names its source.
        titles = page.eval_on_selector_all(".hero-seg", "ns => ns.map((n) => n.title)")
        assert titles and all(t.startswith("Source: ") for t in titles), titles
        assert page.locator(".hero-seg strong.hero-num").count() >= 2
        # One polite region for data; the status chip no longer speaks on every tick.
        assert page.locator("[aria-live]#hero-live").count() == 1
        assert page.get_attribute("#hero-live", "aria-live") == "polite"
        assert page.get_attribute("#status-chip", "aria-live") is None
        assert errors == [], errors


@pytest.mark.slow
def test_pause_holds_the_page_and_resume_refetches(app: FastAPI) -> None:
    with open_page(app) as (page, errors, requests):
        page.keyboard.press("p")
        assert page.get_attribute("#pause-button", "aria-pressed") == "true"
        assert "Resume updates" in (page.text_content("#pause-button") or "")
        assert re.fullmatch(
            r"Paused at \d{1,2}:\d{2} (AM|PM)", page.text_content("#hero-paused") or ""
        )
        assert page.is_visible("#hero-paused")
        # The connection pill never says "Live" over held data.
        assert page.get_attribute("#connection-badge", "data-mode") == "paused"
        assert (page.text_content("#connection-badge") or "").strip() == "Paused"
        before_updated = page.text_content("#updated")
        before_tile = page.text_content("#now-trains")
        # A polling tick while paused fetches and applies nothing.
        seen = len(requests)
        page.evaluate("() => refreshAll()")
        page.wait_for_timeout(600)
        assert not [u for u in requests[seen:] if "/api/subway_arrivals" in u]
        assert page.text_content("#updated") == before_updated
        assert page.text_content("#now-trains") == before_tile
        # Resume: everything is fetched again, at once.
        seen = len(requests)
        with page.expect_request(lambda r: "/api/health" in r.url):
            page.click("#pause-button")
        assert page.get_attribute("#pause-button", "aria-pressed") == "false"
        assert "Pause updates" in (page.text_content("#pause-button") or "")
        page.wait_for_function(
            "(b) => document.getElementById('updated').textContent !== b", arg=before_updated
        )
        fetched = requests[seen:]
        for key in ("subway_arrivals", "citibike", "weather", "health"):
            assert any(f"/api/{key}" in u for u in fetched), (key, fetched)
        assert page.is_hidden("#hero-paused")
        assert page.get_attribute("#connection-badge", "data-mode") != "paused"
        assert errors == [], errors


@pytest.mark.slow
def test_p_is_ignored_while_typing_or_with_modifiers(app: FastAPI) -> None:
    with open_page(app) as (page, _errors, _requests):
        page.focus("#search-input")
        page.keyboard.press("p")
        assert page.get_attribute("#pause-button", "aria-pressed") == "false"
        page.locator("#search-input").blur()
        # Ctrl/Cmd+P is the browser's print shortcut; Alt+P stands in for the modifier rule.
        page.keyboard.press("Alt+p")
        assert page.get_attribute("#pause-button", "aria-pressed") == "false"


@pytest.mark.slow
def test_freshness_sentence_counts_awaiting_key_separately(app: FastAPI) -> None:
    """healthSentence over a hand-built health payload (test input, never displayed)."""
    payload = {
        "feeds": [
            {"feed": "citibike", "configured": True, "status": "fresh", "last_error": None},
            {"feed": "weather", "configured": True, "status": "stale", "last_error": None},
            {
                "feed": "nyc_311",
                "configured": True,
                "status": "error",
                "last_error": {"kind": "upstream_http", "message": "HTTP 500"},
            },
            {"feed": "ny511_events", "configured": False, "status": "never_fetched"},
            {
                "feed": "ny511_cameras",
                "configured": True,
                "status": "error",
                "last_error": {"kind": "not_configured", "message": "missing key"},
            },
            # The real shape since the backend change: unconfigured feeds report error
            # with kind not_configured straight away.
            {
                "feed": "mta_bus",
                "configured": False,
                "status": "error",
                "last_error": {"kind": "not_configured", "message": "feed not configured"},
            },
            {"feed": "lirr", "configured": True, "status": "never_fetched", "last_error": None},
        ]
    }
    with open_page(app) as (page, _errors, _requests):
        text = page.evaluate("(p) => healthSentence(healthSummary(p))", payload)
    assert text == "1 of 3 feeds current · 1 stale · 311 down · 511NY, MTA Bus Time awaiting key", (
        text
    )


@pytest.mark.slow
def test_phone_hero_fits_390_without_overflow(app: FastAPI) -> None:
    with open_page(app, viewport=(390, 844), mobile=True) as (page, errors, _requests):
        overflow = page.evaluate(
            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
        )
        assert overflow <= 0, overflow
        assert page.is_visible("#hero-clock")
        assert page.is_visible("#hero-summary")
        # Every registered fixture feed is current: the freshness line waits for More
        # (the status dot carries "all current"); it shows when expanded.
        assert not page.is_visible("#hero-fresh")
        assert not page.is_visible("#health-badge")
        lines = page.evaluate(
            """() => { const n = document.getElementById('hero-summary');
                 const lh = parseFloat(getComputedStyle(n).lineHeight);
                 return n.getBoundingClientRect().height / lh; }"""
        )
        assert lines <= 1.05, lines  # collapsed: one line
        page.click("#hero-more")
        assert page.is_visible("#hero-fresh")
        # The pause control keeps a 44px hit area (36px box + 4px ::after each side).
        box = page.locator("#pause-button").bounding_box()
        assert box and box["height"] >= 36, box
        assert errors == [], errors


@pytest.mark.slow
def test_reduced_motion_shows_no_ticking_seconds(app: FastAPI) -> None:
    with open_page(app, reduced_motion=True) as (page, _errors, _requests):
        assert page.locator(".hero-clock-sec").count() == 0
    with open_page(app) as (page, _errors, _requests):
        assert page.locator(".hero-clock-sec").count() == 1


def test_phone_hero_collapses_to_one_line_with_a_toggle() -> None:
    assert 'more.setAttribute("aria-controls", "hero-summary")' in HERO_JS
    assert 'more.setAttribute("aria-expanded", "false")' in HERO_JS
    assert "-webkit-line-clamp: 1;" in HERO_CSS
    # Degraded freshness is never hidden behind the toggle.
    assert '.hero-fresh[data-state="degraded"]' in HERO_CSS


@pytest.mark.slow
def test_phone_header_is_compact_and_expands(app: FastAPI) -> None:
    with open_page(app, viewport=(390, 844), mobile=True) as (page, errors, _requests):
        collapsed = page.evaluate("document.getElementById('topbar').offsetHeight")
        assert collapsed <= 110, collapsed
        assert page.is_visible("#hero-more")
        # Every registered fixture feed is current, so the line is "ok" and waits for More.
        assert page.get_attribute("#hero-fresh", "data-state") == "ok"
        assert not page.is_visible("#hero-fresh")
        page.click("#hero-more")
        assert page.is_visible("#hero-fresh")
        assert page.get_attribute("#hero-more", "aria-expanded") == "true"
        assert page.evaluate("document.getElementById('topbar').offsetHeight") > collapsed
        page.focus("#hero-more")
        page.keyboard.press("Enter")
        assert page.get_attribute("#hero-more", "aria-expanded") == "false"
        overflow = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        assert overflow <= 0, overflow
        assert errors == [], errors
    with open_page(app) as (page, _errors, _requests):
        assert not page.is_visible("#hero-more")


@pytest.mark.slow
def test_phone_header_keeps_degraded_freshness_visible(
    services: Any, fakes: Any, frozen_now: Any
) -> None:
    from nyc_dash.app import create_app  # noqa: PLC0415
    from nyc_live.contracts import FeedName  # noqa: PLC0415

    fakes.kill(FeedName.CITIBIKE)
    with open_page(create_app(services), viewport=(390, 844), mobile=True) as (page, errors, _r):
        page.wait_for_function(
            "() => document.getElementById('hero-fresh').dataset.state === 'degraded'",
            timeout=15_000,
        )
        assert page.is_visible("#hero-fresh")  # collapsed, yet shown: something is down
        assert "down" in (page.text_content("#hero-fresh") or "")
        assert errors == [], errors
