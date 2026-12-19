"""Place resolution (lane B). Frozen signatures; see docs/upgrade-plan.md section 3.7.

Resolution order: subway station names (static GTFS stops), 2020 NTA names and borough
names (boundaries feed), DOT camera names, Citi Bike station names. Every match says how
it was resolved (`kind`, `method`) so an agent can tell "Times Square" matched a station,
not a camera. No geocoding of street addresses in v1 (no external geocoder is wired up);
an address query returns no match, and callers answer `place_not_resolved`.

Ranking: method first (exact > alias > prefix > contains > fuzzy), then kind order
(station, NTA, borough, camera, Citi Bike), then score. `score` per method: exact 1.0,
alias 0.95, prefix 0.85, contains 0.7, fuzzy = 0.6 * difflib ratio (ratio >= 0.85).
"""

from __future__ import annotations

import asyncio
import difflib
import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from nyc_live.contracts import (
    Boundary,
    BoundaryKind,
    Envelope,
    FeedName,
    SubwayStop,
)
from nyc_live.feeds.boundaries import locate
from nyc_live.services.registry import Services
from nyc_live.services.semantic.types import Provenance, provenance_from_envelope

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


# Common landmark -> official GTFS station name(s). Matching is on the normalised name.
ALIASES: dict[str, tuple[str, ...]] = {
    "times square": ("Times Sq-42 St",),
    "times sq": ("Times Sq-42 St",),
    "grand central": ("Grand Central-42 St",),
    "grand central terminal": ("Grand Central-42 St",),
    "penn station": ("34 St-Penn Station",),
    "penn": ("34 St-Penn Station",),
    "barclays": ("Atlantic Av-Barclays Ctr",),
    "barclays center": ("Atlantic Av-Barclays Ctr",),
    "wtc": ("World Trade Center",),
    "world trade center": ("World Trade Center",),
    "union square": ("14 St-Union Sq",),
    "union sq": ("14 St-Union Sq",),
}

_METHOD_RANK: dict[str, int] = {"exact": 0, "alias": 1, "prefix": 2, "contains": 3, "fuzzy": 4}
_KIND_RANK: dict[str, int] = {
    "subway_station": 0,
    "nta": 1,
    "borough": 2,
    "camera": 3,
    "citibike_station": 4,
}
_RADIUS: dict[str, float] = {
    "subway_station": 400.0,
    "camera": 400.0,
    "citibike_station": 400.0,
    "point": 400.0,
    "nta": 1000.0,
    "borough": 3000.0,
}
FUZZY_MIN_RATIO = 0.85
MIN_CONTAINS_LEN = 3


def normalize(text: str) -> str:
    """Lower-case, `&` -> `and`, punctuation to spaces, whitespace collapsed."""
    t = text.lower().replace("&", " and ")
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


_NORMALIZED_ALIASES: dict[str, frozenset[str]] = {
    normalize(k): frozenset(normalize(v) for v in vs) for k, vs in ALIASES.items()
}


def station_key(stop: SubwayStop) -> str:
    """Parent station id for a platform, or the stop's own id."""
    return stop.parent_station or stop.stop_id


def collapse_stations(stops: list[SubwayStop]) -> list[SubwayStop]:
    """One record per station: platforms (`127N`, `127S`) fold into their parent (`127`).

    The parent record wins when present (routes are the union over its platforms);
    otherwise the first platform seen stands in with the union of platform routes.
    """
    groups: dict[str, list[SubwayStop]] = {}
    for s in stops:
        groups.setdefault(station_key(s), []).append(s)
    out: list[SubwayStop] = []
    for key, members in groups.items():
        parent = next((m for m in members if m.stop_id == key), None)
        rep = parent or members[0]
        routes = sorted({r for m in members for r in m.routes})
        out.append(
            rep.model_copy(update={"stop_id": key, "parent_station": None, "routes": routes})
        )
    return out


@dataclass(frozen=True, slots=True)
class _Candidate:
    name: str
    kind: PlaceKind
    lat: float
    lon: float
    borough: str | None = None  # known without a point lookup (NTA / borough kinds)
    nta: str | None = None
    nta_name: str | None = None


def _score(q: str, cand_norm: str, aliases: frozenset[str]) -> tuple[MatchMethod, float] | None:
    """Method and score for one candidate name, or None. `q` is non-empty and normalised."""
    result: tuple[MatchMethod, float] | None = None
    if cand_norm == q:
        result = ("exact", 1.0)
    elif cand_norm in aliases:
        result = ("alias", 0.95)
    elif cand_norm.startswith(q):
        result = ("prefix", 0.85)
    elif len(q) >= MIN_CONTAINS_LEN and q in cand_norm:
        result = ("contains", 0.7)
    else:
        ratio = difflib.SequenceMatcher(None, q, cand_norm).ratio()
        if ratio >= FUZZY_MIN_RATIO:
            result = ("fuzzy", round(0.6 * ratio, 3))
    return result


async def _fetch(services: Services, feed: FeedName) -> Envelope[Any] | None:
    if feed not in services.registry:
        return None
    return await services.registry[feed].get()


