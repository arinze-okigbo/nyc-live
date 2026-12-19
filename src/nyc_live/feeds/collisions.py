"""NYPD Motor Vehicle Collisions - Crashes (Socrata ``h9gi-nx95``) -> ``Collision``.

Historical, not live. The dataset publishes daily with a multi-day lag (newest
``crash_date`` was 2026-12-14 when probed on 2026-12-17), so a "last 7 days
before today" window would be partly or wholly empty. ``CollisionsAdapter``
anchors the window on the upstream instead: one cheap aggregate query finds the
newest published ``crash_date``, and the fetch takes the 7 calendar days ending
on that date (inclusive). ``Snapshot.upstream_generated_at`` is the newest
``crashed_at`` in the snapshot, so the lag reaches tools and the UI.

Field mapping, measured live on 2026-12-17 over the 1,743 rows dated 2026-12-07..14:

* ``crash_date`` is a floating midnight and ``crash_time`` is ``"H:MM"``/``"HH:MM"``
  text, both NYC local; they are combined, localised to America/New_York and
  converted to UTC. A row without a parseable time fails (it is counted as
  unparseable): inventing midnight would put the crash at the wrong hour.
* Coordinates: 19 rows had none (kept, lat/lon None) and 36 carried exactly
  ``0,0``, NYPD's "location unknown" placeholder. Those 36 are real crashes with
  real injury counts, so the *placeholder* is dropped (lat/lon become None and the
  row is kept and counted), not the crash. Any other out-of-NYC coordinate drops
  the row, per the adapter rules (0 such rows in the window).
* Injury/fatality counts: SoDA JSON omits a key whose value is null, so an absent
  key is the only "missing" signal there is. Absent -> the contract default 0
  (0 rows in the window had any count absent). A present value that is not a
  non-negative integer fails the row loudly instead of silently becoming 0.
* ``contributing_factors`` / ``vehicle_types`` drop empty values and the
  no-information placeholders in ``FACTOR_PLACEHOLDERS``. "Unspecified" was the
  placeholder until April 2025 (1,002-1,755 rows a month for vehicle 1 in
  Jan-Apr 2025, none since); "Does Not Apply" replaced it (61% of vehicle-1
  factors in the window). Once the per-vehicle slot index is lost by dropping
  blanks, a placeholder says nothing except "a vehicle existed", which
  ``vehicle_types`` already says. Vehicle types like "Unknown Car" are kept:
  they still say it was a car.
* Columns are irregular upstream: ``vehicle_type_code1``/``2`` but
  ``vehicle_type_code_3``/``_4``/``_5``.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import ClassVar

import httpx

from nyc_live.config import Settings
from nyc_live.contracts import Collision, ErrorKind, FeedName, FeedUnavailable
from nyc_live.feeds.socrata import (
    NYC_TZ,
    Row,
    _SocrataAdapter,
    format_floating_timestamp,
    optional_str,
    parse_coord,
    soda_get_rows,
)

log = logging.getLogger(__name__)

DATASET_COLLISIONS = "h9gi-nx95"

COLLISIONS_WINDOW_DAYS = 7
"""Calendar days ending on (and including) the newest published ``crash_date``."""

COLLISIONS_STALENESS_CEILING = timedelta(days=21)
"""Circuit breaker. The routine lag is ~3 days; if the newest published crash is
older than this the publishing pipeline is stalled, and serving a weeks-old window
as the current feed would mislead, so the fetch fails loud instead."""

FACTOR_PLACEHOLDERS: frozenset[str] = frozenset({"unspecified", "does not apply"})
"""Case-folded values that mean "nothing recorded" in a factor or vehicle-type slot."""

FACTOR_COLUMNS = tuple(f"contributing_factor_vehicle_{i}" for i in range(1, 6))
VEHICLE_COLUMNS = (
    "vehicle_type_code1",
    "vehicle_type_code2",
    "vehicle_type_code_3",
    "vehicle_type_code_4",
    "vehicle_type_code_5",
)
COUNT_COLUMNS: dict[str, str] = {
    "persons_injured": "number_of_persons_injured",
    "persons_killed": "number_of_persons_killed",
    "pedestrians_injured": "number_of_pedestrians_injured",
    "pedestrians_killed": "number_of_pedestrians_killed",
    "cyclists_injured": "number_of_cyclist_injured",
    "cyclists_killed": "number_of_cyclist_killed",
    "motorists_injured": "number_of_motorist_injured",
    "motorists_killed": "number_of_motorist_killed",
}


def parse_crash_time(raw: object) -> time:
    """``"18:26"`` / ``"0:05"`` -> ``time``. Anything else raises ``ValueError``."""
    if not isinstance(raw, str):
        raise ValueError(f"crash_time must be a string, got {raw!r}")
    hh, sep, mm = raw.strip().partition(":")
    if not sep or not hh.isdigit() or not mm.isdigit() or len(mm) != 2:
        raise ValueError(f"unparseable crash_time {raw!r}")
    return time(int(hh), int(mm))  # range-checked by time()


def parse_crash_date(raw: object) -> date:
    """Socrata floating midnight (``2026-12-14T00:00:00.000``) -> the calendar date."""
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"crash_date must be a non-empty string, got {raw!r}")
    return datetime.fromisoformat(raw).date()


def parse_count(row: Row, column: str) -> int:
    """Absent key -> 0 (SoDA omits nulls; contract default). Present but not a
    non-negative integer -> ``ValueError`` so the row is counted as unparseable."""
    if column not in row:
        return 0
    raw = row[column]
    text = str(raw).strip()
    if not text.isdigit():
        raise ValueError(f"{column}={raw!r} is not a non-negative integer")
    return int(text)


def meaningful_values(row: Row, columns: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for col in columns:
        value = optional_str(row.get(col))
        if value is not None and value.casefold() not in FACTOR_PLACEHOLDERS:
            out.append(value)
    return out


def is_zero_placeholder(row: Row) -> bool:
    return parse_coord(row.get("latitude")) == 0.0 and parse_coord(row.get("longitude")) == 0.0


class CollisionsAdapter(_SocrataAdapter[Collision]):
    """Every collision in the 7 days ending on the newest published ``crash_date``."""

    name = FeedName.COLLISIONS
    dataset = DATASET_COLLISIONS
    # collision_id is unique per crash; it keeps $offset paging stable on date ties.
    order = "crash_date DESC, collision_id"
    select = ",".join(
        (
            "collision_id",
            "crash_date",
            "crash_time",
            "borough",
            "zip_code",
            "latitude",
            "longitude",
            "on_street_name",
            "cross_street_name",
            "off_street_name",
            *COUNT_COLUMNS.values(),
            *FACTOR_COLUMNS,
            *VEHICLE_COLUMNS,
        )
    )
    require_location = False
    paging_cap_is_truncation = True  # a windowed query: a full last page means lost rows
    window_days: ClassVar[int] = COLLISIONS_WINDOW_DAYS
    staleness_ceiling: ClassVar[timedelta] = COLLISIONS_STALENESS_CEILING

    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        super().__init__(client, settings)
        self.zero_placeholder_count = 0
        """Rows in the last fetch whose 0,0 placeholder was dropped (rows kept)."""

    def where(self, now: datetime) -> str | None:
        raise NotImplementedError("collisions' window needs the upstream max; see resolve_where")

    async def resolve_where(self, now: datetime) -> str:
        self.zero_placeholder_count = 0
        self.last_map_stats = None
        newest = await self.newest_crash_date()
        newest_local = datetime.combine(newest, time(0), tzinfo=NYC_TZ)
        if now - newest_local > self.staleness_ceiling:
            raise FeedUnavailable(
                self.name,
                f"{self.dataset}'s newest crash_date is {newest.isoformat()}, more than "
                f"{self.staleness_ceiling.days} days before {now.date().isoformat()}; "
                "treating this as a stalled upstream rather than routine publish lag",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=self.source_url,
            )
        since = newest_local - timedelta(days=self.window_days - 1)
        return f"crash_date >= '{format_floating_timestamp(since)}'"

    async def newest_crash_date(self) -> date:
        rows = await soda_get_rows(
            self._client,
            self._settings,
            feed=self.name,
            dataset=self.dataset,
            params={"$select": "max(crash_date) AS newest_crash_date"},
            backoff_s=self.backoff_s,
        )
        raw = rows[0].get("newest_crash_date") if rows else None
        if not raw:
            raise FeedUnavailable(
                self.name,
                f"max(crash_date) query on {self.dataset} returned no date: {rows!r}",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=self.source_url,
            )
        try:
            return parse_crash_date(raw)
        except ValueError as exc:
            raise FeedUnavailable(
                self.name,
                f"max(crash_date) on {self.dataset} is unparseable: {raw!r}",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=self.source_url,
            ) from exc

    def _map_rows(self, rows: list[Row]) -> list[Collision]:
        zero = sum(1 for r in rows if is_zero_placeholder(r))
        self.zero_placeholder_count = zero
        if zero:
            log.info(
                "%s: %d of %d rows carry the 0,0 'location unknown' placeholder; "
                "kept with lat/lon None",
                self.name.value,
                zero,
                len(rows),
            )
        return super()._map_rows(rows)

    def parse_row(self, row: Row) -> Collision:
        crash_day = parse_crash_date(row.get("crash_date"))
        crash_clock = parse_crash_time(row.get("crash_time"))
        crashed_at = datetime.combine(crash_day, crash_clock, tzinfo=NYC_TZ)
        lat = parse_coord(row.get("latitude"))
        lon = parse_coord(row.get("longitude"))
        if lat is None or lon is None or is_zero_placeholder(row):
            lat = lon = None
        counts = {field: parse_count(row, column) for field, column in COUNT_COLUMNS.items()}
        collision_id = optional_str(row.get("collision_id"))
        if collision_id is None:
            raise ValueError("collision row has no collision_id")
        return Collision(
            lat=lat,
            lon=lon,
            collision_id=collision_id,
            crashed_at=crashed_at.astimezone(UTC),
            borough=optional_str(row.get("borough")),
            zip_code=optional_str(row.get("zip_code")),
            on_street=optional_str(row.get("on_street_name")),
            cross_street=optional_str(row.get("cross_street_name")),
            off_street=optional_str(row.get("off_street_name")),
            contributing_factors=meaningful_values(row, FACTOR_COLUMNS),
            vehicle_types=meaningful_values(row, VEHICLE_COLUMNS),
            **counts,
        )

    def post_process(self, records: list[Collision]) -> list[Collision]:
        """Newest crash first; collision_id breaks ties so the order is stable."""
        return sorted(records, key=lambda r: (-r.crashed_at.timestamp(), r.collision_id))

    def upstream_generated_at(self, records: list[Collision], fetched_at: datetime) -> datetime:
        newest = max(r.crashed_at for r in records)
        log.info(
            "%s: newest crash is %s (%.1f h publish lag)",
            self.name.value,
            newest.isoformat(),
            (fetched_at - newest).total_seconds() / 3600,
        )
        return newest


__all__ = [
    "COLLISIONS_STALENESS_CEILING",
    "COLLISIONS_WINDOW_DAYS",
    "DATASET_COLLISIONS",
    "FACTOR_PLACEHOLDERS",
    "CollisionsAdapter",
    "parse_crash_time",
]
