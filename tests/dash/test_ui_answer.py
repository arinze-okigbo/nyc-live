"""Answer panel, alerts attribution, mobile bottom sheet and tokens (UI upgrade, answer lane).

Static checks read the shipped CSS/JS. Browser checks run the real page from the `app`
fixture (tests/dash/conftest.py: synthetic records behind the real cache, never shown as
real NYC data) with the CDN blocked, like test_layout_tabs.py. Where a test needs an
endpoint to fail, it replaces that one response with an error envelope or an HTTP error;
no response is invented with data in it.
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

TOKENS_CSS = (STATIC_DIR / "css" / "tokens.css").read_text()
LAYOUT_CSS = (STATIC_DIR / "css" / "layout.css").read_text()
LAYERS_CSS = (STATIC_DIR / "css" / "layers-panel.css").read_text()
INSIGHTS_CSS = (STATIC_DIR / "css" / "insights.css").read_text()
ALERTS_CSS = (STATIC_DIR / "css" / "alerts-banner.css").read_text()
INSIGHTS_JS = (STATIC_DIR / "js" / "insights.js").read_text()
LAYOUT_JS = (STATIC_DIR / "js" / "layout.js").read_text()
ALERTS_JS = (STATIC_DIR / "js" / "alerts-banner.js").read_text()
UTILS_JS = (STATIC_DIR / "js" / "utils.js").read_text()

# Records navigator.geolocation calls; a call fails with PERMISSION_DENIED so no real
# location is ever involved.
GEO_STUB = """
window.__geoCalls = 0;
const deny = (ok, fail) => {
  window.__geoCalls += 1;
  setTimeout(() => fail({ code: 1, message: "denied by test" }), 0);
};
Object.defineProperty(navigator, "geolocation", {
  configurable: true,
  value: { getCurrentPosition: deny, watchPosition: (ok, fail) => { deny(ok, fail); return 1; },
           clearWatch: () => {} },
});
"""


# --- Static: tokens and accessibility -------------------------------------------------


def _hex(name: str) -> str:
    match = re.search(rf"--{name}:\s*(#[0-9a-fA-F]{{6}})", TOKENS_CSS)
    assert match, name
    return match.group(1)


def _luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize("ink", ["text", "muted", "muted-faint"])
@pytest.mark.parametrize("surface", ["bg", "panel", "surface-inset"])
def test_text_tokens_reach_aa_body_contrast(ink: str, surface: str) -> None:
    assert contrast(_hex(ink), _hex(surface)) >= 4.5, (ink, surface)


def test_focus_ring_is_white_with_a_dark_halo_and_never_the_accent() -> None:
    assert _hex("focus-color").lower() == "#ffffff"
    assert _hex("accent").lower() == "#f4d35e"
    assert "--focus-ring: 2px solid var(--focus-color);" in TOKENS_CSS
    rule = TOKENS_CSS[TOKENS_CSS.index(":focus-visible {") :]
    rule = rule[: rule.index("}")]
    assert "outline: var(--focus-ring);" in rule
    assert "box-shadow: var(--focus-shadow);" in rule
    assert "f4d35e" not in rule and "--accent" not in rule and "--brand" not in rule


def test_reduced_motion_is_global() -> None:
    block = TOKENS_CSS[TOKENS_CSS.index("@media (prefers-reduced-motion: reduce)") :]
    block = block[: block.index("}\n}") + 3]
    assert "*::before" in block and "*::after" in block
    assert "transition-duration: 0.01ms !important;" in block
    assert "animation-duration: 0.01ms !important;" in block


def test_reading_text_has_a_16px_floor_token_and_numbers_are_tabular() -> None:
    assert "--font-size-body: 16px;" in TOKENS_CSS
    for rule in (".answer-verdict,", ".alert-header {"):
        css = INSIGHTS_CSS if rule.startswith(".answer") else ALERTS_CSS
        body = css[css.index(rule) :]
        body = body[: body.index("}")]
        assert "font-size: var(--font-size-body);" in body, rule
    assert "tabular-nums" in INSIGHTS_CSS


def test_my_stylesheets_never_fade_muted_text_below_aa() -> None:
    for css in (LAYERS_CSS, INSIGHTS_CSS, LAYOUT_CSS, ALERTS_CSS):
        # Text colour only: low-alpha muted *backgrounds* (hover tints) are fine.
        faded = r"(?<![-\w])color:\s*color-mix\(in srgb, var\(--muted\) \d+%, transparent\)"
        assert not re.search(faded, css)


def test_status_vocabulary_is_text_plus_glyph() -> None:
    for word in ('live: "Live"', 'stale: "Stale"', 'down: "Down"', 'key: "Awaiting key"'):
        assert word in UTILS_JS
    for state in ("live", "stale", "down", "key"):
        assert f'.st-mark[data-st="{state}"]' in TOKENS_CSS


# --- Static: answers and alerts ---------------------------------------------------------


def test_four_questions_are_built_in_order() -> None:
    order = [
        INSIGHTS_JS.index(f'q: "{q}"')
        for q in (
            "Happening now",
            "Changed in the last hour",
            "Unusual vs baseline",
            "Near me",
        )
    ]
    assert order == sorted(order)


def test_geolocation_is_only_requested_from_the_button_handler() -> None:
    assert INSIGHTS_JS.count("getCurrentPosition(") == 1
    assert "watchPosition" not in INSIGHTS_JS
    handler = INSIGHTS_JS[INSIGHTS_JS.index("function onUseMyLocation()") :]
    handler = handler[: handler.index("\n}\n")]
    assert "getCurrentPosition(" in handler
    assert 'el("near-locate").addEventListener("click", onUseMyLocation);' in INSIGHTS_JS
    # The point only goes to this dashboard's own API, as query parameters.
    for path in ("/api/subway_arrivals", "/api/citibike", "/api/dot_cameras"):
        assert f'nearUrl("{path}"' in INSIGHTS_JS
    assert "localStorage" not in INSIGHTS_JS and "sessionStorage" not in INSIGHTS_JS


def test_alert_bullets_use_the_mta_palette_with_the_letter_printed() -> None:
    assert "const MTA_BULLET_COLORS = {" in ALERTS_JS
    assert "J: [153, 102, 51], Z: [153, 102, 51]," in ALERTS_JS  # official #996633
    bullet = ALERTS_JS[ALERTS_JS.index("function routeBulletHtml(") :]
    bullet = bullet[: bullet.index("\n}\n")]
    assert "${escapeHtml(route)}</span>" in bullet
    assert "Source: MTA subway service alerts (GTFS-rt), verbatim" in ALERTS_JS


def test_sidebar_has_four_tabs_and_shift_4_documented() -> None:
    assert 'const SIDEBAR_TABS = ["now", "alerts", "layers", "feeds"];' in LAYOUT_JS


# --- Browser --------------------------------------------------------------------------


def fulfil(status: int, body: Any) -> Any:
    def handler(route: Any) -> None:
        route.fulfill(status=status, json=body)

    return handler


@contextmanager
def open_page(
    app: FastAPI,
    *,
    viewport: tuple[int, int] = (1280, 800),
    mobile: bool = False,
    init_script: str | None = None,
    reduced_motion: bool = False,
    routes: dict[str, Any] | None = None,
) -> Iterator[Any]:
    """`routes`: glob -> (status, json) to replace one endpoint's response."""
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
            if init_script:
                context.add_init_script(init_script)
            page = context.new_page()
            for pattern in (*BLOCKED_PATTERNS, "**/api/stream**"):
                page.route(pattern, lambda route: route.abort())
            for pattern, (status, body) in (routes or {}).items():
                page.route(pattern, fulfil(status, body))
            page.goto(base + "/", wait_until="load")
            page.wait_for_function("() => typeof selectSidebarTab === 'function'")
            yield page
        finally:
            browser.close()


