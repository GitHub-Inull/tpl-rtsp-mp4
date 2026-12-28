"""Shared fakes/helpers for tests/test_yolo_*.py (no real camera, GPU or network)."""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np

from tools.yolo_monitor.calibration_store import CalibrationStore
from tools.yolo_monitor.config import (
    CameraSettings,
    EventSettings,
    ModelSettings,
    ServiceSettings,
    VisionSettings,
    load_config,
)
from tools.yolo_monitor.detector import Detection, PoseObservation
from tools.yolo_monitor.rois import YoloRoiLimits
from tools.yolo_monitor.service import MonitorService

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "tools" / "yolo_monitor" / "config.example.yaml"

BED = [0.1, 0.2, 0.9, 0.9]
PERSON = [0.2, 0.3, 0.8, 0.85]
OTHER = [0.0, 0.0, 0.3, 0.3]
SOFA = [0.4, 0.35, 0.95, 0.9]
# A person region on the sofa past the bed's right edge: BED covers 0 % of it
# and SOFA 100 %.  Legacy fixtures keep using PERSON, which lies on the bed.
SOFA_PERSON = [0.88, 0.40, 0.98, 0.86]
# A person region in the sofa/bed overlap (BED 100 %, SOFA 33 %): the bed is
# the default area and the sofa alone does not reach the 10 % coverage.
OFF_SOFA_PERSON = [0.2, 0.45, 0.5, 0.9]

class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self._mono = float(start)
        self._wall = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    def monotonic(self) -> float:
        return self._mono

    def wall(self) -> datetime:
        return self._wall

    def advance(self, seconds: float) -> None:
        self._mono += float(seconds)
        self._wall += timedelta(seconds=float(seconds))


class FakeDetector:
    def __init__(self, detections: list[Detection] | Callable[[], list[Detection]] | None = None) -> None:
        self.detections = detections if detections is not None else []
        self.calls = 0
        self.error: Exception | None = None

    def detect(self, frame: np.ndarray) -> list[Detection]:
        del frame
        self.calls += 1
        if self.error is not None:
            raise self.error
        if callable(self.detections):
            return list(self.detections())
        return list(self.detections)


class FakePose:
    def __init__(self, poses: list[PoseObservation] | Callable[[], list[PoseObservation]] | None = None) -> None:
        self.poses = poses if poses is not None else []
        self.calls = 0
        self.error: Exception | None = None

    def estimate(self, frame: np.ndarray) -> list[PoseObservation]:
        del frame
        self.calls += 1
        if self.error is not None:
            raise self.error
        if callable(self.poses):
            return list(self.poses())
        return list(self.poses)


class FakeSource:
    def __init__(self, frames: list[np.ndarray] | None = None) -> None:
        self.frames = list(frames or [])
        self.open_calls = 0
        self.read_calls = 0
        self.close_calls = 0
        self.opened = False
        self.lock = threading.Lock()

    def open(self) -> bool:
        with self.lock:
            self.open_calls += 1
            self.opened = True
            return True

    def read(self) -> np.ndarray | None:
        with self.lock:
            self.read_calls += 1
            if not self.opened or not self.frames:
                return None
            if len(self.frames) == 1:
                return self.frames[0]
            return self.frames.pop(0)

    def close(self) -> None:
        with self.lock:
            self.close_calls += 1
            self.opened = False


class FakeCaptionClient:
    def __init__(
        self,
        response: Any = "a person is lying on the bed",
        *,
        error: Exception | None = None,
    ) -> None:
        self.response = response
        self.error = error
        self.calls: list[tuple[str, bytes]] = []
        self.lock = threading.Lock()

    def chat(self, prompt: str, image_jpeg_bytes: bytes) -> str:
        with self.lock:
            self.calls.append((prompt, bytes(image_jpeg_bytes)))
        if self.error is not None:
            raise self.error
        if callable(self.response):
            return self.response()
        return self.response


