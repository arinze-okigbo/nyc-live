"""unusual.baseline / is_it_unusual / crowd_level.

metric_samples, density rows and feed records are CONSTRUCTED inputs (not upstream
fixtures). Time is frozen: NOW is Tue 2026-09-08 11:20 America/New_York.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nyc_live.contracts import (
    DensitySample,
    DetectionClass,
    ElevatorEquipmentType,
    ElevatorOutage,
    FeedName,
    SubwayAlert,
)
from nyc_live.services import places
from nyc_live.services.places import PlaceMatch
from nyc_live.services.semantic import compute, unusual
from nyc_live.services.semantic.metrics import MIN_BASELINE_SAMPLES
from nyc_live.services.semantic.types import Missing, Section
from nyc_live.services.semantic.unusual import (
    baseline,
    crowd_level,
    density_confidence,
    is_it_unusual,
)
from nyc_live.store import Store
from tests.mcp.conftest import CAM_ONLINE, TIMES_SQ, DownAdapter, StaticAdapter, cameras
from tests.services.test_semantic_compute import make_services, static
from tests.services.test_semantic_history import put

NOW = datetime(2026, 9, 8, 15, 20, tzinfo=UTC)
HOUR = datetime(2026, 9, 8, 15, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compute, "now_utc", lambda: NOW)
    monkeypatch.setattr(unusual, "now_utc", lambda: NOW)


def weekly(store: Store, metric: str, values: list[float], **kw: Any) -> None:
    """Same-slot rows: one per week back from NOW's hour bucket (k = 1..len)."""
    for k, v in enumerate(values, start=1):
        put(store, metric, HOUR - timedelta(weeks=k), v, **kw)


def test_baseline_same_slot_window_and_own_bucket_excluded(store: Store) -> None:
    weekly(store, "subway.trains_active", [10, 20, 30, 40, 50, 60, 70, 80, 90])
    put(store, "subway.trains_active", HOUR, 999.0)  # own bucket
    put(store, "subway.trains_active", HOUR - timedelta(weeks=1, hours=-1), 999.0)  # other hour
    put(store, "subway.trains_active", HOUR - timedelta(weeks=1, days=1), 999.0)  # other weekday
    b = baseline(store, "subway.trains_active", "city", "nyc", NOW, weeks=8)
    assert b is not None
    # window floors to the bucket 8 weeks back, so k=1..8 count and k=9 (90) does not
    assert b.n_samples == 8
    assert (b.median, b.p10, b.p90) == (45.0, 17.0, 73.0)
    assert b.slot == "Tue 11:00 America/New_York"
    assert b.window_end == HOUR


def test_baseline_none_without_rows_and_daily_slot(store: Store) -> None:
    assert baseline(store, "subway.trains_active", "city", "nyc", NOW) is None
    day = datetime(2026, 9, 8, 4, 0, tzinfo=UTC)
    for k in range(1, 4):
        put(store, "nyc311.requests", day - timedelta(weeks=k), 100.0 * k)
    put(store, "nyc311.requests", day - timedelta(days=1), 5000.0)  # Monday
    b = baseline(store, "nyc311.requests", "city", "nyc", NOW)
    assert b is not None and b.n_samples == 3 and b.median == 200.0
    assert b.slot == "Tue America/New_York"


def test_baseline_hostile_scope_id_is_bound(store: Store) -> None:
    weekly(store, "subway.trains_active", [1, 2, 3])
    assert baseline(store, "subway.trains_active", "city", "'; DROP TABLE x; --", NOW) is None
    assert "metric_samples" in store.tables()


def alerts(n: int) -> list[SubwayAlert]:
    return [SubwayAlert(id=str(i), header="h", routes=["1"]) for i in range(n)]