OVERFLOW_JS = """() => {
  const doc = document.documentElement;
  const panel = document.getElementById('panel');
  return { doc: doc.scrollWidth - doc.clientWidth, panel: panel.scrollWidth - panel.clientWidth };
}"""


slow = pytest.mark.slow


def seconds(css_time: str) -> float:
    t = css_time.strip()
    return float(t[:-2]) / 1000 if t.endswith("ms") else float(t[:-1])


@slow
@pytest.mark.parametrize("width", [390, 320])
def test_no_horizontal_overflow_on_phones_in_every_sheet_state(app: FastAPI, width: int) -> None:
    with open_page(app, viewport=(width, 740), mobile=True) as page:
        page.wait_for_selector("#answer-now-body .answer-verdict", state="attached")
        for tab in ("now", "alerts", "layers", "feeds"):
            for snap in ("peek", "half", "full"):
                page.evaluate(
                    "([t, s]) => { selectSidebarTab(t, { persist: false }); setSheetSnap(s); }",
                    [tab, snap],
                )
                page.wait_for_timeout(50)
                over = page.evaluate(OVERFLOW_JS)
                assert over == {"doc": 0, "panel": 0}, (width, tab, snap, over)
        # All four tabs fit inside the tab bar, each at least 44 px tall.
        tabs = page.evaluate(
            """() => {
              const bar = document.getElementById('panel-tabs').getBoundingClientRect();
              return [...document.querySelectorAll('[role=tab]')].map((t) => {
                const r = t.getBoundingClientRect();
                return { inside: r.left >= bar.left - 0.5 && r.right <= bar.right + 0.5,
                         h: r.height, clipped: t.scrollWidth > t.clientWidth + 1 };
              });
            }"""
        )
        assert len(tabs) == 4
        assert all(t["inside"] and t["h"] >= 44 and not t["clipped"] for t in tabs), tabs


