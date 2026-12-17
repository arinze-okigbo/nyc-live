"""Place resolution (lane B). Frozen signatures; see docs/upgrade-plan.md section 3.7.

Resolution order: subway station names (static GTFS stops), 2020 NTA names and borough
names (boundaries feed), DOT camera names, Citi Bike station names. Every match says how
it was resolved (`kind`, `method`) so an agent can tell "Times Square" matched a station,
not a camera. No geocoding of street addresses in v1 (no external geocoder is wired up);
an address query returns no match, and callers answer `place_not_resolved`.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

from nyc_live.services.registry import Services
from nyc_live.services.semantic.types import Provenance

PlaceKind = Literal["subway_station", "nta", "borough", "camera", "citibike_station", "point"]
MatchMethod = Literal["exact", "alias", "prefix", "contains", "fuzzy", "coordinates"]


class PlaceMatch(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    query: str
    name: str
    kind: PlaceKind
    method: MatchMethod
    score: float  # 0..1, 1 = exact
    lat: float
    lon: float
    borough: str | None  # upper-case, see semantic.metrics scope rules
    nta: str | None  # 2020 NTA code
    nta_name: str | None
    suggested_radius_m: float  # 400 station/camera, 1000 nta, 3000 borough


async def resolve_place(
    services: Services, query: str, *, limit: int = 5
) -> tuple[list[PlaceMatch], list[Provenance]]:
    """Best matches first. Empty list = not resolved. Provenance of every feed consulted."""
    raise NotImplementedError


async def locate_point(
    services: Services, lat: float, lon: float
) -> tuple[PlaceMatch | None, list[Provenance]]:
    """Borough + NTA containing the point (boundaries feed), as a `kind="point"` match."""
    raise NotImplementedError
