"""The in-dashboard density sampler: ONNX decode, sample rows, ticks, and honest off states."""

from __future__ import annotations

import io
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from nyc_dash import density_sampler as ds
from nyc_dash.app import create_app
from nyc_live.config import Settings
from nyc_live.contracts import (
    CameraFrame,
    DetectionClass,
    ErrorKind,
    FeedName,
    FeedUnavailable,
    now_utc,
)
from nyc_live.services import Services
from nyc_live.services.density import density_now
from nyc_live.store import Store

from .conftest import CAM_ONLINE, Fakes, cameras, make_services

REPO_MODEL = Path(__file__).resolve().parents[2] / "models" / ds.MODEL_FILE


def _raw(*boxes: tuple[float, float, float, float, int, float], n: int = 8) -> np.ndarray[Any, Any]:
    """A YOLO11 (1, 84, n) output with the given (cx, cy, w, h, coco_class, score) boxes."""
    out = np.zeros((1, 84, n), dtype=np.float32)
    for i, (cx, cy, w, h, cls, score) in enumerate(boxes):
        out[0, :4, i] = (cx, cy, w, h)
        out[0, 4 + cls, i] = score
    return out


def test_postprocess_nms_threshold_and_class_filter() -> None:
    raw = _raw(
        (320, 320, 100, 200, 0, 0.9),  # person
        (322, 318, 100, 200, 0, 0.8),  # same person, suppressed by NMS
        (100, 100, 50, 50, 2, 0.6),  # car
        (500, 500, 40, 40, 4, 0.95),  # aeroplane: not a contract class
        (200, 400, 30, 30, 0, 0.1),  # below the 0.25 threshold
    )
    out = ds.postprocess(raw, width=640, height=640, ratio=1.0, pad_x=0, pad_y=0)
    classes = sorted(c.value for c, _, _ in out)
    assert classes == ["car", "person"]
    person = next(b for b in out if b[0] is DetectionClass.PERSON)
    assert person[1] == pytest.approx(0.9)
    assert person[2] == pytest.approx(100 * 200 / (640 * 640))


def test_postprocess_maps_boxes_back_through_the_letterbox() -> None:
    # A 1280x720 frame letterboxed into 640: ratio 0.5, 140 px of vertical padding.
    raw = _raw((320, 320, 100, 100, 0, 0.9))
    (box,) = ds.postprocess(raw, width=1280, height=720, ratio=0.5, pad_x=0, pad_y=140)
    assert box[2] == pytest.approx((200 * 200) / (1280 * 720))


def test_build_samples_one_row_per_class_with_zeros() -> None:
    det = ds.Detection(
        width=352,
        height=240,
        inference_ms=12.0,
        boxes=[(DetectionClass.PERSON, 0.8, 0.01), (DetectionClass.PERSON, 0.6, 0.03)],
    )
    rows = ds.build_samples("c1", now_utc(), det)
    assert len(rows) == len(DetectionClass)
    person = next(r for r in rows if r.cls is DetectionClass.PERSON)
    assert person.count == 2
    assert person.confidence_mean == pytest.approx(0.7)
    assert person.bbox_area_frac_mean == pytest.approx(0.02)
    assert person.model == "yolo11n-onnx"
    car = next(r for r in rows if r.cls is DetectionClass.CAR)
    assert car.count == 0 and car.confidence_mean is None


def test_select_cameras_is_stable_and_online_only() -> None:
    cams = cameras()
    picked = ds.select_cameras(cams, 5)
    assert [c.id for c in picked] == [CAM_ONLINE]
    assert ds.select_cameras(list(reversed(cams)), 5) == picked


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (352, 240), (90, 90, 90)).save(buf, format="JPEG")
    return buf.getvalue()


class Frames:
    def __init__(self, *, fail: set[str] | None = None) -> None:
        self.fail = fail or set()
        self.calls: list[str] = []

    async def get_frame(self, camera_id: str) -> CameraFrame:
        self.calls.append(camera_id)
        if camera_id in self.fail:
            raise FeedUnavailable(FeedName.DOT_CAMERA_FRAMES, "down", kind=ErrorKind.UPSTREAM_HTTP)
        data = _jpeg()
        t = now_utc()
        return CameraFrame(
            camera_id=camera_id,
            fetched_at=t,
            stale_after=t + timedelta(seconds=2),
            content_type="image/jpeg",
            data=data,
            byte_size=len(data),
        )


class StubDetector:
    def __init__(self, _path: Path) -> None:
        self.seen = 0

    def detect(self, jpeg: bytes) -> ds.Detection:
        assert jpeg[:2] == b"\xff\xd8"
        self.seen += 1
        return ds.Detection(
            width=352, height=240, inference_ms=5.0, boxes=[(DetectionClass.PERSON, 0.9, 0.02)]
        )


def _cfg(tmp_path: Path, **kw: Any) -> ds.SamplerConfig:
    model = tmp_path / "m.onnx"
    model.write_bytes(b"stub")
    base: dict[str, Any] = {
        "mode": "auto",
        "model_path": model,
        "cameras": 24,
        "interval_s": 300.0,
        "retention_days": 56,
    }
    base.update(kw)
    return ds.SamplerConfig(**base)


