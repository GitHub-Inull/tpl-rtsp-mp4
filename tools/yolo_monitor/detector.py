"""Lazy Ultralytics YOLOv8n / YOLOv8n-pose wrappers and parsing helpers.

No ``ultralytics`` or ``torch`` import happens at module import time.  Tests
use fake detector/pose objects; the real wrappers only import Ultralytics when
``detect``/``estimate`` is called.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from .config import ModelSettings, ServiceSettings


@dataclass(frozen=True)
class Detection:
    """One normalised person box."""

    bbox: tuple[float, float, float, float]
    confidence: float = 1.0
    label: str = "person"

    @property
    def area(self) -> float:
        return max(0.0, self.bbox[2] - self.bbox[0]) * max(0.0, self.bbox[3] - self.bbox[1])

    @property
    def center(self) -> tuple[float, float]:
        return ((self.bbox[0] + self.bbox[2]) / 2.0, (self.bbox[1] + self.bbox[3]) / 2.0)


@dataclass(frozen=True)
class PoseObservation:
    """One normalised pose: bbox plus (x, y, score) keypoints."""

    bbox: tuple[float, float, float, float]
    confidence: float
    keypoints: tuple[tuple[float, float, float], ...]


def _finite_number(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    try:
        if hasattr(value, "detach"):
            value = value.detach()
        if hasattr(value, "cpu"):
            value = value.cpu()
        if hasattr(value, "numpy"):
            value = value.numpy()
        result = np.asarray(value).tolist()
    except Exception:
        return []
    if isinstance(result, list):
        return result
    return []


def _norm_box(values: Sequence[Any], width: int, height: int) -> tuple[float, float, float, float] | None:
    if not isinstance(values, Sequence) or len(values) != 4 or width <= 0 or height <= 0:
        return None
    if not all(_finite_number(item) for item in values):
        return None
    x0, y0, x1, y1 = (float(item) for item in values)
    x0 = min(1.0, max(0.0, x0 / width))
    x1 = min(1.0, max(0.0, x1 / width))
    y0 = min(1.0, max(0.0, y0 / height))
    y1 = min(1.0, max(0.0, y1 / height))
    if x1 - x0 <= 1e-6 or y1 - y0 <= 1e-6:
        return None
    return (x0, y0, x1, y1)


def _class_names(names: Any, class_id: int) -> str | None:
    if isinstance(names, Mapping):
        value = names.get(class_id, names.get(str(class_id)))
        return str(value) if value is not None else None
    if isinstance(names, (list, tuple)) and 0 <= class_id < len(names):
        return str(names[class_id])
    return None


def _iter_results(results: Any) -> list[Any]:
    if results is None:
        return []
    if isinstance(results, (list, tuple)):
        return list(results)
    return [results]


def parse_person_detections(
    results: Any,
    width: int,
    height: int,
    *,
    names: Any = None,
) -> list[Detection]:
    """Convert Ultralytics-like results into normalised person detections."""

    detections: list[Detection] = []
    for result in _iter_results(results):
        boxes = getattr(result, "boxes", None)
        if boxes is None:
            continue
        xyxy = _as_list(getattr(boxes, "xyxy", None))
        confs = _as_list(getattr(boxes, "conf", None))
        classes = _as_list(getattr(boxes, "cls", None))
        result_names = getattr(result, "names", None)
        if result_names is None:
            result_names = names
        for index, raw_box in enumerate(xyxy):
            class_id = 0
            if index < len(classes) and _finite_number(classes[index]):
                class_id = int(float(classes[index]))
            label = _class_names(result_names, class_id)
            if label is not None:
                if label.lower() != "person":
                    continue
            elif class_id != 0:
                continue
            box = _norm_box(raw_box, width, height)
            if box is None:
                continue
            confidence = 1.0
            if index < len(confs) and _finite_number(confs[index]):
                confidence = min(1.0, max(0.0, float(confs[index])))
            detections.append(Detection(bbox=box, confidence=confidence, label="person"))
    return detections


def parse_pose_observations(results: Any, width: int, height: int) -> list[PoseObservation]:
    """Convert Ultralytics pose results into normalised pose observations."""

    poses: list[PoseObservation] = []
    for result in _iter_results(results):
        keypoints_obj = getattr(result, "keypoints", None)
        if keypoints_obj is None:
            continue
        xy_all = _as_list(getattr(keypoints_obj, "xy", None))
        conf_all = _as_list(getattr(keypoints_obj, "conf", None))
        boxes = getattr(result, "boxes", None)
        xyxy_all = _as_list(getattr(boxes, "xyxy", None)) if boxes is not None else []
        box_conf_all = _as_list(getattr(boxes, "conf", None)) if boxes is not None else []
        if not xy_all:
            continue
        for index, raw_points in enumerate(xy_all):
            if not isinstance(raw_points, list):
                continue
            raw_scores = conf_all[index] if index < len(conf_all) else []
            points: list[tuple[float, float, float]] = []
            for kp_index, point in enumerate(raw_points[:17]):
                if not isinstance(point, list) or len(point) < 2:
                    continue
                if not (_finite_number(point[0]) and _finite_number(point[1])):
                    continue
                score = 1.0
                if (
                    isinstance(raw_scores, list)
                    and kp_index < len(raw_scores)
                    and _finite_number(raw_scores[kp_index])
                ):
                    score = min(1.0, max(0.0, float(raw_scores[kp_index])))
                points.append(
                    (
                        min(1.0, max(0.0, float(point[0]) / width)),
                        min(1.0, max(0.0, float(point[1]) / height)),
                        score,
                    )
                )
            if not points:
                continue
            box: tuple[float, float, float, float] | None = None
            if index < len(xyxy_all):
                box = _norm_box(xyxy_all[index], width, height)
            if box is None:
                visible = [p for p in points if p[2] >= 0.1]
                if len(visible) < 2:
                    continue
                xs = [p[0] for p in visible]
                ys = [p[1] for p in visible]
                x0, x1 = min(xs), max(xs)
                y0, y1 = min(ys), max(ys)
                if x1 - x0 <= 1e-6 or y1 - y0 <= 1e-6:
                    continue
                box = (x0, y0, x1, y1)
            confidence = 1.0
            if index < len(box_conf_all) and _finite_number(box_conf_all[index]):
                confidence = min(1.0, max(0.0, float(box_conf_all[index])))
            else:
                scores = [p[2] for p in points]
                if scores:
                    confidence = float(sum(scores) / len(scores))
            poses.append(
                PoseObservation(
                    bbox=box,
                    confidence=confidence,
                    keypoints=tuple(points),
                )
            )
    return poses


def _cuda_available() -> bool:
    try:
        import torch  # type: ignore[import-not-found]
    except Exception:
        return False
    try:
        return bool(torch.cuda.is_available())
    except Exception:
        return False


def resolve_device(
    requested: str,
    *,
    cuda_available: Any = None,
) -> tuple[str, bool, str]:
    """Resolve ``auto``/``cpu``/``cuda:N``; fall back to CPU safely.

    Returns ``(device, degraded, note)``.  ``note`` is a short safe status
    string (never includes credentials).
    """

    if not isinstance(requested, str) or requested not in {"auto", "cpu"} and not (
        isinstance(requested, str) and requested.startswith("cuda")
    ):
        requested = "auto"
    check = cuda_available or _cuda_available
    if requested == "cpu":
        return "cpu", False, ""
    if requested == "auto":
        try:
            available = bool(check())
        except Exception:
            available = False
        if available:
            return "cuda:0", False, ""
        return "cpu", False, "CUDA is unavailable; using CPU"
    try:
        available = bool(check())
    except Exception:
        available = False
    if available:
        return requested, False, ""
    return "cpu", True, "CUDA is unavailable; falling back to CPU"


class UltralyticsPersonDetector:
    """Real YOLOv8 person detector.  Imports ultralytics only on first use."""

    def __init__(
        self,
        model_path: str,
        *,
        device: str = "cpu",
        confidence: float = 0.35,
        iou: float = 0.45,
        image_size: int = 640,
    ) -> None:
        self.model_path = str(model_path)
        self.device = str(device)
        self.confidence = float(confidence)
        self.iou = float(iou)
        self.image_size = int(image_size)
        self._model: Any = None

    def _ensure_model(self) -> Any:
        if self._model is None:
            try:
                from ultralytics import YOLO  # type: ignore[import-not-found]
            except Exception as exc:
                raise RuntimeError("ultralytics is not available") from exc
            self._model = YOLO(self.model_path)
        return self._model

    def detect(self, frame: np.ndarray) -> list[Detection]:
        if not isinstance(frame, np.ndarray) or frame.ndim < 2 or frame.size == 0:
            return []
        model = self._ensure_model()
        results = model.predict(
            source=frame,
            device=self.device,
            conf=self.confidence,
            iou=self.iou,
            imgsz=self.image_size,
            classes=[0],
            verbose=False,
        )
        height, width = frame.shape[:2]
        return parse_person_detections(results, width, height)

    def close(self) -> None:
        self._model = None


class UltralyticsPoseEstimator:
    """Real YOLOv8-pose estimator.  Imports ultralytics only on first use."""

    def __init__(
        self,
        model_path: str,
        *,
        device: str = "cpu",
        confidence: float = 0.3,
        iou: float = 0.45,
        image_size: int = 640,
    ) -> None:
        self.model_path = str(model_path)
        self.device = str(device)
        self.confidence = float(confidence)
        self.iou = float(iou)
        self.image_size = int(image_size)
        self._model: Any = None

    def _ensure_model(self) -> Any:
        if self._model is None:
            try:
                from ultralytics import YOLO  # type: ignore[import-not-found]
            except Exception as exc:
                raise RuntimeError("ultralytics is not available") from exc
            self._model = YOLO(self.model_path)
        return self._model

    def estimate(self, frame: np.ndarray) -> list[PoseObservation]:
        if not isinstance(frame, np.ndarray) or frame.ndim < 2 or frame.size == 0:
            return []
        model = self._ensure_model()
        results = model.predict(
            source=frame,
            device=self.device,
            conf=self.confidence,
            iou=self.iou,
            imgsz=self.image_size,
            classes=[0],
            verbose=False,
        )
        height, width = frame.shape[:2]
        return parse_pose_observations(results, width, height)

    def close(self) -> None:
        self._model = None


def build_detectors(
    settings: ServiceSettings,
    *,
    cuda_available: Any = None,
) -> tuple[Any, Any, str, bool, str]:
    """Create lazy detector/pose wrappers and resolve the configured device."""

    models: ModelSettings = settings.models
    device, degraded, note = resolve_device(
        models.device, cuda_available=cuda_available
    )
    detector = UltralyticsPersonDetector(
        models.detector_path,
        device=device,
        confidence=models.confidence,
        iou=models.iou,
        image_size=models.image_size,
    )
    pose = UltralyticsPoseEstimator(
        models.pose_path,
        device=device,
        confidence=models.pose_confidence,
        iou=models.iou,
        image_size=models.image_size,
    )
    return detector, pose, device, degraded, note


__all__ = [
    "Detection",
    "PoseObservation",
    "UltralyticsPersonDetector",
    "UltralyticsPoseEstimator",
    "build_detectors",
    "parse_person_detections",
    "parse_pose_observations",
    "resolve_device",
]
