"""In-process camera density sampler: YOLO11n on ONNX Runtime, no torch.

Production runs nyc-dash alone on a 1 GB VM, where the torch-based nyc-vision stack does
not fit and where the dashboard holds the DuckDB file read-only (so no separate process
could insert rows anyway). This sampler fills that gap from inside the dashboard:

* every ``NYC_DASH_DENSITY_INTERVAL_S`` (default 300 s) it takes a fixed, stable set of
  ``NYC_DASH_DENSITY_CAMERAS`` (default 24) online DOT cameras;
* fetches one frame per camera through the shared `FrameSource` (which enforces the 2 s
  per-camera minimum), runs YOLO11n on ONNX Runtime on one CPU thread, and keeps only the
  six contract classes;
* writes counts and box statistics, never pixels, as a Parquet part in the lock-free
  density spool (`nyc_live.density_spool`), which every reader unions with
  `density_samples`. The frame bytes are dropped as soon as detection returns.

It is the same model and the same thresholds as nyc-vision (``yolo11n``, conf 0.25,
640 px, NMS IoU 0.7); on 15 real DOT frames the two agreed on 113 of 115 boxes.

Switches (all optional; nothing here needs a key):

* ``NYC_DASH_DENSITY``: ``auto`` (default) runs when a model is available, ``off`` disables.
* ``NYC_DASH_DENSITY_MODEL``: path to ``yolo11n.onnx``. Otherwise the copy in the repo's
  ``models/`` directory, then ``$NYC_LIVE_DATA_DIR/models/yolo11n.onnx``, then a one-time
  download of the pinned file (SHA-256 checked) into that data directory.
* ``NYC_DASH_DENSITY_CAMERAS``, ``NYC_DASH_DENSITY_INTERVAL_S``,
  ``NYC_DASH_DENSITY_RETENTION_DAYS`` (default 56, eight weeks of baseline).

When it cannot run (switched off, onnxruntime missing, no model, download refused) it says
so in ``/api/health`` under ``density_sampler`` and the density endpoints keep answering
``not_configured``. It never writes made-up samples.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import logging
import os
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image

from nyc_live import density_spool
from nyc_live.contracts import (
    Camera,
    DensitySample,
    DetectionClass,
    FeedName,
    FeedUnavailable,
)
from nyc_live.services import Services

log = logging.getLogger(__name__)

MODEL_NAME = "yolo11n"
MODEL_FILE = "yolo11n.onnx"
MODEL_SHA256 = "2740fccea6de7fbf434d79d196d0e9211d9f26c7b465d539f38a2e3ac111c0ef"
MODEL_URL = (
    "https://raw.githubusercontent.com/arinze-okigbo/nyc-live/"
    "58a808f45f6d78a1c3f6bc835b23416cdcdce7a6/models/yolo11n.onnx"
)
"""The ONNX export of Ultralytics YOLO11n (AGPL-3.0), committed under ``models/``."""

CONFIDENCE = 0.25
IOU = 0.7
IMGSZ = 640
MAX_DET = 300

COCO_TO_CLASS: dict[int, DetectionClass] = {
    0: DetectionClass.PERSON,
    1: DetectionClass.BICYCLE,
    2: DetectionClass.CAR,
    3: DetectionClass.MOTORCYCLE,
    5: DetectionClass.BUS,
    7: DetectionClass.TRUCK,
}

DEFAULT_CAMERAS = 24
DEFAULT_INTERVAL_S = 300.0
DEFAULT_RETENTION_DAYS = 56
MIN_INTERVAL_S = 30.0
DEFAULT_STARTUP_DELAY_S = 120.0
"""Wait after process start before loading the model and running the first tick, so a cold
start (feed warm-up, first page loads) is not competing with detection on a 1 GB VM."""


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        return max(lo, min(hi, int(raw))) if raw else default
    except ValueError:
        log.warning("%s=%r is not an integer; using %d", name, raw, default)
        return default


def _env_float(name: str, default: float, lo: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return max(lo, float(raw)) if raw else default
    except ValueError:
        log.warning("%s=%r is not a number; using %s", name, raw, default)
        return default


@dataclass(frozen=True)
class SamplerConfig:
    mode: str
    model_path: Path | None
    cameras: int
    interval_s: float
    retention_days: int
    startup_delay_s: float = 0.0

    @classmethod
    def from_env(cls) -> SamplerConfig:
        mode = os.environ.get("NYC_DASH_DENSITY", "auto").strip().lower() or "auto"
        model = os.environ.get("NYC_DASH_DENSITY_MODEL", "").strip()
        return cls(
            mode=mode if mode in ("auto", "off") else "auto",
            model_path=Path(model) if model else None,
            cameras=_env_int("NYC_DASH_DENSITY_CAMERAS", DEFAULT_CAMERAS, 1, 200),
            interval_s=_env_float(
                "NYC_DASH_DENSITY_INTERVAL_S", DEFAULT_INTERVAL_S, MIN_INTERVAL_S
            ),
            retention_days=_env_int(
                "NYC_DASH_DENSITY_RETENTION_DAYS", DEFAULT_RETENTION_DAYS, 1, 3660
            ),
            startup_delay_s=_env_float(
                "NYC_DASH_DENSITY_STARTUP_DELAY_S", DEFAULT_STARTUP_DELAY_S, 0.0
            ),
        )


# --------------------------------------------------------------------------- detector


@dataclass(frozen=True)
class Detection:
    """Per-frame result: counts and box statistics only."""

    width: int
    height: int
    inference_ms: float
    boxes: list[tuple[DetectionClass, float, float]]  # (class, confidence, area fraction)


def letterbox(img: Image.Image, size: int = IMGSZ) -> tuple[np.ndarray[Any, Any], float, int, int]:
    """Resize keeping aspect ratio and pad to ``size`` x ``size`` with grey 114."""
    w, h = img.size
    r = min(size / w, size / h)
    nw, nh = round(w * r), round(h * r)
    canvas = Image.new("RGB", (size, size), (114, 114, 114))
    px, py = (size - nw) // 2, (size - nh) // 2
    canvas.paste(img.resize((nw, nh), Image.Resampling.BILINEAR), (px, py))
    arr = np.asarray(canvas, dtype=np.float32).transpose(2, 0, 1)[None] / 255.0
    return arr, r, px, py


def _nms(boxes: np.ndarray[Any, Any], scores: np.ndarray[Any, Any], iou: float) -> list[int]:
    order = list(np.argsort(-scores))
    keep: list[int] = []
    while order:
        i = int(order.pop(0))
        keep.append(i)
        if not order:
            break
        rest = np.array(order)
        xx1 = np.maximum(boxes[i, 0], boxes[rest, 0])
        yy1 = np.maximum(boxes[i, 1], boxes[rest, 1])
        xx2 = np.minimum(boxes[i, 2], boxes[rest, 2])
        yy2 = np.minimum(boxes[i, 3], boxes[rest, 3])
        inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)
        a = (boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1])
        b = (boxes[rest, 2] - boxes[rest, 0]) * (boxes[rest, 3] - boxes[rest, 1])
        overlap = inter / np.maximum(a + b - inter, 1e-9)
        order = [int(j) for j, o in zip(rest, overlap, strict=True) if o < iou]
    return keep


def postprocess(
    raw: np.ndarray[Any, Any],
    *,
    width: int,
    height: int,
    ratio: float,
    pad_x: int,
    pad_y: int,
    conf: float = CONFIDENCE,
    iou: float = IOU,
) -> list[tuple[DetectionClass, float, float]]:
    """Decode a YOLO11 ``(1, 84, N)`` output: threshold, per-class NMS, contract classes only.

    Box areas are measured in the original frame (padding removed, rescaled, clipped).
    """
    pred = np.asarray(raw, dtype=np.float32)[0].T  # (N, 4 + 80)
    scores = pred[:, 4:]
    cls = scores.argmax(axis=1)
    best = scores[np.arange(len(cls)), cls]
    mask = best >= conf
    pred, cls, best = pred[mask], cls[mask], best[mask]
    if len(pred) == 0:
        return []
    xyxy = np.stack(
        [
            pred[:, 0] - pred[:, 2] / 2,
            pred[:, 1] - pred[:, 3] / 2,
            pred[:, 0] + pred[:, 2] / 2,
            pred[:, 1] + pred[:, 3] / 2,
        ],
        axis=1,
    )
    keep: list[int] = []
    for c in np.unique(cls):
        idx = np.where(cls == c)[0]
        keep.extend(int(idx[k]) for k in _nms(xyxy[idx], best[idx], iou))
    keep.sort(key=lambda k: -float(best[k]))
    keep = keep[:MAX_DET]
    frame_area = float(width * height) or 1.0
    out: list[tuple[DetectionClass, float, float]] = []
    for k in keep:
        dc = COCO_TO_CLASS.get(int(cls[k]))
        if dc is None:
            continue
        x1 = np.clip((xyxy[k, 0] - pad_x) / ratio, 0, width)
        y1 = np.clip((xyxy[k, 1] - pad_y) / ratio, 0, height)
        x2 = np.clip((xyxy[k, 2] - pad_x) / ratio, 0, width)
        y2 = np.clip((xyxy[k, 3] - pad_y) / ratio, 0, height)
        area = float(max(x2 - x1, 0) * max(y2 - y1, 0)) / frame_area
        out.append((dc, min(max(float(best[k]), 0.0), 1.0), min(max(area, 0.0), 1.0)))
    return out


class OnnxDetector:
    """YOLO11n on ONNX Runtime, one CPU thread. Load once, call `detect` from a worker thread."""

    def __init__(self, model_path: Path, *, threads: int = 1) -> None:
        import onnxruntime as ort  # noqa: PLC0415 - optional, only when the sampler runs

        opts: Any = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        # No arena: ~36 MB less resident memory for ~10 ms more per frame (measured),
        # the right trade on the 1 GB production VM.
        opts.enable_cpu_mem_arena = False
        self._session: Any = ort.InferenceSession(
            str(model_path), opts, providers=["CPUExecutionProvider"]
        )
        self._input = str(self._session.get_inputs()[0].name)

    def detect(self, jpeg: bytes) -> Detection:
        img = Image.open(io.BytesIO(jpeg)).convert("RGB")  # raises on a broken frame
        width, height = img.size
        arr, ratio, px, py = letterbox(img)
        del img
        t = time.perf_counter()
        raw = self._session.run(None, {self._input: arr})[0]
        ms = (time.perf_counter() - t) * 1000.0
        boxes = postprocess(raw, width=width, height=height, ratio=ratio, pad_x=px, pad_y=py)
        return Detection(width=width, height=height, inference_ms=round(ms, 1), boxes=boxes)


def build_samples(camera_id: str, ts: datetime, det: Detection) -> list[DensitySample]:
    """One row per contract class, zero counts included (same shape nyc-vision writes)."""
    rows: list[DensitySample] = []
    for dc in DetectionClass:
        hits = [(c, a) for k, c, a in det.boxes if k == dc]
        n = len(hits)
        rows.append(
            DensitySample(
                camera_id=camera_id,
                ts=ts,
                cls=dc,
                count=n,
                confidence_mean=round(sum(c for c, _ in hits) / n, 4) if n else None,
                bbox_area_frac_mean=round(sum(a for _, a in hits) / n, 6) if n else None,
                model=f"{MODEL_NAME}-onnx",
                inference_ms=det.inference_ms,
                frame_w=det.width,
                frame_h=det.height,
            )
        )
    return rows


# --------------------------------------------------------------------------- model file


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _repo_model() -> Path:
    # packages/nyc-dash/src/nyc_dash/density_sampler.py -> repo root
    return Path(__file__).resolve().parents[4] / "models" / MODEL_FILE


async def resolve_model(
    cfg: SamplerConfig, data_dir: Path, client: httpx.AsyncClient, *, search_repo: bool = True
) -> tuple[Path | None, str]:
    """Find (or fetch once) the model. Returns (path, how) or (None, why not)."""
    if cfg.model_path is not None:
        if cfg.model_path.is_file():
            return cfg.model_path, f"NYC_DASH_DENSITY_MODEL={cfg.model_path}"
        return None, f"NYC_DASH_DENSITY_MODEL={cfg.model_path} does not exist"
    candidates = [data_dir / "models" / MODEL_FILE]
    if search_repo:
        candidates.insert(0, _repo_model())
    for candidate in candidates:
        if candidate.is_file() and _sha256(candidate) == MODEL_SHA256:
            return candidate, str(candidate)
    target = data_dir / "models" / MODEL_FILE
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        resp = await client.get(MODEL_URL, follow_redirects=True, timeout=120.0)
        resp.raise_for_status()
        if hashlib.sha256(resp.content).hexdigest() != MODEL_SHA256:
            return None, f"downloaded model from {MODEL_URL} failed its SHA-256 check"
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(resp.content)
        os.replace(tmp, target)
    except (httpx.HTTPError, OSError) as exc:
        return None, f"no model file and the download failed ({type(exc).__name__}: {exc})"
    return target, f"downloaded to {target}"


# --------------------------------------------------------------------------- sampler


def select_cameras(cameras: Sequence[Camera], n: int) -> list[Camera]:
    """A stable set: online cameras ordered by a hash of their id, first ``n``."""
    online = [c for c in cameras if c.is_online]
    online.sort(key=lambda c: hashlib.sha1(c.id.encode()).hexdigest())
    return online[:n]


@dataclass
class SamplerStatus:
    state: str = "starting"  # starting | running | off | error
    message: str = ""
    model: str | None = None
    cameras: int = 0
    interval_s: float = 0.0
    ticks: int = 0
    last_tick_at: str | None = None
    last_frames_ok: int = 0
    last_frames_failed: int = 0
    spool_dir: str = ""

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


_ACTIVE: dict[int, DensitySampler] = {}
"""Running samplers by `id(services)`, so `/api/health` and the SSE health event agree."""

_NOT_STARTED = {"state": "off", "message": "not started in this process"}


def status_for(services: Services) -> dict[str, Any]:
    """The sampler status for these `Services`, or "not started" (tests, demo, other tools)."""
    sampler = _ACTIVE.get(id(services))
    return sampler.status.as_dict() if sampler is not None else dict(_NOT_STARTED)


@dataclass
class DensitySampler:
    services: Services
    config: SamplerConfig = field(default_factory=SamplerConfig.from_env)
    detector_factory: Callable[[Path], Any] = OnnxDetector
    status: SamplerStatus = field(default_factory=SamplerStatus)
    _task: asyncio.Task[None] | None = None
    _detector: Any = None

    @property
    def spool_dir(self) -> Path:
        return self.services.settings.density_spool_dir

    async def setup(self) -> bool:
        cfg = self.config
        self.status.cameras = cfg.cameras
        self.status.interval_s = cfg.interval_s
        self.status.spool_dir = str(self.spool_dir)
        if cfg.mode == "off":
            self._off("switched off (NYC_DASH_DENSITY=off)")
            return False
        if FeedName.DOT_CAMERAS not in self.services.registry:
            self._off("the dot_cameras feed is not registered")
            return False
        path, how = await resolve_model(cfg, self.services.settings.data_dir, self.services.client)
        if path is None:
            self._off(how)
            return False
        try:
            self._detector = await asyncio.to_thread(self.detector_factory, path)
        except ImportError:
            self._off("onnxruntime is not installed in this environment")
            return False
        except Exception as exc:
            self._off(f"could not load {path}: {type(exc).__name__}: {exc}")
            return False
        self.status.model = how
        self.status.state = "running"
        self.status.message = "waiting for the first tick"
        return True

    def _off(self, why: str) -> None:
        self.status.state = "off"
        self.status.message = why
        log.info("density sampler off: %s", why)

    async def tick(self, now: datetime | None = None) -> int:
        """Sample once. Returns the number of rows spooled."""
        env = await self.services.registry[FeedName.DOT_CAMERAS].get()
        if env.status == "error" or not env.records:
            msg = env.error.message if env.error is not None else "no cameras"
            self.status.message = f"camera list unavailable: {msg}"
            return 0
        picked = select_cameras(list(env.records), self.config.cameras)
        rows: list[DensitySample] = []
        ok = failed = 0
        for cam in picked:
            try:
                frame = await self.services.frames.get_frame(cam.id)
            except FeedUnavailable:
                failed += 1
                continue
            data, ts = frame.data, frame.fetched_at
            del frame
            try:
                det = await asyncio.to_thread(self._detector.detect, data)
            except Exception as exc:  # broken JPEG, decoder error
                log.debug("density sampler: %s unreadable: %s", cam.id, exc)
                failed += 1
                continue
            finally:
                del data  # frames are never kept past detection
            ok += 1
            rows.extend(build_samples(cam.id, ts, det))
        if rows:
            await asyncio.to_thread(density_spool.write_part, self.spool_dir, rows)
        today = (now or datetime.now(UTC)).date()
        await asyncio.to_thread(density_spool.compact, self.spool_dir, today)
        await asyncio.to_thread(
            density_spool.prune, self.spool_dir, today, self.config.retention_days
        )
        self.status.ticks += 1
        self.status.last_tick_at = (now or datetime.now(UTC)).isoformat()
        self.status.last_frames_ok = ok
        self.status.last_frames_failed = failed
        self.status.message = f"{ok} of {len(picked)} cameras sampled on the last tick"
        return len(rows)

    async def _run(self) -> None:
        delay = self.config.startup_delay_s
        if delay > 0 and self.config.mode != "off":
            self.status.message = f"waiting {delay:g} s after startup before the first tick"
            await asyncio.sleep(delay)
        if not await self.setup():
            return
        while True:
            started = time.monotonic()
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("density sampler tick failed")
                self.status.message = f"last tick failed: {type(exc).__name__}: {exc}"
            await asyncio.sleep(max(1.0, self.config.interval_s - (time.monotonic() - started)))

    def start(self) -> None:
        if self._task is None:
            _ACTIVE[id(self.services)] = self
            self._task = asyncio.create_task(self._run(), name="nyc-dash-density-sampler")

    async def stop(self) -> None:
        _ACTIVE.pop(id(self.services), None)
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