class FakeNas:
    def __init__(self, result: bool | Callable[[dict[str, Any]], bool] = True, *, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.payloads: list[dict[str, Any]] = []
        self.lock = threading.Lock()

    def post_event(self, payload: dict[str, Any]) -> bool:
        with self.lock:
            self.payloads.append(dict(payload))
        if self.error is not None:
            raise self.error
        if callable(self.result):
            return bool(self.result(payload))
        return bool(self.result)


def make_frame(seed: int = 1, shape: tuple[int, int] = (120, 160)) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.integers(0, 255, (shape[0], shape[1], 3), dtype=np.uint8)


def make_settings(tmp_path: Path, **overrides: Any) -> ServiceSettings:
    base = load_config(EXAMPLE)
    event_overrides = overrides.pop("events", {}) or {}
    camera_overrides = overrides.pop("camera", {}) or {}
    model_overrides = overrides.pop("models", {}) or {}
    vision_overrides = overrides.pop("vision", {}) or {}
    event_kwargs = {
        "bed_motion_confirm_frames": 1,
        "other_person_confirm_frames": 1,
        "end_grace_seconds": 1.0,
        "cooldown_seconds": 5.0,
        "max_duration_seconds": 30.0,
    }
    # Existing service tests exercise the legacy state machine. New activity
    # window tests opt in explicitly, while the deployed config default stays
    # enabled=true.
    event_kwargs.setdefault("activity_window", replace(base.events.activity_window, enabled=False))
    event_kwargs.update(event_overrides)
    camera_kwargs = {"loop_interval_seconds": 0.01}
    camera_kwargs.update(camera_overrides)
    events = replace(base.events, **event_kwargs)
    if "roi_limits" not in overrides:
        overrides["roi_limits"] = YoloRoiLimits()
    return replace(
        base,
        store=str(tmp_path / "data" / "calibration.json"),
        reference_dir=str(tmp_path / "data" / "refs"),
        source="env:YOLO_CAMERA_SOURCE",
        auto_recalibrate=False,
        events=events,
        camera=replace(base.camera, **camera_kwargs),
        models=replace(base.models, **model_overrides),
        vision=replace(base.vision, **vision_overrides),
        **overrides,
    )


def make_store(tmp_path: Path, settings: ServiceSettings, clock: FakeClock | None = None) -> CalibrationStore:
    return CalibrationStore(
        settings.store,
        camera_id=settings.camera_id,
        reference_dir=settings.reference_dir,
        limits=settings.roi_limits,
        now=clock.wall if clock is not None else None,
        initial_auto_recalibrate=settings.auto_recalibrate,
    )


def make_service(
    tmp_path: Path,
    *,
    settings: ServiceSettings | None = None,
    detector: Any = None,
    pose: Any = None,
    store: CalibrationStore | None = None,
    clock: FakeClock | None = None,
    frame_source: Any = None,
    caption_client: Any = None,
    nas_client: Any = None,
    nas_camera_id: str | None = None,
    shift_detector_factory: Any = None,
    clip_sampler: Any = None,
    cuda_available: Any = None,
) -> tuple[MonitorService, FakeClock, CalibrationStore]:
    clock = clock or FakeClock()
    settings = settings or make_settings(tmp_path)
    store = store or make_store(tmp_path, settings, clock)
    detector = detector if detector is not None else FakeDetector([])
    pose = pose if pose is not None else FakePose([])
    service = MonitorService(
        settings,
        store,
        detector,
        pose,
        frame_source=frame_source,
        caption_client=caption_client,
        nas_client=nas_client,
        nas_camera_id=nas_camera_id,
        shift_detector_factory=shift_detector_factory,
        clip_sampler=clip_sampler,
        auto_start=False,
        monotonic=clock.monotonic,
        wall_time=clock.wall,
        cuda_available=cuda_available or (lambda: False),
    )
    return service, clock, store


def detection(bbox: list[float] | tuple[float, ...], confidence: float = 0.9) -> Detection:
    return Detection(bbox=tuple(float(v) for v in bbox), confidence=float(confidence))


def pose(bbox: list[float] | tuple[float, ...], keypoints: list[tuple[float, float, float]], confidence: float = 0.9) -> PoseObservation:
    return PoseObservation(
        bbox=tuple(float(v) for v in bbox),
        confidence=float(confidence),
        keypoints=tuple((float(x), float(y), float(s)) for x, y, s in keypoints),
    )


def shifted(bbox: list[float], dx: float = 0.0, dy: float = 0.0) -> list[float]:
    return [bbox[0] + dx, bbox[1] + dy, bbox[2] + dx, bbox[3] + dy]


def lease_current(service: MonitorService, seconds: float = 30.0) -> str:
    """Create a short lease for the current source frame and return its id."""

    jpeg, frame_id = service.get_preview_with_frame("current", lease_seconds=seconds)
    assert jpeg[:2] == b"\xff\xd8"
    assert isinstance(frame_id, str)
    return frame_id


def calibrate(service: MonitorService, clock: FakeClock, frame: np.ndarray, other=None, actor: str = "web"):
    """Capture a fresh frame, lease it, then apply manual calibration."""

    del clock
    service.process_frame(frame)
    return service.apply_manual(
        BED, PERSON, other, actor=actor, frame_id=lease_current(service)
    )


def keypoints(offset: float = 0.0) -> list[tuple[float, float, float]]:
    return [
        (0.30 + offset, 0.40, 0.9),
        (0.45 + offset, 0.45, 0.9),
        (0.55 + offset, 0.55, 0.9),
        (0.60 + offset, 0.65, 0.9),
    ]
