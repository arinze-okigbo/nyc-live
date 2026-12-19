"""NYC permitted events (Socrata ``tvpp-9vvx``) and construction street closures (``i6b5-j7bu``).

Both are floating-timestamp datasets in America/New_York; every timestamp is
localised there and converted to UTC (``parse_floating_timestamp``), and every
window literal is rendered back into NYC local time (``format_floating_timestamp``).

Measured live on 2026-12-17 (window rows in brackets):

* Permitted events [1,309 rows, 710 distinct ``event_id``]. ``event_id`` is the
  permit, not the occurrence: a recurring permit (e.g. a weekly Green Market)
  publishes one row per occurrence, differing only in ``start_date_time`` /
  ``end_date_time``. Each occurrence is kept as its own record, so consumers key
  an occurrence on ``(event_id, starts_at)`` (unique across the window). The
  dataset has **no coordinates**; lat/lon stay None (no geocoding in this phase).
  ``N/A`` is the upstream's "none" marker, seen in ``street_closure_type`` (1,174
  rows) and in ``police_precinct`` / ``community_board`` (1 row); it is
  normalised to None / dropped from the lists. ``community_board`` and
  ``police_precinct`` are comma-terminated lists (``"2, 4,"``) and keep the
  upstream's own spelling of each entry (``"06"`` stays ``"06"``).
* Street closures [1,493 rows]. ``uniqueid`` repeats (1,404 distinct): all 89
  repeats were byte-identical rows, which are published twice upstream and
  collapsed here (counted). ``borough_code`` letters were verified against the
  geometry (median vertex per code): M Manhattan, B Brooklyn, X Bronx,
  Q Queens, S Staten Island. An unknown letter maps to None and is logged rather
  than guessed. ``the_geom`` is a GeoJSON MultiLineString in (lon, lat); ``lines``
  flips it to (lat, lon), and ``lat``/``lon`` is the middle vertex of the longest
  line -- a point ON the closed block, never a bbox centre. No row in the whole
  dataset lacked geometry on 2026-12-17; such a row would be dropped and counted.
  ``work_start_date`` / ``work_end_date`` are dates (floating midnights); they
  become NYC midnight in UTC, and the window treats ``work_end_date`` as
  inclusive of that day.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, time, timedelta
from itertools import pairwise
from typing import Any, ClassVar

import httpx

from nyc_live.config import Settings
from nyc_live.contracts import FeedName, PermittedEvent, StreetClosure
from nyc_live.feeds.socrata import (
    NYC_TZ,
    Row,
    _SocrataAdapter,
    format_floating_timestamp,
    optional_str,
    parse_floating_timestamp,
)
from nyc_live.geo import haversine_m

log = logging.getLogger(__name__)

DATASET_PERMITTED_EVENTS = "tvpp-9vvx"
DATASET_STREET_CLOSURES = "i6b5-j7bu"

EVENTS_LOOKBACK = timedelta(hours=6)
"""Keep events that ended up to this long ago (still clearing, crowds dispersing)."""
EVENTS_LOOKAHEAD = timedelta(days=7)
CLOSURES_LOOKAHEAD_DAYS = 7

NOT_APPLICABLE = "n/a"

BOROUGH_CODES: dict[str, str] = {
    "M": "Manhattan",
    "B": "Brooklyn",
    "X": "Bronx",
    "Q": "Queens",
    "S": "Staten Island",
}
"""i6b5-j7bu ``borough_code`` -> borough name; verified live against the geometry."""


def none_if_na(raw: object) -> str | None:
    """Strip; empty or ``N/A`` (any case) -> None."""
    value = optional_str(raw)
    if value is None or value.casefold() == NOT_APPLICABLE:
        return None
    return value


def split_list(raw: object) -> list[str]:
    """``"2, 4,"`` -> ``["2", "4"]``; empty entries and ``N/A`` are dropped."""
    if raw is None:
        return []
    out: list[str] = []
    for part in str(raw).split(","):
        value = none_if_na(part)
        if value is not None:
            out.append(value)
    return out


# ---------------------------------------------------------------------------
# Permitted events
# ---------------------------------------------------------------------------


class PermittedEventsAdapter(_SocrataAdapter[PermittedEvent]):
    """Event occurrences live now or starting within 7 days (ended <= 6 h ago included)."""

    name = FeedName.PERMITTED_EVENTS
    dataset = DATASET_PERMITTED_EVENTS
    # (event_id, start_date_time) is unique per occurrence; :id makes the order total
    # even if that ever stops holding, so $offset paging cannot skip or repeat rows.
    order = "start_date_time, event_id, :id"
    select = ",".join(
        (
            "event_id",
            "event_name",
            "start_date_time",
            "end_date_time",
            "event_agency",
            "event_type",
            "event_borough",
            "event_location",
            "street_closure_type",
            "community_board",
            "police_precinct",
        )
    )
    require_location = False  # the dataset has no coordinates at all
    paging_cap_is_truncation = True  # windowed: a full last page means rows were left behind
    lookback: ClassVar[timedelta] = EVENTS_LOOKBACK
    lookahead: ClassVar[timedelta] = EVENTS_LOOKAHEAD

    def where(self, now: datetime) -> str:
        ended_after = format_floating_timestamp(now - self.lookback)
        starts_before = format_floating_timestamp(now + self.lookahead)
        return f"end_date_time >= '{ended_after}' AND start_date_time <= '{starts_before}'"

    def parse_row(self, row: Row) -> PermittedEvent:
        event_id = optional_str(row.get("event_id"))
        name = optional_str(row.get("event_name"))
        starts_at = parse_floating_timestamp(row.get("start_date_time"))
        if event_id is None or name is None or starts_at is None:
            raise ValueError(
                f"event row lacks event_id/event_name/start_date_time: {row.get('event_id')!r}"
            )
        return PermittedEvent(
            event_id=event_id,
            name=name,
            event_type=none_if_na(row.get("event_type")),
            agency=none_if_na(row.get("event_agency")),
            borough=none_if_na(row.get("event_borough")),
            location=none_if_na(row.get("event_location")),
            starts_at=starts_at,
            ends_at=parse_floating_timestamp(row.get("end_date_time")),
            street_closure_type=none_if_na(row.get("street_closure_type")),
            community_boards=split_list(row.get("community_board")),
            police_precincts=split_list(row.get("police_precinct")),
        )


# ---------------------------------------------------------------------------
# Street closures
# ---------------------------------------------------------------------------


def multilinestring_to_lines(geom: object) -> list[list[tuple[float, float]]]:
    """GeoJSON MultiLineString (lon, lat) -> (lat, lon) polylines.

    Returns [] for a missing geometry. A geometry that is present but malformed
    raises ``ValueError`` (the row is counted as unparseable, not as "no geometry").
    """
    if geom is None:
        return []
    if not isinstance(geom, dict):
        raise ValueError(f"the_geom is not an object: {geom!r:.80}")
    g: dict[str, Any] = geom
    if g.get("type") != "MultiLineString":
        raise ValueError(f"the_geom type {g.get('type')!r} is not MultiLineString")
    coords = g.get("coordinates")
    if not isinstance(coords, list):
        raise ValueError("the_geom has no coordinates list")
    lines: list[list[tuple[float, float]]] = []
    for line in coords:
        if not isinstance(line, list):
            raise ValueError("MultiLineString member is not a list")
        points: list[tuple[float, float]] = []
        for pt in line:
            if not isinstance(pt, list) or len(pt) < 2:
                raise ValueError(f"bad vertex {pt!r}")
            lon, lat = float(pt[0]), float(pt[1])
            points.append((lat, lon))
        if points:
            lines.append(points)
    return lines


def _line_length_m(line: list[tuple[float, float]]) -> float:
    return sum(haversine_m(a[0], a[1], b[0], b[1]) for a, b in pairwise(line))


def representative_point(lines: list[list[tuple[float, float]]]) -> tuple[float, float]:
    """The middle vertex of the longest line: a real vertex on the geometry.

    Ties on length go to the first such line, so the choice is deterministic.
    """
    longest = max(lines, key=_line_length_m)
    return longest[len(longest) // 2]


def _has_geometry(row: Row) -> bool:
    geom = row.get("the_geom")
    if not isinstance(geom, dict):
        return geom is not None  # a non-dict, non-null value is malformed -> parse error
    coords = geom.get("coordinates")
    return bool(coords) and any(bool(line) for line in coords)


class StreetClosuresAdapter(_SocrataAdapter[StreetClosure]):
    """Blocks closed for construction today or starting within 7 days."""

    name = FeedName.STREET_CLOSURES
    dataset = DATASET_STREET_CLOSURES
    # uniqueid is NOT unique upstream (byte-identical duplicate rows), so the
    # Socrata row id :id makes the order total for stable $offset paging.
    order = "work_start_date, :id"
    select = ",".join(
        (
            "uniqueid",
            "segmentid",
            "onstreetname",
            "fromstreetname",
            "tostreetname",
            "borough_code",
            "purpose",
            "work_start_date",
            "work_end_date",
            "the_geom",
        )
    )
    require_location = True
    paging_cap_is_truncation = True
    lookahead_days: ClassVar[int] = CLOSURES_LOOKAHEAD_DAYS

    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        super().__init__(client, settings)
        self.no_geometry_count = 0
        """Rows in the last fetch dropped because they carried no geometry."""
        self.duplicate_count = 0
        """Byte-identical duplicate rows collapsed in the last fetch."""

    def where(self, now: datetime) -> str:
        today = datetime.combine(now.astimezone(NYC_TZ).date(), time(0), tzinfo=NYC_TZ)
        horizon = today + timedelta(days=self.lookahead_days)
        return (
            f"work_end_date >= '{format_floating_timestamp(today)}' "
            f"AND work_start_date <= '{format_floating_timestamp(horizon)}'"
        )

    def _map_rows(self, rows: list[Row]) -> list[StreetClosure]:
        seen: set[str] = set()
        unique: list[Row] = []
        for row in rows:
            key = json.dumps(row, sort_keys=True)
            if key not in seen:
                seen.add(key)
                unique.append(row)
        self.duplicate_count = len(rows) - len(unique)
        if self.duplicate_count:
            log.info(
                "%s: collapsed %d byte-identical duplicate rows of %d",
                self.name.value,
                self.duplicate_count,
                len(rows),
            )
        located = [r for r in unique if _has_geometry(r)]
        self.no_geometry_count = len(unique) - len(located)
        if self.no_geometry_count:
            log.info(
                "%s: dropped %d rows without geometry", self.name.value, self.no_geometry_count
            )
        records = super()._map_rows(located)
        ids = [r.id for r in records]
        if len(set(ids)) != len(ids):
            log.warning(
                "%s: %d records share a uniqueid with different content; all kept",
                self.name.value,
                len(ids) - len(set(ids)),
            )
        return records

    def parse_row(self, row: Row) -> StreetClosure:
        uid = optional_str(row.get("uniqueid"))
        if uid is None:
            raise ValueError("street closure row has no uniqueid")
        lines = multilinestring_to_lines(row.get("the_geom"))
        if not lines:
            raise ValueError(f"street closure {uid} has no vertices")
        lat, lon = representative_point(lines)
        code = optional_str(row.get("borough_code"))
        borough = BOROUGH_CODES.get(code.upper()) if code else None
        if code and borough is None:
            log.warning("%s: unknown borough_code %r on %s", self.name.value, code, uid)
        return StreetClosure(
            lat=lat,
            lon=lon,
            id=uid,
            segment_id=optional_str(row.get("segmentid")),
            on_street=optional_str(row.get("onstreetname")),
            from_street=optional_str(row.get("fromstreetname")),
            to_street=optional_str(row.get("tostreetname")),
            borough=borough,
            purpose=optional_str(row.get("purpose")),
            work_starts=parse_floating_timestamp(row.get("work_start_date")),
            work_ends=parse_floating_timestamp(row.get("work_end_date")),
            lines=lines,
        )


__all__ = [
    "BOROUGH_CODES",
    "DATASET_PERMITTED_EVENTS",
    "DATASET_STREET_CLOSURES",
    "PermittedEventsAdapter",
    "StreetClosuresAdapter",
    "multilinestring_to_lines",
    "representative_point",
]
