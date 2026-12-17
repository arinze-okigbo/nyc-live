"""Client half of the SSE transport: per-feed params, reconnect, truncated counts.

Three regressions, each asserted against the real frontend served by the real app:

1. The stream must carry each feed's own arguments (`<key>.<name>`, stream.py) built
   from the same query the initial `GET /api/<feed>` used; otherwise the first push
   swaps the requested page for the route default (subway 800 -> 1000 at the time was measured
   live on this branch before the fix).
2. One stream error must not downgrade the page to polling forever: poll only while
   the stream is down, reconnect with backoff, stop polling once it is live again.
3. A truncated envelope's sidebar count must say "N of M loaded", never pass the
   page size off as the feed total.

The browser tests serve the dashboard with the synthetic fakes from conftest.py and
rewrite two constants in the served JS (`REFRESH_S`, and the subway page size) so a
tick takes 1 s and the 3 fake arrivals overflow a 2-arrival page. Nothing else about
the code under test is changed. The no-browser test checks the server accepts every
argument the client sends.
"""

from __future__ import annotations

import os
import re
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from nyc_dash import STATIC_DIR
from nyc_dash.api import ROUTE_BY_KEY
from tests.dash.test_stream import collect

MAP_LAYERS_JS = (STATIC_DIR / "js" / "map-layers.js").read_text()
DATA_SYNC_JS = (STATIC_DIR / "js" / "data-sync.js").read_text()

SUBWAY_QUERY = 'query: "limit=10000&horizon_s=1200"'
SUBWAY_QUERY_SMALL = 'query: "limit=2&horizon_s=1200"'
REFRESH_DECL = "const REFRESH_S = 15;"
BLOCKED_PATTERNS = ("**unpkg.com/**", "**tiles.openfreemap.org/**")

_BROWSERS = Path("/opt/pw-browsers")
if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ and _BROWSERS.is_dir():
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(_BROWSERS)


def client_feed_queries() -> dict[str, str]:
    """`key -> query` for every FEEDS entry in map-layers.js that sets a query."""
    pairs = re.findall(r'key: "([a-z0-9_]+)",\s*label: "[^"]*",\s*query: "([^"]*)"', MAP_LAYERS_JS)
    assert pairs, "could not find FEEDS key/query pairs in map-layers.js"
    return dict(pairs)


# --------------------------------------------------------------------------- no browser


def test_client_feed_queries_still_contain_the_ones_this_file_rewrites() -> None:
    assert SUBWAY_QUERY in MAP_LAYERS_JS
    assert REFRESH_DECL in (STATIC_DIR / "js" / "state.js").read_text()
    # both transports are built from the same per-feed source
    assert "feedParams(key)" in DATA_SYNC_JS
    assert "params.append(`${key}.${name}`, value)" in DATA_SYNC_JS


async def test_stream_accepts_every_per_feed_argument_the_client_sends(app: FastAPI) -> None:
    """The server must take each client query as `<key>.<name>` and serve the same page."""
    queries = client_feed_queries()
    assert set(queries) <= set(ROUTE_BY_KEY), set(queries) - set(ROUTE_BY_KEY)
    params: list[tuple[str, str]] = [("feeds", ",".join(queries)), ("cycles", "1")]
    for key, query in queries.items():
        params += [(f"{key}.{name}", value) for name, value in parse_qsl(query)]
    url = "/api/stream?" + "&".join(f"{n}={v}" for n, v in params)
    response, events = await collect(app, url)
    assert response.status_code == 200, response.text
    streamed = {name: data for name, data in events if name in queries}
    assert set(streamed) == set(queries)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://dash.test") as client:
        for key, query in queries.items():
            got = (await client.get(f"/api/{key}?{query}")).json()
            pushed = streamed[key]
            assert pushed["status"] == got["status"], key
            assert len(pushed["records"]) == len(got["records"]), key
            assert pushed["truncated"] == got["truncated"], key
            assert pushed["total_before_filter"] == got["total_before_filter"], key


# --------------------------------------------------------------------------- browser


def _playwright() -> Any:
    return pytest.importorskip("playwright.sync_api", reason="playwright is not installed")


def _launch(pw: Any) -> Any:
    chromium = pw.chromium
    if Path(chromium.executable_path).exists():
        return chromium.launch()
    fallback = _BROWSERS / "chromium"
    if fallback.exists():
        return chromium.launch(executable_path=str(fallback))
    pytest.skip("no Chromium build available for playwright")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def _serve(app: FastAPI, port: int) -> Iterator[str]:
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=1
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        if not server.started:
            raise RuntimeError("uvicorn did not start")
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def _prepare(page: Any) -> list[str]:
    """Block the CDN, speed up ticks, shrink the subway page; return seen stream URLs."""
    for pattern in BLOCKED_PATTERNS:
        page.route(pattern, lambda route: route.abort())

    def rewrite(route: Any, old: str, new: str) -> None:
        response = route.fetch()
        body = response.text()
        assert old in body, f"{old!r} not found in {route.request.url}"
        route.fulfill(response=response, body=body.replace(old, new))

    page.route("**/js/state.js", lambda r: rewrite(r, REFRESH_DECL, "const REFRESH_S = 1;"))
    page.route("**/js/map-layers.js", lambda r: rewrite(r, SUBWAY_QUERY, SUBWAY_QUERY_SMALL))
    page.add_init_script(
        """
        window.__ticks = 0; window.__eventSources = 0; window.__intervals = new Set();
        const NativeES = window.EventSource;
        window.EventSource = function (url, opts) {
          window.__eventSources++;
          const es = new NativeES(url, opts);
          es.addEventListener("health", () => window.__ticks++);
          return es;
        };
        window.EventSource.prototype = NativeES.prototype;
        const si = window.setInterval, ci = window.clearInterval;
        window.setInterval = function (f, ms, ...a) {
          const id = si(f, ms, ...a); if (f && f.name === "refreshAll") window.__intervals.add(id); return id;
        };
        window.clearInterval = function (id) { window.__intervals.delete(id); return ci(id); };
        """
    )
    urls: list[str] = []
    page.on("request", lambda r: urls.append(r.url) if "/api/stream" in r.url else None)
    return urls