async def test_above_usual_reports_ratio_and_summary_first(store: Store) -> None:
    weekly(store, "subway.alerts_active", [1.0] * 7)
    weekly(store, "elevator.outages_active", [3.0, 4.0, 5.0, 3.0, 4.0, 5.0, 4.0])
    outages = [
        ElevatorOutage(
            equipment_id=str(i), equipment_type=ElevatorEquipmentType.ELEVATOR, station="s"
        )
        for i in range(4)
    ]
    svc = make_services(
        [
            static(FeedName.MTA_SUBWAY_ALERTS, alerts(3)),
            static(FeedName.MTA_ELEVATOR_OUTAGES, outages),
        ],
        store=store,
    )
    ans = await is_it_unusual(svc)
    hot = ans.sections["subway.alerts_active@city:nyc"]
    assert isinstance(hot, Section)
    assert hot.data["verdict"] == "above usual"
    assert hot.data["value"] == 3.0 and hot.data["ratio_to_median"] == 3.0
    assert hot.data["baseline"]["n_samples"] == 7
    calm = ans.sections["elevator.outages_active@city:nyc"]
    assert isinstance(calm, Section) and calm.data["verdict"] == "usual"
    assert "above usual" in ans.summary[0] and "subway.alerts_active" in ans.summary[0]
    assert next(iter(ans.sections)) == "subway.alerts_active@city:nyc"  # unusual first
    assert ans.counts["unusual"] == 1 and ans.counts["usual"] == 1
    # route scope is skipped unless the metric is named
    assert "subway.alerts_active@route:1" not in ans.sections
    named = await is_it_unusual(svc, metric="subway.alerts_active")
    assert "subway.alerts_active@route:1" in named.sections


async def test_below_usual_and_insufficient_history(store: Store) -> None:
    weekly(store, "subway.alerts_active", [5.0, 6.0, 7.0, 5.0, 6.0, 7.0])  # exactly 6 = minimum
    weekly(store, "elevator.outages_active", [1.0, 2.0, 3.0])
    svc = make_services(
        [
            static(FeedName.MTA_SUBWAY_ALERTS, alerts(1)),
            static(
                FeedName.MTA_ELEVATOR_OUTAGES,
                [
                    ElevatorOutage(
                        equipment_id="1",
                        equipment_type=ElevatorEquipmentType.ESCALATOR,
                        station="s",
                    )
                ],
            ),
        ],
        store=store,
    )
    ans = await is_it_unusual(svc)
    low = ans.sections["subway.alerts_active@city:nyc"]
    assert isinstance(low, Section) and low.data["verdict"] == "below usual"
    thin = ans.sections["elevator.outages_active@city:nyc"]
    assert isinstance(thin, Missing) and thin.reason == "insufficient_history"
    assert "3" in thin.message and str(MIN_BASELINE_SAMPLES) in thin.message
    assert ans.counts["insufficient_history"] >= 1


async def test_nothing_unusual_says_counts(store: Store) -> None:
    weekly(store, "subway.alerts_active", [1.0, 2.0, 3.0, 1.0, 2.0, 3.0])
    weekly(store, "elevator.outages_active", [1.0])
    svc = make_services([static(FeedName.MTA_SUBWAY_ALERTS, alerts(2))], store=store)
    ans = await is_it_unusual(svc)
    assert ans.counts["unusual"] == 0 and ans.counts["usual"] == 1
    assert any("Nothing looks unusual: 1 comparison" in s for s in ans.summary)


async def test_no_baseline_at_all_says_cannot_tell_not_nothing_unusual(store: Store) -> None:
    # empty metric_samples: zero comparisons must never read as "nothing unusual"
    svc = make_services([static(FeedName.MTA_SUBWAY_ALERTS, alerts(2))], store=store)
    ans = await is_it_unusual(svc)
    assert ans.counts["usual"] == 0 and ans.counts["unusual"] == 0
    assert any(s.startswith("Cannot tell yet") for s in ans.summary)
    assert not any("Nothing looks unusual" in s for s in ans.summary)


SUNDAY = datetime(2026, 9, 6, 4, 0, tzinfo=UTC)  # NY midnight, Sun 2026-09-06 (EDT)