def _fill(
    cand: _Candidate, boundaries: list[Boundary] | None
) -> tuple[str | None, str | None, str | None]:
    """(borough, nta code, nta name) for a candidate. None everywhere if boundaries are down."""
    if cand.kind in ("nta", "borough"):
        return cand.borough, cand.nta, cand.nta_name
    if boundaries is None:
        return None, None, None
    hit = locate(cand.lat, cand.lon, boundaries)
    if hit is None:
        return None, None, None
    boro, nta = hit
    borough = boro.name if boro is not None else (nta.borough if nta is not None else None)
    return (
        borough.upper() if borough else None,
        nta.id if nta is not None else None,
        nta.name if nta is not None else None,
    )


async def resolve_place(
    services: Services, query: str, *, limit: int = 5
) -> tuple[list[PlaceMatch], list[Provenance]]:
    """Best matches first. Empty list = not resolved. Provenance of every feed consulted."""
    q = normalize(query)
    if not q or limit < 1:
        return [], []
    feeds = (
        FeedName.MTA_SUBWAY_STOPS,
        FeedName.BOUNDARIES,
        FeedName.DOT_CAMERAS,
        FeedName.CITIBIKE,
    )
    envs: dict[FeedName, Envelope[Any] | None] = dict(
        zip(feeds, await asyncio.gather(*(_fetch(services, f) for f in feeds)), strict=True)
    )
    provenance = [provenance_from_envelope(e) for e in envs.values() if e is not None]

    def usable(feed: FeedName) -> Envelope[Any] | None:
        e = envs[feed]
        return e if e is not None and e.status != "error" else None

    cands: list[_Candidate] = []
    stops_env = usable(FeedName.MTA_SUBWAY_STOPS)
    if stops_env is not None:
        cands += [
            _Candidate(s.name, "subway_station", s.lat, s.lon)
            for s in collapse_stations(list(stops_env.records))
        ]
    bound_env = usable(FeedName.BOUNDARIES)
    boundaries: list[Boundary] | None = None
    if bound_env is not None:
        boundaries = list(bound_env.records)
        for b in boundaries:
            if b.kind is BoundaryKind.NTA:
                cands.append(
                    _Candidate(
                        b.name,
                        "nta",
                        b.lat,
                        b.lon,
                        borough=b.borough.upper() if b.borough else None,
                        nta=b.id,
                        nta_name=b.name,
                    )
                )
            else:
                cands.append(_Candidate(b.name, "borough", b.lat, b.lon, borough=b.name.upper()))
    cam_env = usable(FeedName.DOT_CAMERAS)
    if cam_env is not None:
        cands += [_Candidate(c.name, "camera", c.lat, c.lon) for c in cam_env.records]
    bike_env = usable(FeedName.CITIBIKE)
    if bike_env is not None:
        cands += [_Candidate(s.name, "citibike_station", s.lat, s.lon) for s in bike_env.records]

    aliases = _NORMALIZED_ALIASES.get(q, frozenset())
    scored: list[tuple[MatchMethod, float, _Candidate]] = []
    for cand in cands:
        # Aliases only ever name stations.
        hit = _score(
            q, normalize(cand.name), aliases if cand.kind == "subway_station" else frozenset()
        )
        if hit is not None:
            scored.append((hit[0], hit[1], cand))
    scored.sort(
        key=lambda t: (_METHOD_RANK[t[0]], _KIND_RANK[t[2].kind], -t[1], len(t[2].name), t[2].name)
    )
    matches: list[PlaceMatch] = []
    for method, score, cand in scored[:limit]:
        borough, nta, nta_name = _fill(cand, boundaries)
        matches.append(
            PlaceMatch(
                query=query,
                name=cand.name,
                kind=cand.kind,
                method=method,
                score=score,
                lat=cand.lat,
                lon=cand.lon,
                borough=borough,
                nta=nta,
                nta_name=nta_name,
                suggested_radius_m=_RADIUS[cand.kind],
            )
        )
    return matches, provenance


async def locate_point(
    services: Services, lat: float, lon: float
) -> tuple[PlaceMatch | None, list[Provenance]]:
    """Borough + NTA containing the point (boundaries feed), as a `kind="point"` match."""
    env = await _fetch(services, FeedName.BOUNDARIES)
    if env is None:
        # Feed not registered: say so, so callers never read it as "outside NYC".
        absent = Provenance(
            feed=FeedName.BOUNDARIES.value,
            status="not_configured",
            record_count=0,
            error="not_configured: boundaries feed is not registered",
        )
        return None, [absent]
    prov = [provenance_from_envelope(env)]
    if env.status == "error":
        return None, prov
    hit = locate(lat, lon, env.records)
    if hit is None:
        return None, prov
    boro, nta = hit
    borough = boro.name if boro is not None else (nta.borough if nta is not None else None)
    label = nta.name if nta is not None else (boro.name if boro is not None else "")
    return (
        PlaceMatch(
            query=f"{lat:.5f},{lon:.5f}",
            name=label,
            kind="point",
            method="coordinates",
            score=1.0,
            lat=lat,
            lon=lon,
            borough=borough.upper() if borough else None,
            nta=nta.id if nta is not None else None,
            nta_name=nta.name if nta is not None else None,
            suggested_radius_m=_RADIUS["point"],
        ),
        prov,
    )