def _services(settings: Settings, fakes: Fakes, frames: Any) -> Services:
    svc = make_services(settings, httpx.AsyncClient(), fakes, None)
    svc.frames = frames
    return svc


async def test_tick_spools_samples_a_reader_can_see(
    settings: Settings, fakes: Fakes, tmp_path: Path
) -> None:
    svc = _services(settings, fakes, Frames())
    sampler = ds.DensitySampler(svc, config=_cfg(tmp_path), detector_factory=StubDetector)
    assert await sampler.setup()
    assert sampler.status.state == "running"
    n = await sampler.tick()
    assert n == len(DetectionClass)
    assert sampler.status.last_frames_ok == 1 and sampler.status.last_frames_failed == 0
    parts = list(settings.density_spool_dir.rglob("*.parquet"))
    assert len(parts) == 1
    # Nothing but counts lands on disk: no JPEG bytes anywhere under the data dir.
    for f in settings.data_dir.rglob("*"):
        if f.is_file():
            assert b"\xff\xd8\xff" not in f.read_bytes()
    Store(settings.duckdb_path).close()
    with Store(
        settings.duckdb_path, read_only=True, density_spool_dir=settings.density_spool_dir
    ) as reader:
        env = density_now(reader, cameras=cameras())
    assert env.status != "error", env.error
    assert env.records[0].camera_id == CAM_ONLINE
    assert env.records[0].person_mean == 1.0


async def test_failed_frames_are_counted_not_invented(
    settings: Settings, fakes: Fakes, tmp_path: Path
) -> None:
    svc = _services(settings, fakes, Frames(fail={CAM_ONLINE}))
    sampler = ds.DensitySampler(svc, config=_cfg(tmp_path), detector_factory=StubDetector)
    assert await sampler.setup()
    assert await sampler.tick() == 0
    assert sampler.status.last_frames_failed == 1
    assert not list(settings.density_spool_dir.rglob("*.parquet"))


async def test_off_switch_and_missing_model_are_reported(
    settings: Settings, fakes: Fakes, tmp_path: Path
) -> None:
    svc = _services(settings, fakes, Frames())
    off = ds.DensitySampler(svc, config=_cfg(tmp_path, mode="off"), detector_factory=StubDetector)
    assert not await off.setup()
    assert off.status.state == "off" and "NYC_DASH_DENSITY=off" in off.status.message
    missing = ds.DensitySampler(
        svc,
        config=_cfg(tmp_path, model_path=tmp_path / "nope.onnx"),
        detector_factory=StubDetector,
    )
    assert not await missing.setup()
    assert "does not exist" in missing.status.message


def test_startup_delay_defaults_to_two_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NYC_DASH_DENSITY_STARTUP_DELAY_S", raising=False)
    assert ds.SamplerConfig.from_env().startup_delay_s == 120.0
    monkeypatch.setenv("NYC_DASH_DENSITY_STARTUP_DELAY_S", "0")
    assert ds.SamplerConfig.from_env().startup_delay_s == 0.0
    monkeypatch.setenv("NYC_DASH_DENSITY_STARTUP_DELAY_S", "-5")
    assert ds.SamplerConfig.from_env().startup_delay_s == 0.0


async def test_run_waits_the_startup_delay_before_setup(
    settings: Settings, fakes: Fakes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _services(settings, fakes, Frames())
    sampler = ds.DensitySampler(
        svc,
        config=_cfg(tmp_path, startup_delay_s=120.0, model_path=tmp_path / "nope.onnx"),
        detector_factory=StubDetector,
    )
    slept: list[float] = []
    seen: list[str] = []

    async def fake_sleep(s: float) -> None:
        slept.append(s)
        seen.append(sampler.status.message)

    monkeypatch.setattr(ds.asyncio, "sleep", fake_sleep)
    await sampler._run()  # pyright: ignore[reportPrivateUsage]
    assert slept == [120.0]
    assert "waiting 120 s" in seen[0]
    assert sampler.status.state == "off" and "does not exist" in sampler.status.message


async def test_model_download_is_hash_checked(
    settings: Settings, respx_mock: Any, tmp_path: Path
) -> None:
    respx_mock.get(ds.MODEL_URL).mock(return_value=httpx.Response(200, content=b"tampered"))
    cfg = _cfg(tmp_path, model_path=None)
    async with httpx.AsyncClient() as client:
        path, why = await ds.resolve_model(cfg, tmp_path / "data", client, search_repo=False)
    assert path is None
    assert "SHA-256" in why
    assert not (tmp_path / "data" / "models" / ds.MODEL_FILE).exists()


def test_health_reports_the_sampler(services: Services) -> None:
    with TestClient(create_app(services)) as c:
        body = c.get("/api/health").json()
    assert body["density_sampler"]["state"] == "off"


@pytest.mark.skipif(not REPO_MODEL.is_file(), reason="models/yolo11n.onnx not present")
def test_real_onnx_model_runs_on_a_frame() -> None:
    pytest.importorskip("onnxruntime")
    assert ds._sha256(REPO_MODEL) == ds.MODEL_SHA256
    det = ds.OnnxDetector(REPO_MODEL).detect(_jpeg())
    assert (det.width, det.height) == (352, 240)
    assert det.inference_ms > 0
    assert det.boxes == []  # a flat grey frame holds nothing to detect