async def test_historical_mode_reads_the_warehouse_alone(store: Store) -> None:
    for k in range(1, 9):
        put(store, "nyc311.requests", SUNDAY - timedelta(weeks=k), 100.0 + k)
    put(store, "nyc311.requests", SUNDAY + timedelta(days=1), 9999.0)  # Monday: other slot
    put(store, "nyc311.requests", SUNDAY, 300.0, n=300)
    svc = make_services([], store=store)  # no feeds at all: nothing live can be used
    ans = await is_it_unusual(svc, metric="nyc311.requests", at=SUNDAY + timedelta(hours=15))
    sec = ans.sections["nyc311.requests@city:nyc"]
    assert isinstance(sec, Section)
    assert sec.data["value"] == 300.0 and sec.data["verdict"] == "above usual"
    assert sec.data["baseline"]["slot"] == "Sun America/New_York"
    assert sec.data["baseline"]["n_samples"] == 8
    assert sec.provenance[-1].feed == "warehouse:metric_samples"
    assert ans.scope["mode"] == "historical"


async def test_historical_mode_with_nothing_stored_says_so(store: Store) -> None:
    svc = make_services([], store=store)
    ans = await is_it_unusual(svc, metric="nyc311.requests", at=SUNDAY)
    assert ans.counts["samples"] == 0
    assert any(s.startswith("No stored values") for s in ans.summary)


async def test_store_none_reports_current_and_no_store_missing() -> None:
    svc = make_services([static(FeedName.MTA_SUBWAY_ALERTS, alerts(2))], store=None)
    ans = await is_it_unusual(svc)
    m = ans.sections["subway.alerts_active@city:nyc"]
    assert isinstance(m, Missing) and m.reason == "no_store"
    cur = ans.sections["current"]
    assert isinstance(cur, Section)
    assert {
        "metric": "subway.alerts_active",
        "scope_type": "city",
        "scope_id": "nyc",
    }.items() <= cur.data["values"][0].items()
    assert cur.data["values"][0]["value"] == 2.0


async def test_feed_down_is_a_missing_section_not_a_zero(store: Store) -> None:
    svc = make_services([DownAdapter(FeedName.MTA_SUBWAY_ALERTS)], store=store)
    ans = await is_it_unusual(svc, metric="subway.alerts_active")
    sec = ans.sections["subway.alerts_active@feed:mta_subway_alerts"]
    assert isinstance(sec, Missing) and sec.reason == "upstream_http"
    assert ans.counts["samples"] == 0


async def test_bad_inputs_raise() -> None:
    svc = make_services()
    with pytest.raises(ValueError, match="unknown metric"):
        await is_it_unusual(svc, metric="x")
    with pytest.raises(ValueError, match="unknown borough"):
        await is_it_unusual(svc, borough="Gotham")
    with pytest.raises(ValueError, match="timezone-aware"):
        await is_it_unusual(svc, at=datetime(2026, 1, 1))


# --- crowd_level ---------------------------------------------------------------------


def match(
    lat: float = TIMES_SQ[0], lon: float = TIMES_SQ[1], nta: str | None = "MN0501"
) -> PlaceMatch:
    return PlaceMatch(
        query="times square",
        name="Times Sq-42 St",
        kind="subway_station",
        method="exact",
        score=1.0,
        lat=lat,
        lon=lon,
        borough="MANHATTAN",
        nta=nta,
        nta_name="Midtown",
        suggested_radius_m=400.0,
    )


def patch_place(monkeypatch: pytest.MonkeyPatch, result: list[PlaceMatch]) -> None:
    async def fake(
        services: Any, query: str, *, limit: int = 5
    ) -> tuple[list[PlaceMatch], list[Any]]:
        return result, []

    monkeypatch.setattr(places, "resolve_place", fake)


def density_rows(store: Store, persons: int) -> None:
    t = NOW - timedelta(minutes=1)
    store.insert_density_samples(
        [
            DensitySample(
                camera_id=CAM_ONLINE, ts=t, cls=DetectionClass.PERSON, count=persons, model="m"
            ),
            DensitySample(camera_id=CAM_ONLINE, ts=t, cls=DetectionClass.CAR, count=2, model="m"),
        ]
    )


