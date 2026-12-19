"""Question coverage map: real user questions -> the MCP tool calls that answer them.

Each question names the tool calls an agent should make and, per call, which answer
sections must be present (as a Section, or as a Missing whose reason is allowed). Offline
this runs against fixture-backed services; with `-m live` it runs against real feeds, and a
question that cannot be answered must fail with the exact missing feed or key, never pass
silently.

Placeholders in args: "{place:<query>}" is replaced by the first resolve_place match's
lat/lon before the call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Offline stand-ins for "{place:<query>}" (real coordinates of the named places); live runs
# resolve them through the resolve_place tool instead.
OFFLINE_PLACES: dict[str, tuple[float, float]] = {
    "Bedford Av": (40.717304, -73.956872),
    "Union Square": (40.735736, -73.990568),
    "Penn Station": (40.750373, -73.991057),
    "Grand Central": (40.751776, -73.976848),
    "Barclays": (40.684359, -73.977666),
}


# Missing reasons that are an honest, expected answer in this environment.
KEY_GATED = frozenset({"not_configured"})
NO_HISTORY = frozenset({"insufficient_history", "no_store"})
NO_CAMERA = frozenset({"no_coverage", "insufficient_history", "no_store"})


@dataclass(frozen=True)
class Call:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    sections: tuple[str, ...] = ()  # semantic tools: required section keys (prefix match)
    allow_missing: frozenset[str] = frozenset()  # Missing reasons accepted for those sections
    envelope: bool = False  # raw tool: returns an Envelope dump instead of a SemanticAnswer


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    calls: tuple[Call, ...]
    source: str = "added"  # "brief" = one of the upgrade prompt's target questions


CITY_SECTIONS = ("weather", "subway", "rail", "citibike", "nyc311", "collisions", "events")

QUESTIONS: tuple[Question, ...] = (
    # --- the upgrade brief's target questions -------------------------------------------
    Question(
        "headline",
        "What is happening in New York City right now, and is any of it unusual?",
        (
            Call("city_now", sections=CITY_SECTIONS, allow_missing=KEY_GATED),
            Call("is_it_unusual", allow_missing=NO_HISTORY),
        ),
        "brief",
    ),
    Question(
        "l_train",
        "Is the L train running normally? When is the next one at Bedford Av?",
        (
            Call("transit_status", {"line": "L"}, sections=("subway",)),
            Call("resolve_place", {"query": "Bedford Av"}, envelope=True),
            Call("near_me", {"lat": "{place:Bedford Av}", "radius_m": 300}, sections=("subway",)),
        ),
        "brief",
    ),
    Question(
        "times_sq_crowd",
        "How crowded is Times Square compared to a normal Thursday?",
        (Call("crowd_level", {"place": "Times Square"}, allow_missing=NO_CAMERA),),
        "brief",
    ),
    Question(
        "near_me_2h",
        "What's going on near Union Square in the next couple of hours?",
        (
            Call(
                "near_me",
                {"lat": "{place:Union Square}", "radius_m": 800},
                sections=("subway", "events", "closures"),
                allow_missing=KEY_GATED,
            ),
        ),
        "brief",
    ),
    Question(
        "brooklyn_last_night",
        "Was anything unusual in Brooklyn last night?",
        (
            Call("is_it_unusual", {"borough": "Brooklyn"}, allow_missing=NO_HISTORY),
            Call("what_changed", {"minutes": 720, "borough": "Brooklyn"}, allow_missing=NO_HISTORY),
        ),
        "brief",
    ),
    Question(
        "citibike_penn_rain",
        "Are there Citi Bikes near Penn Station, and is it about to rain?",
        (
            Call(
                "citibike_status", {"lat": "{place:Penn Station}", "radius_m": 500}, envelope=True
            ),
            Call("weather_now", envelope=True),
        ),
        "brief",
    ),
    Question(
        "most_delayed_lines",
        "Which lines are most delayed today compared to yesterday?",
        (
            Call("transit_status", {"mode": "subway"}, sections=("subway",)),
            Call(
                "history_query",
                {
                    "metric": "subway.headway_s_max",
                    "scope_type": "route",
                    "scope_id": "A",
                    "bucket": "day",
                },
                allow_missing=NO_HISTORY,
            ),
        ),
        "brief",
    ),
    Question(
        "fdr_camera",
        "Show me a live camera near the FDR. Is traffic moving?",
        (
            Call(
                "nearby_cameras", {"lat": 40.7484, "lon": -73.9690, "radius_m": 800}, envelope=True
            ),
            Call(
                "crowd_level",
                {"lat": 40.7484, "lon": -73.9690, "radius_m": 800},
                allow_missing=NO_CAMERA,
            ),
        ),
        "brief",
    ),
    Question(
        "what_changed_hour",
        "What changed in the last hour?",
        (Call("what_changed", {"minutes": 60}, allow_missing=NO_HISTORY),),
        "brief",
    ),
    # --- added questions ---------------------------------------------------------------
    Question(
        "borough_now",
        "What's happening in the Bronx right now?",
        (Call("city_now", {"borough": "Bronx"}, sections=CITY_SECTIONS, allow_missing=KEY_GATED),),
    ),
    Question(
        "subway_overall",
        "How is the subway doing right now?",
        (Call("transit_status", {"mode": "subway"}, sections=("subway",)),),
    ),
    Question(
        "a_train",
        "Is the A train delayed?",
        (Call("transit_status", {"line": "A"}, sections=("subway",)),),
    ),
    Question(
        "lirr",
        "Are LIRR trains running late?",
        (Call("transit_status", {"line": "lirr"}, sections=("rail",)),),
    ),
    Question(
        "metro_north",
        "Is Metro-North on time?",
        (Call("transit_status", {"line": "metro-north"}, sections=("rail",)),),
    ),
    Question(
        "ferry",
        "Is the NYC Ferry running?",
        (Call("transit_status", {"mode": "ferry"}, sections=("ferry",)),),
    ),
    Question(
        "bus",
        "Where are buses right now?",
        (Call("transit_status", {"mode": "bus"}, sections=("bus",), allow_missing=KEY_GATED),),
    ),
    Question(
        "subway_alerts",
        "Are there any subway service alerts?",
        (Call("subway_alerts", envelope=True),),
    ),
    Question(
        "rail_alerts",
        "Any LIRR or Metro-North alerts?",
        (Call("commuter_rail_alerts", envelope=True),),
    ),
    Question(
        "grand_central_next",
        "When's the next train at Grand Central?",
        (Call("near_me", {"lat": "{place:Grand Central}", "radius_m": 300}, sections=("subway",)),),
    ),
    Question(
        "elevators",
        "Are any subway elevators out of service?",
        (Call("elevator_outages", envelope=True),),
    ),
    Question(
        "weather", "What's the weather like right now?", (Call("weather_now", envelope=True),)
    ),
    Question("air", "How's the air quality today?", (Call("air_quality", envelope=True),)),
    Question(
        "noise_311",
        "Any 311 complaints near Washington Square Park?",
        (Call("nearby_311", {"lat": 40.7308, "lon": -73.9973, "radius_m": 600}, envelope=True),),
    ),
    Question(
        "crashes_queens",
        "Have there been crashes in Queens recently?",
        (Call("collisions", {"borough": "Queens"}, envelope=True),),
    ),
    Question(
        "events_manhattan",
        "What events are happening in Manhattan?",
        (Call("permitted_events", {"borough": "Manhattan"}, envelope=True),),
    ),
    Question(
        "closures_barclays",
        "Any street closures near Barclays Center?",
        (Call("street_closures", {"lat": "{place:Barclays}", "radius_m": 1000}, envelope=True),),
    ),
    Question(
        "restaurants",
        "Any recent restaurant inspections near Chelsea Market?",
        (
            Call(
                "restaurant_inspections",
                {"lat": 40.7424, "lon": -74.0060, "radius_m": 500},
                envelope=True,
            ),
        ),
    ),
    Question(
        "traffic_511",
        "Any highway incidents or roadwork right now?",
        (Call("traffic_events_511", envelope=True, allow_missing=KEY_GATED),),
    ),
    Question(
        "locate",
        "What neighborhood is 40.7128, -74.0060 in?",
        (Call("locate", {"lat": 40.7128, "lon": -74.0060}, envelope=True),),
    ),
    Question(
        "history_311",
        "How many 311 requests did Brooklyn get each day last week?",
        (
            Call(
                "history_query",
                {
                    "metric": "nyc311.requests",
                    "scope_type": "borough",
                    "scope_id": "BROOKLYN",
                    "bucket": "day",
                },
                allow_missing=NO_HISTORY,
            ),
        ),
    ),
    Question(
        "history_citibike",
        "How has Citi Bike availability changed today?",
        (Call("history_query", {"metric": "citibike.bikes_available"}, allow_missing=NO_HISTORY),),
    ),
    Question(
        "crashes_unusual",
        "Were there more crashes than usual?",
        (Call("is_it_unusual", {"metric": "collisions.crashes"}, allow_missing=NO_HISTORY),),
    ),
    Question("feeds_down", "Which data feeds are down right now?", (Call("feed_health"),)),
    Question(
        "catalog",
        "What data do you have, and how far back does it go?",
        (Call("data_catalog", sections=("feeds", "metrics")),),
    ),
    Question(
        "cameras_bridge",
        "Show traffic cameras near the Brooklyn Bridge.",
        (
            Call(
                "nearby_cameras", {"lat": 40.7061, "lon": -73.9969, "radius_m": 800}, envelope=True
            ),
        ),
    ),
    Question(
        "near_point",
        "What's around 40.7580, -73.9855?",
        (
            Call(
                "near_me",
                {"lat": 40.7580, "lon": -73.9855},
                sections=("subway",),
                allow_missing=KEY_GATED,
            ),
        ),
    ),
)

assert len(QUESTIONS) >= 33, len(QUESTIONS)
assert len({q.id for q in QUESTIONS}) == len(QUESTIONS)
