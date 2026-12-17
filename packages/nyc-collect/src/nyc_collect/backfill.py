"""Socrata backfill into metric_samples (lane collect-B). Frozen signatures.

Daily history for baselines, built with SoQL server-side aggregation (never row
dumps): 311 totals by day x borough, 311 day x borough x top-N complaint type,
and collisions by day x borough. Only complete America/New_York days are written;
the "newest published" timestamp is read from the upstream, never from the clock,
because both datasets publish with a lag.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

import httpx

from nyc_live.config import Settings
from nyc_live.contracts import FeedName, FeedUnavailable
from nyc_live.feeds.socrata import (
    DATASET_311,
    NYC_TZ,
    Row,
    soda_get_rows,
)
from nyc_live.http import RateLimiter
from nyc_live.services.semantic.metrics import BOROUGHS, MetricSample, ScopeType
from nyc_live.store import Store

log = logging.getLogger(__name__)

BACKFILL_COLLECTOR = "nyc-collect/backfill"
DEFAULT_WEEKS = 10

DATASET_COLLISIONS = "h9gi-nx95"
"""NYPD Motor Vehicle Collisions - Crashes (same id as ``feeds.collisions.DATASET_COLLISIONS``)."""

PAGE_SIZE = 50_000
TOP_CATEGORIES = 15
CHUNK_DAYS = 14
"""Days per query. Measured live 2026-12-17 against the 15 s client timeout: the 70-day 311
day x borough aggregate took 16.6 s and the 70-day top-complaint-type aggregate 67.6 s, while
14-day slices took 0.8-2.5 s. Every window is therefore queried in CHUNK_DAYS slices."""
MIN_INTERVAL = timedelta(seconds=1)
_BACKOFF_S = 1.0
_LIMITER_KEY = "socrata-backfill"
_CITY_SCOPE_ID = "nyc"  # matches semantic.compute's city scope


@dataclass
class BackfillReport:
    metric_rows: dict[str, int] = field(default_factory=dict)  # metric -> rows written
    days: list[date] = field(default_factory=list)
    requests: int = 0
    failures: dict[str, str] = field(default_factory=dict)


def ny_midnight_utc(day: date) -> datetime:
    """Local midnight of an America/New_York calendar day as aware UTC (DST-correct)."""
    return datetime.combine(day, time(0), tzinfo=NYC_TZ).astimezone(UTC)


def _literal(day: date) -> str:
    """Floating-timestamp literal for local midnight of ``day`` (what Socrata compares against)."""
    return f"{day.isoformat()}T00:00:00"


def _day_of(raw: object) -> date:
    """Socrata floating timestamp string -> its calendar date (the value is already NY-local)."""
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"expected a floating timestamp string, got {raw!r}")
    return datetime.fromisoformat(raw).date()


def _int(raw: object, what: str) -> int:
    try:
        return int(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"{what}={raw!r} is not an integer") from exc


def _sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _borough_of(row: Row) -> str | None:
    """One of the five BOROUGHS spellings, else None (null, 'Unspecified', anything else)."""
    raw = row.get("borough")
    if not isinstance(raw, str):
        return None
    name = raw.strip().upper()
    return name if name in BOROUGHS else None


class _Client:
    """Rate-limited, counted SoDA access."""

    def __init__(self, client: httpx.AsyncClient, settings: Settings, report: BackfillReport):
        self._client = client
        self._settings = settings
        self._report = report
        self._limiter = RateLimiter(MIN_INTERVAL)

    async def get(
        self, feed: FeedName, dataset: str, params: dict[str, str | int | float]
    ) -> list[Row]:
        await self._limiter.wait(_LIMITER_KEY)
        self._report.requests += 1
        return await soda_get_rows(
            self._client,
            self._settings,
            feed=feed,
            dataset=dataset,
            params=params,
            backoff_s=_BACKOFF_S,
        )

    async def newest(self, feed: FeedName, dataset: str, column: str) -> date:
        rows = await self.get(feed, dataset, {"$select": f"max({column}) AS newest"})
        raw = rows[0].get("newest") if rows else None
        if not raw:
            raise ValueError(f"max({column}) on {dataset} returned no timestamp: {rows!r}")
        return _day_of(raw)

    async def _paged(
        self, feed: FeedName, dataset: str, *, select: str, where: str, group: str, order: str
    ) -> list[Row]:
        """A grouped aggregate, paged with $limit/$offset while a page is exactly full."""
        out: list[Row] = []
        offset = 0
        while True:
            page = await self.get(
                feed,
                dataset,
                {
                    "$select": select,
                    "$where": where,
                    "$group": group,
                    "$order": order,
                    "$limit": PAGE_SIZE,
                    "$offset": offset,
                },
            )
            out.extend(page)
            if len(page) < PAGE_SIZE:
                return out
            offset += PAGE_SIZE


async def _grouped(
    api: _Client,
    feed: FeedName,
    dataset: str,
    *,
    select: str,
    column: str,
    start: date,
    stop: date,
    group: str,
    order: str,
    extra: str | None = None,
) -> list[Row]:
    """Grouped aggregate over [start, stop), one query per CHUNK_DAYS slice, rows concatenated.

    Slices never share a day, so per-day groups are never split; callers re-aggregate
    groups that span days (complaint_type totals). All slices must succeed or this raises.
    """
    out: list[Row] = []
    for lo, hi in _chunks(start, stop):
        where = _range(column, lo, hi) + (f" AND {extra}" if extra else "")
        out.extend(
            await api._paged(feed, dataset, select=select, where=where, group=group, order=order)
        )
    return out


def _chunks(start: date, stop: date) -> list[tuple[date, date]]:
    out: list[tuple[date, date]] = []
    lo = start
    while lo < stop:
        hi = min(lo + timedelta(days=CHUNK_DAYS), stop)
        out.append((lo, hi))
        lo = hi
    return out


def _range(column: str, lo: date, hi: date) -> str:
    return f"{column} >= '{_literal(lo)}' AND {column} < '{_literal(hi)}'"


def _window(newest: date, weeks: int, end: date | None) -> tuple[date, date]:
    """[start, end) of complete days. The newest published day is never complete."""
    last_complete = newest - timedelta(days=1)
    cap = last_complete + timedelta(days=1)
    stop = cap if end is None else min(end, cap)
    return stop - timedelta(days=7 * weeks), stop


def _sample(
    metric: str,
    *,
    scope_type: ScopeType,
    scope_id: str,
    day: date,
    value: float,
    n: int,
    borough: str | None,
    source_feed: str,
) -> MetricSample:
    return MetricSample(
        metric=metric,
        scope_type=scope_type,
        scope_id=scope_id,
        ts=ny_midnight_utc(day),
        value=float(value),
        n=n,
        borough=borough,
        nta=None,
        source_feed=source_feed,
        collector=BACKFILL_COLLECTOR,
    )


def _city_and_borough(
    metric: str,
    source_feed: str,
    per_day: dict[date, dict[str | None, tuple[float, int]]],
) -> list[MetricSample]:
    """City = every row (including null / unspecified borough); boroughs = the five spellings.

    A day that has rows but none for a borough is a real zero for that borough (same
    rule as semantic.compute); a day with no rows at all produces nothing.
    """
    out: list[MetricSample] = []
    for day in sorted(per_day):
        cells = per_day[day]
        value = sum(v for v, _ in cells.values())
        n = sum(c for _, c in cells.values())
        out.append(
            _sample(
                metric,
                scope_type="city",
                scope_id=_CITY_SCOPE_ID,
                day=day,
                value=value,
                n=n,
                borough=None,
                source_feed=source_feed,
            )
        )
        for b in BOROUGHS:
            v, c = cells.get(b, (0.0, 0))
            out.append(
                _sample(
                    metric,
                    scope_type="borough",
                    scope_id=b,
                    day=day,
                    value=v,
                    n=c,
                    borough=b,
                    source_feed=source_feed,
                )
            )
    return out


def _write(store: Store, report: BackfillReport, samples: list[MetricSample]) -> None:
    by_metric: dict[str, list[MetricSample]] = defaultdict(list)
    for s in samples:
        by_metric[s.metric].append(s)
    for metric, rows in by_metric.items():
        written = store.upsert_metric_samples(rows)
        report.metric_rows[metric] = report.metric_rows.get(metric, 0) + written
        log.info("backfill: wrote %d %s rows", written, metric)
    report.days = sorted({*report.days, *(s.ts.astimezone(NYC_TZ).date() for s in samples)})


def _accumulate(
    rows: list[Row], value_key: str | None
) -> dict[date, dict[str | None, tuple[float, int]]]:
    """Sum grouped rows by (day, borough-or-None). Borough keys outside BOROUGHS collapse to None."""
    acc: dict[date, dict[str | None, tuple[float, int]]] = defaultdict(dict)
    for row in rows:
        day = _day_of(row.get("day"))
        n = _int(row.get("n"), "n")
        value = float(n) if value_key is None else float(_int(row.get(value_key, 0), value_key))
        b = _borough_of(row)
        v0, n0 = acc[day].get(b, (0.0, 0))
        acc[day][b] = (v0 + value, n0 + n)
    return acc


async def _backfill_311(
    api: _Client, store: Store, report: BackfillReport, weeks: int, end: date | None
) -> None:
    feed = FeedName.NYC_311
    source = feed.value
    try:
        newest = await api.newest(feed, DATASET_311, "created_date")
        start, stop = _window(newest, weeks, end)
        rows = await _grouped(
            api,
            feed,
            DATASET_311,
            select="date_trunc_ymd(created_date) AS day, borough, count(*) AS n",
            column="created_date",
            start=start,
            stop=stop,
            group="day, borough",
            order="day, borough",
        )
        samples = _city_and_borough("nyc311.requests", source, _accumulate(rows, None))
    except (FeedUnavailable, ValueError, KeyError) as exc:
        report.failures[source] = f"{type(exc).__name__}: {exc}"
        log.warning("backfill: %s failed: %s", source, exc)
        return
    _write(store, report, samples)

    try:
        # Exact top-N over the whole window: per-slice totals summed client-side (a single
        # 70-day grouped query timed out at 67 s; see CHUNK_DAYS).
        totals: Counter[str] = Counter()
        for r in await _grouped(
            api,
            feed,
            DATASET_311,
            select="complaint_type, count(*) AS n",
            column="created_date",
            start=start,
            stop=stop,
            group="complaint_type",
            order="complaint_type",
        ):
            if r.get("complaint_type"):
                totals[str(r["complaint_type"])] += _int(r.get("n"), "n")
        types = [t for t, _ in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))]
        types = types[:TOP_CATEGORIES]
        if not types:
            raise ValueError("top complaint-type query returned no rows")
        listed = ", ".join(_sql_quote(t) for t in types)
        cat_rows = await _grouped(
            api,
            feed,
            DATASET_311,
            select=("date_trunc_ymd(created_date) AS day, borough, complaint_type, count(*) AS n"),
            column="created_date",
            start=start,
            stop=stop,
            extra=f"complaint_type in ({listed})",
            group="day, borough, complaint_type",
            order="day, borough, complaint_type",
        )
        cat_samples: list[MetricSample] = []
        for row in cat_rows:
            b = _borough_of(row)
            if b is None:
                continue
            n = _int(row.get("n"), "n")
            cat = str(row["complaint_type"])
            cat_samples.append(
                _sample(
                    "nyc311.requests",
                    scope_type="borough_category",
                    scope_id=f"{b}|{cat}",
                    day=_day_of(row.get("day")),
                    value=n,
                    n=n,
                    borough=b,
                    source_feed=source,
                )
            )
    except (FeedUnavailable, ValueError, KeyError) as exc:
        report.failures[f"{source}.borough_category"] = f"{type(exc).__name__}: {exc}"
        log.warning("backfill: %s borough_category failed: %s", source, exc)
        return
    _write(store, report, cat_samples)


async def _backfill_collisions(
    api: _Client, store: Store, report: BackfillReport, weeks: int, end: date | None
) -> None:
    feed = FeedName.COLLISIONS
    source = feed.value
    try:
        newest = await api.newest(feed, DATASET_COLLISIONS, "crash_date")
        start, stop = _window(newest, weeks, end)
        rows = await _grouped(
            api,
            feed,
            DATASET_COLLISIONS,
            select=(
                "date_trunc_ymd(crash_date) AS day, borough, count(*) AS n, "
                "sum(number_of_persons_injured) AS injured"
            ),
            column="crash_date",
            start=start,
            stop=stop,
            group="day, borough",
            order="day, borough",
        )
        crashes = _accumulate(rows, None)
        # injured: value = persons injured, n = the crash count. SoDA omits a null sum
        # (every row's count null), which is zero persons recorded.
        injured = _accumulate(rows, "injured")
        samples = _city_and_borough("collisions.crashes", source, crashes)
        samples += _city_and_borough("collisions.injured", source, injured)
    except (FeedUnavailable, ValueError, KeyError) as exc:
        report.failures[source] = f"{type(exc).__name__}: {exc}"
        log.warning("backfill: %s failed: %s", source, exc)
        return
    _write(store, report, samples)


async def backfill(
    client: httpx.AsyncClient,
    settings: Settings,
    store: Store,
    *,
    weeks: int = DEFAULT_WEEKS,
    end: date | None = None,
) -> BackfillReport:
    """Daily nyc311.requests (city, borough, borough_category top-N) and collisions.crashes /
    collisions.injured (city, borough) for complete days in [end - weeks, end)."""
    if weeks < 1:
        raise ValueError("weeks must be >= 1")
    report = BackfillReport()
    api = _Client(client, settings, report)
    await _backfill_311(api, store, report, weeks, end)
    await _backfill_collisions(api, store, report, weeks, end)
    return report