def cam_adapter() -> StaticAdapter[Any]:
    return StaticAdapter(FeedName.DOT_CAMERAS, cameras())


async def test_crowd_above_usual_with_notes(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    patch_place(monkeypatch, [match()])
    density_rows(store, persons=10)
    weekly(store, "density.persons", [2.0] * 7, scope_type="camera", scope_id=CAM_ONLINE)
    weekly(store, "density.persons", [3.0] * 7, scope_type="nta", scope_id="MN0501")
    svc = make_services([cam_adapter()], store=store)
    ans = await crowd_level(svc, place="times square")
    cam = ans.sections[f"density.persons@camera:{CAM_ONLINE}"]
    assert isinstance(cam, Section) and cam.data["verdict"] == "above usual"
    assert cam.data["value"] == 10.0 and cam.data["ratio_to_median"] == 5.0
    assert isinstance(ans.sections["density.persons@nta:MN0501"], Section)
    # no vehicle history seeded
    veh = ans.sections[f"density.vehicles@camera:{CAM_ONLINE}"]
    assert isinstance(veh, Missing) and veh.reason == "insufficient_history"
    det = ans.sections["detections"]
    assert isinstance(det, Section) and det.data["cameras"][0]["persons_per_frame"] == 10.0
    assert any("not headcounts" in n for n in det.notes)
    assert any("not headcounts" in n for n in ans.scope["notes"])
    assert ans.scope["place"]["name"] == "Times Sq-42 St"
    # confidence comes from the frames behind each reading and its baseline size
    frames = det.data["frames"]
    assert det.data["confidence"]["frames"] == frames
    assert det.data["confidence"]["level"] == density_confidence(frames)["level"]
    assert det.data["cameras"][0]["confidence"] in {"low", "medium", "high"}
    assert cam.data["confidence"]["baseline_samples"] == 7


async def test_crowd_no_coverage_names_nearest_camera(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_place(monkeypatch, [match(lat=40.80, lon=-73.90, nta=None)])
    svc = make_services([cam_adapter()], store=store)
    ans = await crowd_level(svc, place="somewhere", radius_m=300)
    m = ans.sections["crowd"]
    assert isinstance(m, Missing) and m.reason == "no_coverage"
    assert re.search(
        r"nearest is (7 Ave @ 42 St|Broadway @ 43 St|State St @ Battery Pl) at \d+ m", m.message
    )
    assert "not headcounts" in m.message


async def test_crowd_no_samples_is_insufficient_history(store: Store) -> None:
    svc = make_services([cam_adapter()], store=store)
    ans = await crowd_level(svc, lat=TIMES_SQ[0], lon=TIMES_SQ[1])
    m = ans.sections["crowd"]
    assert isinstance(m, Missing) and m.reason == "insufficient_history"


async def test_crowd_place_unresolved_and_store_none(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_place(monkeypatch, [])
    ans = await crowd_level(make_services(), place="atlantis")
    m = ans.sections["place"]
    assert isinstance(m, Missing) and m.reason == "place_not_resolved"
    ans2 = await crowd_level(make_services(store=None), lat=40.75, lon=-73.98)
    m2 = ans2.sections["crowd"]
    assert isinstance(m2, Missing) and m2.reason == "no_store"
    with pytest.raises(ValueError):
        await crowd_level(make_services())


def test_density_confidence_grades_frames_and_baseline() -> None:
    assert density_confidence(1)["level"] == "low"
    assert density_confidence(5)["level"] == "medium"
    assert density_confidence(30)["level"] == "high"
    # a thin baseline caps the level; a missing one is not graded
    assert density_confidence(30, 7)["level"] == "medium"
    assert density_confidence(30, 8)["level"] == "high"
    assert density_confidence(30, 3)["level"] == "low"
    assert density_confidence(2, 8)["level"] == "low"
    assert density_confidence(30)["baseline_samples"] is None