SUBWAY_SNAPSHOT = """() => {
  const e = state.get("subway_arrivals").envelope;
  return e && {status: e.status, n: e.records.length, truncated: e.truncated,
               total: e.total_before_filter,
               detail: document.getElementById("detail-subway_arrivals").textContent};
}"""


@pytest.mark.slow
def test_record_counts_are_unchanged_across_two_stream_ticks(app: FastAPI) -> None:
    api = _playwright()
    with _serve(app, _free_port()) as base, api.sync_playwright() as pw:
        browser = _launch(pw)
        try:
            page = browser.new_page()
            urls = _prepare(page)
            with page.expect_response(lambda r: "/api/subway_arrivals?" in r.url) as first:
                page.goto(base, wait_until="load")
            got = first.value.json()  # what the initial GET delivered, before any tick
            initial = {"n": len(got["records"]), "truncated": got["truncated"]}
            # the 3 synthetic arrivals overflow the 2-arrival page the client asked for
            assert initial == {"n": 2, "truncated": True}, initial
            assert got["total_before_filter"] == 3, got
            for tick in (1, 2):
                page.wait_for_function(f"() => window.__ticks >= {tick}", timeout=15_000)
                after = page.evaluate(SUBWAY_SNAPSHOT)
                assert after["n"] == initial["n"], (tick, initial, after)
            stream_params = dict(parse_qsl(urlsplit(urls[0]).query))
            assert stream_params["subway_arrivals.limit"] == "2"
            assert stream_params["subway_arrivals.horizon_s"] == "1200"
            for key, query in client_feed_queries().items():
                if key == "subway_arrivals":
                    continue
                for name, value in parse_qsl(query):
                    assert stream_params[f"{key}.{name}"] == value, (key, name)
            # bug 3: the truncated page is labelled as a page, not as the feed total
            assert "2 of 3 loaded (page limit)" in after["detail"], after["detail"]
        finally:
            browser.close()


TRANSPORT_SNAPSHOT = """() => ({
  mode: document.getElementById("connection-badge").dataset.mode,
  source: source ? source.readyState : null,
  polling: pollTimer !== null,
  retryPending: typeof streamRetryTimer !== "undefined" && streamRetryTimer !== null,
  eventSources: window.__eventSources,
  intervals: window.__intervals.size,
})"""


@pytest.mark.slow
def test_stream_outage_polls_only_while_down_then_returns_to_sse(app: FastAPI) -> None:
    api = _playwright()
    port = _free_port()
    with api.sync_playwright() as pw:
        browser = _launch(pw)
        try:
            page = browser.new_page()
            _prepare(page)
            with _serve(app, port) as base:
                page.goto(base, wait_until="load")
                page.wait_for_selector('#connection-badge[data-mode="live"]', timeout=15_000)
                live = page.evaluate(TRANSPORT_SNAPSHOT)
                assert live["source"] == 1 and not live["polling"] and live["intervals"] == 0
            # server is gone: the page must poll, with a reconnect pending, and never
            # stack a second poll loop however many reconnects fail
            page.wait_for_selector('#connection-badge[data-mode="polling"]', timeout=15_000)
            # wait for the settled between-attempts state: sampling right after the 3rd
            # EventSource is constructed can land mid-attempt (readyState 0) on a loaded box
            page.wait_for_function(
                "() => window.__eventSources >= 3 && source === null", timeout=15_000
            )
            down = page.evaluate(TRANSPORT_SNAPSHOT)
            assert down["polling"] and down["source"] is None and down["intervals"] == 1, down
            # honest degradation while the API is unreachable, never fabricated data
            page.wait_for_selector(
                '#pill-citibike[data-status="error"]', state="attached", timeout=15_000
            )
            with _serve(app, port):
                page.wait_for_selector('#connection-badge[data-mode="live"]', timeout=30_000)
                page.wait_for_selector(
                    '#pill-citibike[data-status="fresh"]', state="attached", timeout=15_000
                )
                back = page.evaluate(TRANSPORT_SNAPSHOT)
                assert back["source"] == 1, back
                assert not back["polling"] and not back["retryPending"], back
                assert back["intervals"] == 0, back
        finally:
            browser.close()