@slow
def test_now_tiles_are_a_two_by_two_grid_at_390(app: FastAPI) -> None:
    with open_page(app, viewport=(390, 844), mobile=True) as page:
        page.evaluate("() => setSheetSnap('full')")
        page.wait_for_timeout(400)
        boxes = page.evaluate(
            "() => [...document.querySelectorAll('.now-grid > .now-tile')]"
            ".map((t) => { const r = t.getBoundingClientRect(); return [r.left, r.top, r.right]; })"
        )
        assert len(boxes) == 4
        lefts = sorted({round(b[0]) for b in boxes})
        tops = sorted({round(b[1]) for b in boxes})
        assert len(lefts) == 2 and len(tops) == 2, boxes
        assert all(b[2] <= 390 for b in boxes), boxes
        # No label is cut off (the old sideways scroller showed "Bikes ava...").
        cut = page.evaluate(
            "() => [...document.querySelectorAll('.now-label')]"
            ".filter((n) => n.scrollWidth > n.clientWidth + 1).map((n) => n.textContent)"
        )
        assert cut == [], cut


@slow
def test_geolocation_is_never_requested_on_load_only_on_click(app: FastAPI) -> None:
    with open_page(app, init_script=GEO_STUB) as page:
        page.wait_for_selector("#near-locate")
        page.wait_for_timeout(1500)
        assert page.evaluate("() => window.__geoCalls") == 0
        page.click("#near-locate")
        page.wait_for_function("() => window.__geoCalls === 1")
        page.wait_for_selector("#near-result [data-kind=error]")
        text = page.text_content("#near-result") or ""
    assert "permission was denied" in text and "nothing was looked up" in text


@slow
def test_each_answer_has_a_verdict_and_a_provenance_line(app: FastAPI) -> None:
    with open_page(app) as page:
        for answer in ("now", "changed"):
            page.wait_for_selector(f"#answer-{answer}-body .answer-verdict", state="attached")
            page.wait_for_selector(f"#answer-{answer}-body .answer-source", state="attached")
            assert "Source:" in (page.text_content(f"#answer-{answer}-body .answer-source") or "")
        page.wait_for_selector("#insights-body .answer-verdict", state="attached")
        assert "Source:" in (page.text_content("#insights-meta") or "")


@slow
def test_answers_degrade_to_stated_errors_not_numbers(app: FastAPI) -> None:
    error_envelope = {
        "status": "error",
        "fetched_at": None,
        "stale_after": None,
        "records": [],
        "error": {"kind": "upstream_http", "message": "HTTP 503 from upstream"},
    }
    routes = {
        "**/api/mta_subway_alerts**": (200, error_envelope),
        "**/api/semantic/city_now**": (503, {"detail": "down for test"}),
        "**/api/ledger": (404, {"detail": "Not Found"}),
    }
    with open_page(app, routes=routes) as page:
        page.wait_for_function(
            "() => /City summary unavailable/.test(document.getElementById('answer-now-body').textContent)"
        )
        page.wait_for_function(
            "() => /ledger unavailable/.test(document.getElementById('answer-changed-body').textContent)"
        )
        now_text = page.text_content("#answer-now-body") or ""
        changed = page.text_content("#answer-changed-body") or ""
        marks = page.evaluate(
            "() => [...document.querySelectorAll('#answer-now-body .st-mark')].map((m) => m.dataset.st)"
        )
    assert "Subway alerts unavailable: HTTP 503 from upstream" in now_text
    assert "HTTP 503" in now_text
    assert "down" in marks  # the alerts feed is shown as Down, as text plus glyph
    assert "Refresh ledger unavailable: HTTP 404" in changed
    assert not re.search(r"\d+ subway line", now_text)


@slow
def test_reduced_motion_disables_sheet_and_tab_transitions(app: FastAPI) -> None:
    with open_page(app, viewport=(390, 844), mobile=True, reduced_motion=True) as page:
        durations = page.evaluate(
            "() => ['#panel', '.panel-tab', '.sheet-grip']"
            ".map((s) => getComputedStyle(document.querySelector(s)).transitionDuration)"
        )
    for value in durations:
        assert all(seconds(part) <= 0.001 for part in value.split(",")), durations


@slow
def test_shift_4_selects_feeds(app: FastAPI) -> None:
    with open_page(app) as page:
        page.evaluate("() => document.activeElement && document.activeElement.blur()")
        page.keyboard.press("Shift+Digit4")
        selected = page.evaluate(
            "() => document.querySelector('[role=tab][aria-selected=true]').dataset.tab"
        )
    assert selected == "feeds"
