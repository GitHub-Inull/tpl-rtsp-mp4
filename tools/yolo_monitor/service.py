"""Core YOLO monitoring service: calibration, detection events and captioning.

Capture/detection stays responsive: event caption/NAS work and automatic Vision
proposals run on bounded worker queues, never on the camera thread.  Snapshot
proposals are bound to a proposal id, reference frame, base version and the
auto-switch generation; only explicit confirm/manual actions change current.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import queue
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

import cv2
import numpy as np

from tools.camera_watch.api_client import ApiConfigError, MissingApiKeyError

from .calibration_store import (
    CalibrationStore,
    PendingMissingError,
    PendingStaleError,
    ProposalConflictError,
    ProposalMismatchError,
    ProposalStaleError,
    ReferenceError,
    StoreError,
    iso_utc_ms,
    utc_now,
    validate_actor,
)
from .clip import (
    ClipError,
    ClipTooLargeError,
    extract_clip_jpeg_frames,
)
from .config import ServiceSettings
from .detector import Detection, PoseObservation, resolve_device
from .errors import (
    ConflictError,
    GoneError,
    PayloadTooLargeError,
    StorageError,
    UnavailableError,
    UpstreamError,
    ValidationError,
)
from .nas import NasEventClient
from .rois import (
    RoiValidationError,
    center_inside,
    effective_area_from_rois,
    overlap_fraction,
    validate_calibration_rois,
)
from .vision import (
    CAPTION_PROMPT_VERSION,
    CLIP_CAPTION_PROMPT,
    ProposalParseError,
    build_proposal_prompt,
    clip_caption_prompt,
    encode_grid_frame,
    event_caption_prompt,
    parse_proposal_response,
)

LOGGER = logging.getLogger("yolo_monitor.service")
KEYPOINT_MIN_SCORE = 0.3
POSE_MATCH_IOU = 0.2
LEASE_EPOCH_BYTES = 12
LEASE_ID_PATTERN = re.compile(r"^lease:([0-9a-f]{24}):([1-9][0-9]{0,8})$")
FRAME_ID_PATTERN = re.compile(r"^lease:([0-9a-f]{24}):frame:([1-9][0-9]{0,11})$")


def _new_lease_epoch() -> str:
    """Per-process random lease epoch; prevents cross-restart ID reuse."""

    return secrets.token_hex(LEASE_EPOCH_BYTES)


@dataclass
class _ActiveEvent:
    external_id: str
    start_mono: float
    start_wall: datetime
    last_active_mono: float
    last_active_wall: datetime
    types: set[str] = field(default_factory=set)
    peak_jpeg: bytes | None = None
    peak_score: float = -1.0
    person_count: int = 0
    confidence: float = 0.0
    last_activity_wall: datetime | None = None
    last_strong_wall: datetime | None = None
    last_weak_wall: datetime | None = None
    formal: bool = False
    evidence_seconds: float = 0.0
    threshold_seconds: float = 0.0


@dataclass
class _Evidence:
    start_mono: float
    last_mono: float

    def span(self, now: float, max_gap: float) -> float:
        gap = max(0.0, now - self.last_mono)
        if gap > max_gap:
            return 0.0
        return max(0.0, self.last_mono + gap - self.start_mono)


@dataclass
class _EventEmission:
    external_id: str
    start_wall: datetime
    end_wall: datetime
    types: list[str]
    person_count: int
    confidence: float
    peak_jpeg: bytes | None
    duration_ms: int = 0
    last_activity_wall: datetime | None = None
    last_strong_wall: datetime | None = None
    last_weak_wall: datetime | None = None
    frames: int = 1
    timezone: str = "Asia/Shanghai"
    formal: bool = True
    evidence_seconds: float = 0.0
    threshold_seconds: float = 0.0


@dataclass
class _AutoRequest:
    frame: np.ndarray
    frame_id: int | None
    base_version: int
    auto_generation: int
    capture_generation: int
    created_wall: datetime
    sequence: int = 0


@dataclass
class _FrameLease:
    lease_id: str
    frame: np.ndarray
    source_frame_id: str
    expires_mono: float
    created_mono: float
    capture_generation: int


@dataclass
class _GoneLease:
    expires_mono: float


def _iso_or_none(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return iso_utc_ms(value.astimezone(timezone.utc))


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _encode_jpeg(frame: np.ndarray, quality: int = 88) -> bytes | None:
    try:
        ok, encoded = cv2.imencode(
            ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
        )
        if ok:
            return encoded.tobytes()
    except Exception:
        pass
    return None


def _encode_peak_jpeg(frame: np.ndarray, max_bytes: int) -> bytes | None:
    """Return a JPEG no larger than the NAS thumbnail limit (or None)."""

    if not isinstance(frame, np.ndarray) or frame.size == 0:
        return None
    max_bytes = int(max_bytes)
    if max_bytes <= 0:
        return None
    attempts: list[tuple[int | None, int]] = [
        (None, 80),
        (1920, 75),
        (1280, 72),
        (960, 70),
        (640, 65),
        (480, 60),
        (320, 55),
    ]
    original = frame
    for max_side, quality in attempts:
        candidate = original
        if max_side is not None:
            height, width = original.shape[:2]
            longest = max(height, width)
            if longest > max_side:
                scale = max_side / float(longest)
                candidate = cv2.resize(
                    original,
                    (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
                    interpolation=cv2.INTER_AREA,
                )
        encoded = _encode_jpeg(candidate, quality)
        if encoded is not None and len(encoded) <= max_bytes:
            return encoded
    return None


def _valid_bbox(value: Any) -> tuple[float, float, float, float] | None:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    if not all(_finite(item) for item in value):
        return None
    x0, y0, x1, y1 = (min(1.0, max(0.0, float(item))) for item in value)
    if x1 - x0 <= 1e-6 or y1 - y0 <= 1e-6:
        return None
    return (x0, y0, x1, y1)


def _box_iou(left: tuple[float, float, float, float], right: tuple[float, float, float, float]) -> float:
    ix0 = max(left[0], right[0])
    iy0 = max(left[1], right[1])
    ix1 = min(left[2], right[2])
    iy1 = min(left[3], right[3])
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    intersection = iw * ih
    if intersection <= 0.0:
        return 0.0
    left_area = max(0.0, left[2] - left[0]) * max(0.0, left[3] - left[1])
    right_area = max(0.0, right[2] - right[0]) * max(0.0, right[3] - right[1])
    union = left_area + right_area - intersection
    return float(intersection / union) if union > 0 else 0.0


def _normalise_detections(raw: Any, duplicate_iou: float) -> list[Detection]:
    items: list[Detection] = []
    if isinstance(raw, (Detection,)) or not isinstance(raw, (list, tuple)):
        raw = [] if raw is None else [raw]
    for item in raw:
        if not isinstance(item, Detection) or item.label != "person":
            continue
        bbox = _valid_bbox(item.bbox)
        if bbox is None or not _finite(item.confidence):
            continue
        items.append(
            Detection(
                bbox=bbox,
                confidence=min(1.0, max(0.0, float(item.confidence))),
                label="person",
            )
        )
    items.sort(key=lambda item: item.confidence, reverse=True)
    kept: list[Detection] = []
    for item in items:
        if any(_box_iou(item.bbox, existing.bbox) > float(duplicate_iou) for existing in kept):
            continue
        kept.append(item)
    return kept


def _normalise_poses(raw: Any) -> list[PoseObservation]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
    poses: list[PoseObservation] = []
    for item in raw:
        if not isinstance(item, PoseObservation):
            continue
        bbox = _valid_bbox(item.bbox)
        if bbox is None or not _finite(item.confidence):
            continue
        points: list[tuple[float, float, float]] = []
        for point in item.keypoints or ():
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                continue
            if not (_finite(point[0]) and _finite(point[1])):
                continue
            score = float(point[2]) if len(point) > 2 and _finite(point[2]) else 1.0
            points.append(
                (
                    min(1.0, max(0.0, float(point[0]))),
                    min(1.0, max(0.0, float(point[1]))),
                    min(1.0, max(0.0, score)),
                )
            )
        if not points:
            continue
        poses.append(
            PoseObservation(
                bbox=bbox,
                confidence=min(1.0, max(0.0, float(item.confidence))),
                keypoints=tuple(points),
            )
        )
    return poses


def _frame_diff(
    previous: np.ndarray | None,
    current: np.ndarray,
    roi: tuple[float, float, float, float],
) -> float:
    if previous is None or not isinstance(previous, np.ndarray) or previous.shape[:2] != current.shape[:2]:
        return 0.0
    height, width = current.shape[:2]
    x0 = max(0, int(math.floor(roi[0] * width)))
    y0 = max(0, int(math.floor(roi[1] * height)))
    x1 = min(width, int(math.ceil(roi[2] * width)))
    y1 = min(height, int(math.ceil(roi[3] * height)))
    if x1 - x0 < 2 or y1 - y0 < 2:
        return 0.0
    try:
        prev_crop = previous[y0:y1, x0:x1]
        cur_crop = current[y0:y1, x0:x1]
        prev_gray = cv2.cvtColor(prev_crop, cv2.COLOR_BGR2GRAY) if prev_crop.ndim == 3 else prev_crop
        cur_gray = cv2.cvtColor(cur_crop, cv2.COLOR_BGR2GRAY) if cur_crop.ndim == 3 else cur_crop
        prev_small = cv2.resize(prev_gray, (64, 64), interpolation=cv2.INTER_AREA)
        cur_small = cv2.resize(cur_gray, (64, 64), interpolation=cv2.INTER_AREA)
        diff = np.abs(prev_small.astype(np.int16) - cur_small.astype(np.int16))
        return float(diff.mean() / 255.0)
    except Exception:
        return 0.0


def _sharpness(frame: np.ndarray) -> float:
    try:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
        height, width = gray.shape[:2]
        scale = 256.0 / max(height, width, 1)
        if scale < 1.0:
            gray = cv2.resize(
                gray,
                (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
                interpolation=cv2.INTER_AREA,
            )
        variance = float(cv2.Laplacian(gray.astype(np.float32), cv2.CV_32F).var())
        return min(1.0, max(0.0, variance / 100.0))
    except Exception:
        return 0.0


def _keypoint_motion_score(
    previous: tuple[tuple[float, float, float], ...],
    current: tuple[tuple[float, float, float], ...],
    threshold: float,
    min_visible: int,
) -> float | None:
    count = min(len(previous), len(current))
    distances: list[float] = []
    for index in range(count):
        px, py, ps = previous[index]
        cx, cy, cs = current[index]
        if ps < KEYPOINT_MIN_SCORE or cs < KEYPOINT_MIN_SCORE:
            continue
        distances.append(math.hypot(cx - px, cy - py))
    if len(distances) < int(min_visible):
        return None
    return (sum(distances) / len(distances)) / float(threshold)


def default_shift_detector_factory(reference: np.ndarray) -> Callable[[np.ndarray], bool]:
    """Reuse the audited camera-watch motion assessment for displacement."""

    def detect(frame: np.ndarray) -> bool:
        try:
            from tools.camera_watch.camera_watch import assess_motion
            from tools.camera_watch.models import MotionThresholds
        except Exception:
            return False
        try:
            result = assess_motion(reference, frame, MotionThresholds())
            return bool(result.reliable and result.classification in {"suspect", "large"})
        except Exception:
            return False

    return detect


class MonitorService:
    """Stateful monitor with one background camera loop and calibration store."""

    def __init__(
        self,
        settings: ServiceSettings,
        store: CalibrationStore,
        detector: Any,
        pose: Any,
        *,
        frame_source: Any = None,
        caption_client: Any = None,
        nas_client: Any = None,
        nas_camera_id: str | None = None,
        shift_detector_factory: Callable[[np.ndarray], Callable[[np.ndarray], bool]] | None = None,
        clip_sampler: Callable[[bytes, int | None, int | None, int], list[bytes]] | None = None,
        auto_start: bool = False,
        monotonic: Callable[[], float] | None = None,
        wall_time: Callable[[], datetime] | None = None,
        cuda_available: Callable[[], bool] | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self._detector = detector
        self._pose = pose
        self._frame_source = frame_source
        self._caption_client = caption_client
        self._nas_client = nas_client
        self._nas_camera_id = nas_camera_id
        self.auto_start = bool(auto_start)
        self._monotonic = monotonic or time.monotonic
        self._wall_time = wall_time or utc_now
        self._shift_factory = shift_detector_factory or default_shift_detector_factory
        if clip_sampler is None:
            max_bytes = settings.vision.max_clip_bytes
            self._clip_sampler = lambda data, start, end, frames: extract_clip_jpeg_frames(
                data, start, end, max_frames=frames, max_bytes=max_bytes
            )
        else:
            self._clip_sampler = clip_sampler

        self.device, self.device_degraded, self.device_note = resolve_device(
            settings.models.device, cuda_available=cuda_available
        )

        self._lock = threading.RLock()
        self._workers_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._events_flush_ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._event_worker: threading.Thread | None = None
        self._auto_worker: threading.Thread | None = None
        self._running = True
        self._frame_source_open = False
        self._camera_connected = False
        self._latest_frame: np.ndarray | None = None
        self._latest_frame_id: str | None = None
        self._latest_frame_mono: float | None = None
        self._latest_frame_generation: int | None = None
        self._latest_frame_wall: datetime | None = None
        self._frame_id = 0
        self._lease_epoch = _new_lease_epoch()
        self._latest_detections: list[Detection] = []
        self._latest_poses: list[PoseObservation] = []
        self._last_frame_at: datetime | None = None
        self._last_error: str | None = None
        # Last real evidence timestamp; survives _drop_all_evidence_locked so a
        # stream gap/stop can settle at the last evidence after the episode
        # already finalized on max_duration.
        self._last_full_evidence_mono: float | None = None
        self._last_full_evidence_wall: datetime | None = None

        self._prev_main_bbox: tuple[float, float, float, float] | None = None
        self._prev_pose_keypoints: tuple[tuple[float, float, float], ...] | None = None
        self._prev_frame: np.ndarray | None = None
        self._main_track_bbox: tuple[float, float, float, float] | None = None
        self._main_track_last_seen_mono: float | None = None
        self._main_track_inside: bool = False
        self._main_leave_streak: int = 0
        self._main_inside_streak: int = 0
        self._main_leave_confirmed: bool = False
        self._motion_streak = 0
        self._other_streak = 0
        self._weak_motion_streak = 0
        self._active_event: _ActiveEvent | None = None
        self._evidence: dict[str, _Evidence] = {}
        self._candidate_person_count = 0
        self._candidate_confidence = 0.0
        self._candidate_peak_jpeg: bytes | None = None
        self._candidate_peak_score: float = -1.0
        self._candidate_last_mono: float | None = None
        self._candidate_last_wall: datetime | None = None
        self._previous_trigger_frame = False
        self._cooldown_until = 0.0
        self._strict_evidence_broken = False

        self._shift_detector: Callable[[np.ndarray], bool] | None = None
        self._shift_reference_version: int | None = None
        self._camera_shifted = False
        self._auto_cooldown_until = 0.0
        self._auto_request_seq = 0
        self._auto_in_flight = False
        self._auto_requests: queue.Queue[_AutoRequest] = queue.Queue(maxsize=1)
        self._capture_generation = 0
        # Bounded, short-lived source-frame leases for manual ROI drawing.
        # Every lease gets its own id, even when two lease the same source frame.
        self._frame_leases: dict[str, _FrameLease] = {}
        self._lease_sequence = 0
        self._gone_leases: dict[str, _GoneLease] = {}
        self._preview_cache: dict[Any, tuple[bytes, int | None, float | None]] = {}

        self._events: queue.Queue[_EventEmission] = queue.Queue(
            maxsize=int(settings.events.event_queue_maxsize)
        )
        self._event_worker_busy = False
        self._metrics = {
            name: 0
            for name in (
                "events_queued",
                "events_posted",
                "short_alerts",
                "events_failed",
                "events_dropped",
                "events_dropped_nas_unconfigured",
                "events_dropped_queue_full",
                "caption_calls",
                "caption_failures",
                "auto_api_calls",
                "auto_api_failures",
                "auto_proposals_generated",
                "auto_proposals_rejected",
                "auto_proposals_skipped",
                "leases_created",
                "leases_expired",
                "leases_evicted",
                "leases_consumed",
                "inference_skips",
                "pose_skips",
                "sharpness_skips",
            )
        }
        self._last_inference_warning = 0.0
        self._last_pose_warning = 0.0
        self._last_frame_warning = 0.0
        self._preview_cache_calibration: int | None = None

        if self._nas_camera_id and self._nas_camera_id != settings.event_camera_id:
            LOGGER.warning(
                "event_camera_id %s does not match configured NAS camera_id %s",
                settings.event_camera_id,
                self._nas_camera_id,
            )

        try:
            self._refresh_shift_reference_locked(None)
        except StoreError:
            self._last_error = "calibration store unavailable"
        if self.device_degraded:
            LOGGER.warning("CUDA requested but unavailable; using CPU")

    # --------------------------------------------------------------- properties
    @property
    def caption_configured(self) -> bool:
        return self._caption_client is not None

    @property
    def nas_event_posting(self) -> bool:
        return self._nas_client is not None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    def _bump(self, name: str, amount: int = 1) -> None:
        with self._lock:
            self._metrics[name] = int(self._metrics.get(name, 0)) + int(amount)

    def _set_error(self, message: str) -> None:
        with self._lock:
            self._last_error = message

    def _event_cooldown_seconds(self) -> float:
        cfg = self.settings.events
        return (
            float(cfg.activity_window.cooldown_seconds)
            if cfg.activity_window.enabled
            else float(cfg.cooldown_seconds)
        )

    def _window_grace_seconds(self) -> float:
        cfg = self.settings.events
        return (
            float(cfg.activity_window.end_grace_seconds)
            if cfg.activity_window.enabled
            else float(cfg.end_grace_seconds)
        )

    def _window_max_duration_seconds(self) -> float:
        cfg = self.settings.events
        return (
            float(cfg.activity_window.max_duration_seconds)
            if cfg.activity_window.enabled
            else float(cfg.max_duration_seconds)
        )

    def _activity_window_enabled(self) -> bool:
        return bool(self.settings.events.activity_window.enabled)

    def _evidence_threshold_seconds(self) -> float:
        window = self.settings.events.activity_window
        return max(
            float(window.min_observed_seconds),
            float(window.min_event_duration_ms) / 1000.0,
        )

    def _evidence_span_locked(self, kind: str, now: float) -> float:
        window = self.settings.events.activity_window
        evidence = self._evidence.get(kind)
        if evidence is None:
            return 0.0
        return evidence.span(now, float(window.max_evidence_gap_seconds))

    def _record_evidence_locked(
        self, kind: str, now: float, wall: datetime
    ) -> _Evidence:
        """Accumulate one type's real evidence without counting silence.

        A frame gap (including process pause) is never evidence: a gap larger
        than ``max_evidence_gap_seconds`` starts a new span (and the old span
        does not carry over).  A shorter gap is treated as an ordinary frame
        interval for the same continuous evidence span.
        """

        window = self.settings.events.activity_window
        evidence = self._evidence.get(kind)
        if evidence is not None:
            gap = max(0.0, now - evidence.last_mono)
            if gap > float(window.max_evidence_gap_seconds):
                del self._evidence[kind]
                evidence = None
        if evidence is None:
            evidence = _Evidence(start_mono=now, last_mono=now)
        else:
            evidence.last_mono = now
        self._evidence[kind] = evidence
        return evidence

    def _drop_evidence_locked(self, kind: str) -> None:
        self._evidence.pop(kind, None)

    def _boundary_wall_locked(self, event: _ActiveEvent) -> datetime:
        """Wall time of the last evidence strictly inside the max window.

        The strict max boundary is enforced on the monotonic clock.  When a
        sample after the boundary would otherwise publish its own wall time
        (and push the event past ``max_duration_seconds``), the end wall is
        derived from the event start wall plus the clamped monotonic offset,
        so published ``start``/``end`` never exceed ``max_duration_seconds``.
        """

        max_duration = float(self.settings.events.activity_window.max_duration_seconds)
        offset = min(
            max(0.0, event.last_active_mono - event.start_mono),
            max_duration,
        )
        return event.start_wall + timedelta(seconds=offset)

    def _drop_all_evidence_locked(self) -> None:
        self._evidence.clear()
        self._strict_evidence_broken = False
        self._candidate_person_count = 0
        self._candidate_confidence = 0.0
        self._candidate_peak_jpeg = None
        self._candidate_peak_score = -1.0
        self._candidate_last_mono = None
        self._candidate_last_wall = None

    def _last_evidence_mono_locked(self) -> float | None:
        return self._last_full_evidence_mono

    def _last_evidence_wall_locked(self) -> datetime | None:
        return self._last_full_evidence_wall

    def _evidence_reached_threshold_locked(self, now: float) -> bool:
        threshold = self._evidence_threshold_seconds()
        return any(
            self._evidence_span_locked(kind, now) >= threshold
            for kind in self._evidence
        )

    def _previous_evidence_all_expired_locked(self, now: float, max_gap: float) -> bool:
        """True when every previously active evidence type has expired.

        Evidence continuity is per type.  A cross-type change is not a break
        while the previous type is still fresh (a staggered type may take
        over).  The episode is broken only when no evidence has arrived for
        longer than ``max_gap`` for all previously active types, e.g. a frame
        gap with no frames in between.
        """

        if not self._evidence:
            return False
        return all(
            now - item.last_mono > max_gap for item in self._evidence.values()
        )

    def _warn_rate_limited(self, kind: str, message: str, *args: Any) -> None:
        """Keep failure logs usable without one line per camera frame."""
        now = self._monotonic()
        with self._lock:
            attr = {
                "detector": "_last_inference_warning",
                "pose": "_last_pose_warning",
                "frame": "_last_frame_warning",
            }.get(kind, "_last_inference_warning")
            last = float(getattr(self, attr, 0.0))
            if now - last < 10.0:
                return
            setattr(self, attr, now)
        LOGGER.warning(message, *args)

    # ------------------------------------------------------------ frame leases
    def _purge_leases_locked(self, now: float, *, keep_gone: bool = True) -> None:
        expired = [
            lease_id
            for lease_id, lease in self._frame_leases.items()
            if lease.expires_mono <= now
        ]
        for lease_id in expired:
            lease = self._frame_leases.pop(lease_id, None)
            if lease is not None and keep_gone:
                self._gone_leases[lease_id] = _GoneLease(
                    expires_mono=lease.expires_mono
                )
            self._metrics["leases_expired"] = int(self._metrics.get("leases_expired", 0)) + 1
        stale_gone = [
            lease_id
            for lease_id, gone in self._gone_leases.items()
            if gone.expires_mono < now
        ]
        for lease_id in stale_gone:
            self._gone_leases.pop(lease_id, None)
        max_count = max(1, int(self.settings.camera.frame_lease_max_count))
        while len(self._gone_leases) > max_count:
            oldest = next(iter(self._gone_leases))
            self._gone_leases.pop(oldest, None)

    def _create_lease_locked(
        self,
        frame: np.ndarray,
        source_frame_id: str,
        generation: int,
        ttl: float,
        now: float,
    ) -> _FrameLease:
        self._purge_leases_locked(now, keep_gone=False)
        max_count = max(1, int(self.settings.camera.frame_lease_max_count))
        while len(self._frame_leases) >= max_count:
            oldest = next(iter(self._frame_leases))
            self._frame_leases.pop(oldest, None)
            self._metrics["leases_evicted"] = int(self._metrics.get("leases_evicted", 0)) + 1
        self._lease_sequence += 1
        lease = _FrameLease(
            lease_id=f"lease:{self._lease_epoch}:{self._lease_sequence}",
            frame=frame,
            source_frame_id=str(source_frame_id),
            expires_mono=now + float(ttl),
            created_mono=now,
            capture_generation=generation,
        )
        self._frame_leases[lease.lease_id] = lease
        self._metrics["leases_created"] = int(self._metrics.get("leases_created", 0)) + 1
        return lease

    def _clear_leases_locked(self) -> None:
        self._frame_leases.clear()
        self._gone_leases.clear()
        self._preview_cache.clear()

    # --------------------------------------------------------------- workers
    def _ensure_workers(self) -> None:
        self._start_event_worker()
        self._start_auto_worker()

    def _start_event_worker(self, *, force: bool = False) -> threading.Thread | None:
        with self._workers_lock:
            existing = self._event_worker
            if existing is not None and existing.is_alive():
                return existing
            if self._stop_event.is_set() and not force:
                return None
            worker = threading.Thread(
                target=self._event_worker_loop,
                name="yolo-monitor-events",
                daemon=True,
            )
            self._event_worker = worker
            worker.start()
            return worker

    def _start_auto_worker(self, *, force: bool = False) -> threading.Thread | None:
        with self._workers_lock:
            existing = self._auto_worker
            if existing is not None and existing.is_alive():
                return existing
            if self._stop_event.is_set() and not force:
                return None
            worker = threading.Thread(
                target=self._auto_worker_loop,
                name="yolo-monitor-auto",
                daemon=True,
            )
            self._auto_worker = worker
            worker.start()
            return worker

    def _event_worker_loop(self) -> None:
        while True:
            try:
                emission = self._events.get(timeout=0.05)
            except queue.Empty:
                if (
                    self._stop_event.is_set()
                    and self._events_flush_ready.is_set()
                    and self._events.empty()
                ):
                    return
                continue
            with self._lock:
                self._event_worker_busy = True
            try:
                self._process_emission(emission)
            except Exception as exc:  # pragma: no cover - defensive
                self._bump("events_failed")
                LOGGER.warning("event worker failed (%s)", type(exc).__name__)
                self._set_error("event processing failed")
            finally:
                with self._lock:
                    self._event_worker_busy = False
                self._events.task_done()

    def _auto_worker_loop(self) -> None:
        while True:
            if self._stop_event.is_set() and self._auto_requests.empty():
                return
            try:
                request = self._auto_requests.get(timeout=0.05)
            except queue.Empty:
                continue
            with self._lock:
                self._auto_in_flight = True
            try:
                if not self._stop_event.is_set():
                    self._process_auto_request(request)
            except Exception as exc:  # pragma: no cover - defensive
                self._bump("auto_api_failures")
                LOGGER.warning("auto proposal worker failed (%s)", type(exc).__name__)
                self._set_error("auto recalibration failed")
            finally:
                with self._lock:
                    self._auto_in_flight = False
                self._auto_requests.task_done()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Wait until queued events and automatic requests have been processed."""

        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            with self._lock:
                busy = self._event_worker_busy or self._auto_in_flight
            if (
                self._events.unfinished_tasks == 0
                and self._auto_requests.unfinished_tasks == 0
                and not busy
            ):
                return True
            time.sleep(0.01)
        return False

    # ------------------------------------------------------------- background
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._events_flush_ready.clear()
            self._running = True
        self._ensure_workers()
        with self._workers_lock:
            worker = threading.Thread(
                target=self._run, name="yolo-monitor-capture", daemon=True
            )
            self._thread = worker
            worker.start()

    def stop(self, timeout: float | None = None) -> None:
        if timeout is None:
            timeout = max(
                2.0,
                float(self.settings.camera.read_timeout_ms) / 1000.0 + 1.0,
            )
        self._stop_event.set()
        with self._lock:
            self._clear_leases_locked()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=float(timeout))
        # Settle an active event using its last confirmed evidence.
        with self._lock:
            emissions: list[_EventEmission] = []
            active = self._active_event
            if active is not None:
                emissions.append(
                    self._finalize(active, active.last_active_mono, active.last_active_wall)
                )
                self._active_event = None
                self._cooldown_until = active.last_active_mono + float(
                    self._event_cooldown_seconds()
                )
            if self._activity_window_enabled():
                self._settle_strict_episode_locked(
                    emissions,
                    end_mono=(
                        self._active_event.last_active_mono
                        if self._active_event is not None
                        else (
                            self._last_evidence_mono_locked()
                            or (active.last_active_mono if active is not None else self._monotonic())
                        )
                    ),
                )
                self._drop_all_evidence_locked()
        for emission in emissions:
            self._queue_emission(emission, allow_without_worker=True)
        self._events_flush_ready.set()
        if not self._events.empty():
            self._start_event_worker(force=True)
        worker = self._event_worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(float(self.settings.events.shutdown_flush_seconds))
        auto_worker = self._auto_worker
        if auto_worker is not None and auto_worker is not threading.current_thread():
            auto_worker.join(min(float(timeout), 2.0))
        source = self._frame_source
        if source is not None:
            try:
                source.close()
            except Exception:
                pass
        with self._lock:
            self._thread = None
            self._running = False
            self._frame_source_open = False
            self._camera_connected = False

    def _run(self) -> None:
        source = self._frame_source
        failures = 0
        reconnect = max(0.05, float(self.settings.camera.reconnect_seconds))
        interval = max(0.0, float(self.settings.camera.loop_interval_seconds))
        try:
            while not self._stop_event.is_set():
                if source is None:
                    self._set_camera_connected(False)
                    self.process_frame_gap()
                    self._stop_event.wait(reconnect)
                    continue
                with self._lock:
                    is_open = self._frame_source_open
                if not is_open:
                    try:
                        opened = source.open()
                    except Exception:
                        opened = False
                    if opened is False:
                        self._set_camera_connected(False)
                        self._set_error("camera connection failed")
                        self.process_frame_gap()
                        self._stop_event.wait(reconnect)
                        continue
                    with self._lock:
                        self._frame_source_open = True
                    failures = 0
                try:
                    frame = source.read()
                except Exception:
                    frame = None
                if not isinstance(frame, np.ndarray) or frame.size == 0:
                    failures += 1
                    self._set_camera_connected(False)
                    self.process_frame_gap()
                    if failures >= int(self.settings.camera.read_failures_before_reconnect):
                        try:
                            source.close()
                        except Exception:
                            pass
                        with self._lock:
                            self._frame_source_open = False
                        failures = 0
                        self._set_error("camera stream disconnected; reconnecting")
                        self._stop_event.wait(reconnect)
                    else:
                        self._stop_event.wait(max(0.05, interval))
                    continue
                failures = 0
                try:
                    self.process_frame(frame)
                except Exception as exc:
                    self._set_error("frame processing failed")
                    self._warn_rate_limited("frame", "frame processing failed (%s)", type(exc).__name__)
                self._stop_event.wait(interval)
        finally:
            try:
                if source is not None:
                    source.close()
            except Exception:
                pass
            with self._lock:
                self._frame_source_open = False
                self._camera_connected = False

    def _set_camera_connected(self, connected: bool) -> None:
        with self._lock:
            self._camera_connected = bool(connected)

    # ------------------------------------------------------------- frame input
    def process_frame(
        self,
        frame: np.ndarray,
        now: float | None = None,
        wall: datetime | None = None,
    ) -> None:
        """Detect, update event state and queue completed events."""

        if not isinstance(frame, np.ndarray) or frame.ndim < 2 or frame.size == 0:
            raise ValueError("frame is invalid")
        if frame.ndim == 2:
            frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
        if frame.shape[0] < 2 or frame.shape[1] < 2:
            raise ValueError("frame is invalid")
        current_mono = self._monotonic() if now is None else float(now)
        current_wall = self._wall_time() if wall is None else wall
        if current_wall.tzinfo is None:
            current_wall = current_wall.replace(tzinfo=timezone.utc)
        else:
            current_wall = current_wall.astimezone(timezone.utc)

        detection_error: str | None = None
        try:
            raw_detections = self._detector.detect(frame)
        except Exception as exc:
            raw_detections = []
            detection_error = "detector failed"
            self._warn_rate_limited("detector", "detector failed (%s)", type(exc).__name__)
        detections = _normalise_detections(
            raw_detections, self.settings.events.duplicate_iou
        )
        # Pose is only useful when there is a person detection and a
        # calibrated main-person/effective area. Running the full-frame pose
        # model on empty scenes was pure fixed cost; frame-diff fallback remains
        # available when no pose is produced.
        pose_area_present = True
        if detections:
            try:
                pose_snapshot = self.store.snapshot()
                pose_area_present = pose_snapshot.get("current") is not None
            except StoreError:
                pose_area_present = True
        can_pose = bool(detections) and pose_area_present and self._pose is not None
        if can_pose:
            try:
                raw_poses = self._pose.estimate(frame)
            except Exception as exc:
                raw_poses = []
                detection_error = detection_error or "pose estimator failed"
                self._warn_rate_limited("pose", "pose estimator failed (%s)", type(exc).__name__)
        else:
            raw_poses = []
            with self._lock:
                self._bump("pose_skips")
        poses = _normalise_poses(raw_poses)

        emissions: list[_EventEmission] = []
        auto_request: _AutoRequest | None = None
        with self._lock:
            self._purge_leases_locked(current_mono)
            self._frame_id += 1
            self._latest_frame = frame.copy()
            self._latest_frame_id = f"lease:{self._lease_epoch}:frame:{self._frame_id}"
            self._latest_frame_generation = self._capture_generation
            self._latest_frame_mono = current_mono
            self._latest_frame_wall = current_wall
            self._latest_detections = list(detections)
            self._latest_poses = list(poses)
            self._last_frame_at = current_wall
            self._camera_connected = True
            if detection_error:
                self._last_error = detection_error
            try:
                snapshot = self.store.snapshot()
            except StoreError:
                snapshot = None
                self._last_error = "calibration store unavailable"
            if snapshot is None:
                self._reset_tracking_locked()
            else:
                emissions, auto_request = self._process_detection_locked(
                    frame, snapshot, detections, poses, current_mono, current_wall
                )

        for emission in emissions:
            self._queue_emission(emission)
        if auto_request is not None:
            self._queue_auto_request(auto_request)

    def process_frame_gap(
        self,
        now: float | None = None,
        wall: datetime | None = None,
    ) -> None:
        """Handle a missing frame: settle events and reset stale tracking."""

        current_mono = self._monotonic() if now is None else float(now)
        current_wall = self._wall_time() if wall is None else wall
        del current_wall
        emissions: list[_EventEmission] = []
        with self._lock:
            self._capture_generation += 1
            self._clear_leases_locked()
            self._camera_connected = False
            # The last cached frame stays viewable as a stale preview, but it
            # must never seed a new edit lease after the capture chain broke.
            self._latest_frame_generation = -1
            self._prev_main_bbox = None
            self._prev_pose_keypoints = None
            self._prev_frame = None
            self._main_track_bbox = None
            self._main_track_last_seen_mono = None
            self._main_leave_streak = 0
            self._main_leave_confirmed = False
            self._motion_streak = 0
            self._other_streak = 0
            self._weak_motion_streak = 0
            if self._activity_window_enabled():
                # A stream gap is not evidence.  Settle the strict episode at
                # its last real evidence and start a fresh episode afterwards.
                self._settle_strict_episode_locked(
                    emissions,
                    end_mono=(
                        self._active_event.last_active_mono
                        if self._active_event is not None
                        else (self._last_evidence_mono_locked() or current_mono)
                    ),
                )
                self._drop_all_evidence_locked()
            active = self._active_event
            grace = self._window_grace_seconds()
            max_duration = self._window_max_duration_seconds()
            cooldown = self._event_cooldown_seconds()
            if active is not None and (
                current_mono - active.last_active_mono >= grace
                or current_mono - active.start_mono >= max_duration
            ):
                emissions.append(
                    self._finalize(active, active.last_active_mono, active.last_active_wall)
                )
                self._active_event = None
                self._cooldown_until = active.last_active_mono + cooldown
        for emission in emissions:
            self._queue_emission(emission)

    def _reset_tracking_locked(self) -> None:
        self._prev_main_bbox = None
        self._prev_pose_keypoints = None
        self._prev_frame = None
        self._main_track_bbox = None
        self._main_track_last_seen_mono = None
        self._main_track_inside = False
        self._main_leave_streak = 0
        self._main_inside_streak = 0
        self._main_leave_confirmed = False
        self._motion_streak = 0
        self._other_streak = 0
        self._weak_motion_streak = 0
        self._shift_detector = None
        self._shift_reference_version = None
        self._camera_shifted = False

    def _process_detection_locked(
        self,
        frame: np.ndarray,
        snapshot: Mapping[str, Any],
        detections: list[Detection],
        poses: list[PoseObservation],
        now: float,
        wall: datetime,
    ) -> tuple[list[_EventEmission], _AutoRequest | None]:
        current = snapshot.get("current")
        emissions: list[_EventEmission] = []
        if current is None:
            self._reset_tracking_locked()
            if self._active_event is not None:
                active = self._active_event
                self._active_event = None
                emissions.append(
                    self._finalize(active, active.last_active_mono, active.last_active_wall)
                )
                self._cooldown_until = active.last_active_mono + float(
                    self._event_cooldown_seconds()
                )
            if self._activity_window_enabled():
                self._settle_strict_episode_locked(
                    emissions,
                    end_mono=(
                        self._active_event.last_active_mono
                        if self._active_event is not None
                        else (self._last_evidence_mono_locked() or now)
                    ),
                )
                self._drop_all_evidence_locked()
            return emissions, None
        current_version = int(current["version"])
        if self._shift_reference_version != current_version:
            self._refresh_shift_reference_locked(current)

        bed_roi = _valid_bbox(current.get("bed_roi"))
        sofa_roi = _valid_bbox(current.get("sofa_roi"))
        person_roi = _valid_bbox(current.get("person_roi"))
        other_roi = _valid_bbox(current.get("other_person_roi"))
        cfg = self.settings.events
        effective = effective_area_from_rois(
            {
                "bed_roi": bed_roi,
                "person_roi": person_roi,
                "sofa_roi": sofa_roi,
                "effective_area": current.get("effective_area"),
            }
        )
        effective_roi = sofa_roi if effective == "sofa" else bed_roi
        if person_roi is None:
            # A calibration without a usable main person area cannot drive the
            # state machine; drop the previous main-person tracking.
            if self._activity_window_enabled():
                self._settle_strict_episode_locked(
                    emissions,
                    end_mono=(
                        self._active_event.last_active_mono
                        if self._active_event is not None
                        else (self._last_evidence_mono_locked() or now)
                    ),
                )
                self._drop_all_evidence_locked()
            self._prev_main_bbox = None
            self._prev_pose_keypoints = None
            self._prev_frame = frame.copy()
            self._main_track_bbox = None
            self._main_track_last_seen_mono = None
            return emissions, None
        # The main person area has the first priority: a detection whose centre
        # lies in person_roi (and which overlaps it enough) is the main person.
        # A detection whose centre lies in the calibration's effective area
        # (bed or sofa) is accepted as the main person only when no person_roi
        # match exists, so both bed and sofa calibrations work the same way.
        main: Detection | None = None
        best_overlap = 0.0
        in_person_roi = [
            detection for detection in detections if center_inside(detection.bbox, person_roi)
        ]
        for detection in in_person_roi:
            overlap = overlap_fraction(detection.bbox, person_roi)
            if overlap < float(cfg.person_roi_min_overlap):
                continue
            if main is None or overlap > best_overlap or (
                overlap == best_overlap and detection.confidence > main.confidence
            ):
                main = detection
                best_overlap = overlap
        if main is None and effective_roi is not None:
            fallback_overlap = 0.0
            for detection in detections:
                if detection in in_person_roi:
                    continue
                if not center_inside(detection.bbox, effective_roi):
                    continue
                overlap = overlap_fraction(detection.bbox, effective_roi)
                if main is None or overlap > fallback_overlap or (
                    overlap == fallback_overlap and detection.confidence > main.confidence
                ):
                    main = detection
                    fallback_overlap = overlap

        tracking = cfg.main_tracking
        tracked_outside = False
        if main is None and tracking.enabled and detections:
            if (
                self._main_track_bbox is not None
                and self._main_track_last_seen_mono is not None
                and now - self._main_track_last_seen_mono
                <= float(tracking.track_timeout_seconds)
            ):
                best_track: Detection | None = None
                best_distance = float("inf")
                previous_center = (
                    (self._main_track_bbox[0] + self._main_track_bbox[2]) / 2.0,
                    (self._main_track_bbox[1] + self._main_track_bbox[3]) / 2.0,
                )
                for detection in detections:
                    iou = _box_iou(detection.bbox, self._main_track_bbox)
                    distance = math.hypot(
                        detection.center[0] - previous_center[0],
                        detection.center[1] - previous_center[1],
                    )
                    if (
                        iou >= float(tracking.match_iou)
                        or distance <= float(tracking.match_distance)
                    ):
                        score = iou - distance
                        if best_track is None or score > best_distance:
                            best_track = detection
                            best_distance = score
                if best_track is not None:
                    main = best_track
                    tracked_outside = True

        if main is not None and tracking.enabled:
            self._main_track_bbox = main.bbox
            self._main_track_last_seen_mono = now
            inside_main = center_inside(main.bbox, person_roi)
            inside_effective = effective_roi is not None and center_inside(
                main.bbox, effective_roi
            )
            self._main_track_inside = bool(inside_main or inside_effective)
            if tracked_outside and not self._main_track_inside:
                self._main_leave_streak += 1
            else:
                self._main_leave_streak = 0
                self._main_leave_confirmed = False
        elif tracking.enabled:
            if (
                self._main_track_last_seen_mono is None
                or now - self._main_track_last_seen_mono
                > float(tracking.track_timeout_seconds)
            ):
                self._main_track_bbox = None
                self._main_track_last_seen_mono = None
                self._main_leave_streak = 0
                self._main_leave_confirmed = False

        person_count = len(detections)
        max_confidence = max((d.confidence for d in detections), default=0.0)

        other_trigger = False
        if person_count > int(cfg.baseline_persons):
            other_trigger = True
        # A tracked main person outside the calibrated ROIs is still the main
        # person.  Do not let the generic "outside every area" fallback turn
        # that same person into a new other_person event on every frame.
        tracked_bbox = self._main_track_bbox if tracked_outside else None
        if main is None and person_count > 0 and not tracked_outside:
            other_trigger = True
        for detection in detections:
            in_main = center_inside(detection.bbox, person_roi)
            in_area = effective_roi is not None and center_inside(
                detection.bbox, effective_roi
            )
            in_other = other_roi is not None and center_inside(detection.bbox, other_roi)
            same_tracked = (
                tracked_bbox is not None
                and detection.bbox == tracked_bbox
            )
            if not (in_main or in_area or in_other) and not same_tracked:
                other_trigger = True

        motion_score = 0.0
        motion_above = False
        current_pose: PoseObservation | None = None
        current_pose_points: tuple[tuple[float, float, float], ...] | None = None
        if main is not None:
            current_pose = self._match_pose_locked(main, poses)
            if current_pose is not None:
                visible = [p for p in current_pose.keypoints if p[2] >= KEYPOINT_MIN_SCORE]
                if len(visible) >= int(cfg.keypoint_min_visible):
                    current_pose_points = current_pose.keypoints
        if main is not None and self._prev_main_bbox is not None:
            prev_area = max(
                1e-6,
                (self._prev_main_bbox[2] - self._prev_main_bbox[0])
                * (self._prev_main_bbox[3] - self._prev_main_bbox[1]),
            )
            cur_area = max(1e-6, main.area)
            prev_center = (
                (self._prev_main_bbox[0] + self._prev_main_bbox[2]) / 2.0,
                (self._prev_main_bbox[1] + self._prev_main_bbox[3]) / 2.0,
            )
            cur_center = main.center
            displacement = math.hypot(cur_center[0] - prev_center[0], cur_center[1] - prev_center[1])
            area_change = abs(cur_area - prev_area) / prev_area
            components = [
                displacement / float(cfg.bbox_center_threshold),
                area_change / float(cfg.bbox_area_threshold),
            ]
            pose_score = None
            if current_pose_points is not None and self._prev_pose_keypoints is not None:
                pose_score = _keypoint_motion_score(
                    self._prev_pose_keypoints,
                    current_pose_points,
                    float(cfg.keypoint_threshold),
                    int(cfg.keypoint_min_visible),
                )
            if pose_score is not None:
                components.append(pose_score)
            else:
                diff = _frame_diff(self._prev_frame, frame, effective_roi or person_roi)
                components.append(diff / float(cfg.frame_diff_threshold))
            motion_score = max(components)
            motion_above = motion_score >= 1.0

        if self._prev_frame is not None and (main is None or self._prev_main_bbox is None):
            diff = _frame_diff(self._prev_frame, frame, effective_roi or person_roi)
            diff_score = diff / float(cfg.frame_diff_threshold)
            motion_score = max(motion_score, diff_score)
            motion_above = motion_score >= 1.0

        if motion_above:
            self._motion_streak += 1
        else:
            self._motion_streak = 0
        window = cfg.activity_window
        if motion_score >= float(window.weak_motion_threshold):
            self._weak_motion_streak += 1
        else:
            self._weak_motion_streak = 0
        if other_trigger:
            self._other_streak += 1
        else:
            self._other_streak = 0
        # main_tracking is independent from activity_window, but it must use
        # the configured confirmation counts.  Keeping the separate leave
        # threshold lets operators confirm a new explicit transition without
        # accidentally bypassing the ordinary motion/other thresholds.
        main_leave_active = False
        if (
            tracking.enabled
            and tracked_outside
            and not self._main_track_inside
            and not self._main_leave_confirmed
            and self._main_leave_streak >= int(tracking.leave_area_confirm_frames)
        ):
            main_leave_active = True
            self._main_leave_confirmed = True
        # Legacy tests and older configs allow a one-frame motion event.  A
        # leave-area transition is explicitly confirmed by main_tracking and
        # must not be masked by that legacy bed-motion shortcut.
        motion_active = self._motion_streak >= int(cfg.bed_motion_confirm_frames)
        if tracking.enabled:
            # An explicit leave-area transition gets its own confirmation
            # streak; the legacy one-frame motion fixture must not create an
            # unrelated bed_motion event before that streak completes.
            motion_active = motion_active and not tracked_outside
        other_active = self._other_streak >= int(cfg.other_person_confirm_frames)
        weak_active = (
            window.enabled
            and motion_score >= float(window.weak_motion_threshold)
            and self._weak_motion_streak >= int(window.weak_confirm_frames)
        )

        # ``motion_above`` / ``other_trigger`` are high-confidence frame
        # evidence; the confirmed flags are the legacy trigger states.
        cand_types: set[str] = set()
        if motion_active or motion_above:
            if not (tracking.enabled and tracked_outside):
                cand_types.add("bed_motion")
        if other_active and other_trigger:
            cand_types.add("other_person")
        elif not cand_types and not main_leave_active and other_trigger:
            cand_types.add("other_person")
        if main_leave_active:
            cand_types.add("main_person_leave_area")
        if (
            self._main_leave_confirmed
            and tracking.enabled
            and not self._main_track_inside
            and tracked_outside
        ):
            cand_types.add("main_person_leave_area")
        weak_extension = bool(motion_above and motion_score >= float(window.weak_motion_threshold) or weak_active)
        any_activity = motion_active or other_active or main_leave_active
        peak_candidate = 0.0
        if (
            any_activity
            or weak_active
            or cand_types
            or self._active_event is not None
            or (window.enabled and self._evidence)
        ):
            peak_candidate = self._peak_score(
                frame, motion_score, motion_above, other_trigger, detections, main
            )
        else:
            self._bump("sharpness_skips")
        cand_peak = 0.0
        if (cand_types and (any_activity or weak_extension)) or (
            window.enabled
            and self._active_event is not None
            and weak_extension
        ):
            cand_peak = self._peak_score(
                frame, motion_score, motion_above, other_trigger, detections, main
            )
        if window.enabled:
            self._update_strict_episode_locked(
                frame,
                wall,
                now,
                emissions,
                cand_peak,
                cand_types=cand_types,
                motion_active=motion_active,
                other_active=other_active,
                main_leave_active=main_leave_active,
                weak_extension=weak_extension,
                person_count=person_count,
                max_confidence=max_confidence,
            )
        else:
            if self._active_event is not None:
                event = self._active_event
                event.person_count = max(event.person_count, person_count)
                event.confidence = max(event.confidence, max_confidence)
                if motion_active:
                    event.types.add("bed_motion")
                    event.last_strong_wall = wall
                if other_active:
                    event.types.add("other_person")
                if main_leave_active:
                    event.types.add("main_person_leave_area")
                if any_activity:
                    event.last_active_mono = now
                    event.last_active_wall = wall
                    event.last_activity_wall = wall
                    self._update_peak_locked(event, frame, peak_candidate)
                if now - event.start_mono >= float(cfg.max_duration_seconds):
                    event.last_active_mono = now
                    event.last_active_wall = wall
                    event.last_activity_wall = wall
                    emissions.append(self._finalize(event, now, wall))
                    self._active_event = None
                    self._cooldown_until = now + float(cfg.cooldown_seconds)
                elif (
                    not any_activity
                    and now - event.last_active_mono >= float(cfg.end_grace_seconds)
                ):
                    emissions.append(
                        self._finalize(
                            event, event.last_active_mono, event.last_active_wall
                        )
                    )
                    self._active_event = None
                    self._cooldown_until = event.last_active_mono + float(
                        cfg.cooldown_seconds
                    )
            else:
                if now >= self._cooldown_until and (
                    motion_active or other_active or main_leave_active
                ):
                    types: set[str] = set()
                    if motion_active:
                        types.add("bed_motion")
                    if other_active:
                        types.add("other_person")
                    if main_leave_active:
                        types.add("main_person_leave_area")
                    event = _ActiveEvent(
                        external_id=f"yolo-{self.settings.stream_id}-{uuid.uuid4().hex}",
                        start_mono=now,
                        start_wall=wall,
                        last_active_mono=now,
                        last_active_wall=wall,
                        last_activity_wall=wall,
                        last_strong_wall=wall if motion_active else None,
                        last_weak_wall=wall if weak_active else None,
                        types=types,
                        person_count=person_count,
                        confidence=max_confidence,
                    )
                    self._update_peak_locked(event, frame, peak_candidate)
                    self._active_event = event
        auto_request: _AutoRequest | None = None
        if self._shift_detector is not None and now >= self._auto_cooldown_until:
            try:
                shifted = bool(self._shift_detector(frame))
            except Exception:
                shifted = False
            if shifted:
                self._camera_shifted = True
                if (
                    bool(snapshot.get("auto_recalibrate"))
                    and snapshot.get("pending") is None
                ):
                    self._auto_cooldown_until = now + float(cfg.cooldown_seconds)
                    auto_request = _AutoRequest(
                        frame=frame.copy(),
                        frame_id=self._latest_frame_id,
                        base_version=current_version,
                        auto_generation=int(snapshot.get("auto_recalibrate_generation", 0)),
                        capture_generation=self._capture_generation,
                        created_wall=wall,
                    )

        self._prev_main_bbox = main.bbox if main is not None else None
        self._prev_pose_keypoints = current_pose_points if main is not None else None
        self._prev_frame = frame.copy()
        return emissions, auto_request

    @staticmethod
    def _match_pose_locked(main: Detection, poses: list[PoseObservation]) -> PoseObservation | None:
        if not poses:
            return None
        best: PoseObservation | None = None
        best_iou = 0.0
        for pose in poses:
            iou = _box_iou(main.bbox, pose.bbox)
            if iou > best_iou:
                best = pose
                best_iou = iou
        if best is not None and best_iou >= POSE_MATCH_IOU:
            return best
        if len(poses) == 1:
            return poses[0]
        return None

    def _peak_score(
        self,
        frame: np.ndarray,
        motion_score: float,
        motion_above: bool,
        other_trigger: bool,
        detections: list[Detection],
        main: Detection | None,
    ) -> float:
        confidence = max((d.confidence for d in detections), default=0.0)
        area = max((d.area for d in detections), default=0.0)
        sharp = _sharpness(frame)
        base = motion_score if motion_above else 0.0
        if other_trigger:
            base = max(base, 1.0 + 0.25 * max(0, len(detections) - int(self.settings.events.baseline_persons)))
        if base <= 0.0:
            base = 0.1
        return float(
            base
            * (0.5 + 0.5 * confidence)
            * (0.5 + 2.0 * min(1.0, area))
            * (0.5 + 0.5 * sharp)
        )

    def _update_peak_locked(self, event: _ActiveEvent, frame: np.ndarray, score: float) -> None:
        if event.peak_jpeg is not None and score <= event.peak_score:
            return
        encoded = _encode_peak_jpeg(frame, int(self.settings.events.max_thumbnail_bytes))
        if encoded is None:
            if event.peak_jpeg is None:
                self._set_error("peak frame could not be encoded within the NAS size limit")
            return
        event.peak_jpeg = encoded
        event.peak_score = float(score)

    def _update_strict_episode_locked(
        self,
        frame: np.ndarray,
        wall: datetime,
        now: float,
        emissions: list[_EventEmission],
        cand_peak: float,
        *,
        cand_types: set[str],
        motion_active: bool,
        other_active: bool,
        main_leave_active: bool,
        weak_extension: bool,
        person_count: int,
        max_confidence: float,
    ) -> None:
        """Strict ``activity_window`` episode with per-type real evidence.

        Each type has its own evidence span.  A frame without a confirmed
        trigger is not evidence for any type.  A span accumulates across
        consecutive type-present frames; silence and stream gaps do not add
        time, and a gap above ``max_evidence_gap_seconds`` discards the old
        span.  The first type reaching ``min_observed_seconds`` promotes the
        candidate to a formal event.  Only a continuing trigger of that type
        extends the formal event; a lone short blip cannot.
        """

        window = self.settings.events.activity_window
        if (
            self._active_event is not None
            and now - self._active_event.start_mono
            >= float(window.max_duration_seconds)
        ):
            # Hard boundary reached on this sample: settle at the last real
            # evidence strictly inside the window, then continue processing
            # this frame as potential evidence for a new segment.
            self._finalize_strict_locked(
                emissions,
                end_mono=min(
                    self._active_event.last_active_mono,
                    self._active_event.start_mono
                    + float(window.max_duration_seconds),
                ),
                end_wall=self._boundary_wall_locked(self._active_event),
            )
        threshold = self._evidence_threshold_seconds()
        max_duration = float(window.max_duration_seconds)
        grace = float(window.end_grace_seconds)
        cooldown = float(window.cooldown_seconds)
        max_gap = float(window.max_evidence_gap_seconds)
        any_trigger = bool(cand_types)
        legacy_trigger = motion_active or other_active or main_leave_active
        evidence_types = set(cand_types) if any_trigger else set()
        if now < self._cooldown_until:
            evidence_types = set()
            any_trigger = False
        # A frame with no evidence while an episode is open breaks the
        # episode's evidence continuity.  When evidence returns it is a NEW
        # segment: settle the old episode at its last real evidence first so
        # the restarted evidence accumulates from zero and can become its own
        # (second) event.  cooldown is anchored at the settled end and is
        # still honoured by the promotion guard below.
        if self._active_event is not None and not evidence_types:
            self._strict_evidence_broken = True
        if self._active_event is not None and evidence_types:
            # Evidence continuity is judged per type against the previously
            # active evidence.  The episode is broken only when EVERY
            # previously active type has expired (no evidence for longer than
            # max_evidence_gap_seconds, e.g. a frame gap with no frames at
            # all).  While any previous evidence is still fresh the event may
            # continue, so a continuous staggered type does not trigger this
            # break.
            if self._strict_evidence_broken or self._previous_evidence_all_expired_locked(now, max_gap):
                self._strict_evidence_broken = False
                event = self._active_event
                emissions.append(
                    self._finalize(event, event.last_active_mono, event.last_active_wall)
                )
                self._active_event = None
                self._cooldown_until = event.last_active_mono + cooldown
                self._drop_all_evidence_locked()
                if now < self._cooldown_until:
                    # The settled episode's cooldown still applies to the
                    # restarted segment.
                    evidence_types = set()
                    any_trigger = False
        if self._active_event is None:
            self._strict_evidence_broken = False
        was_continuing = bool(self._previous_trigger_frame)
        # Detect a NEW evidence span before recording: when EVERY kind in this
        # frame's evidence is new or had expired, the evidence restarts and
        # candidate statistics from the previous span must not leak into it.
        # (Checking after recording can never be true because the keys were
        # just inserted/refreshed.)  The test is over the whole set and does
        # not depend on hash iteration order.
        is_new_span = bool(evidence_types) and all(
            self._evidence.get(kind) is None
            or now - self._evidence[kind].last_mono > max_gap
            for kind in sorted(evidence_types)
        )
        if evidence_types:
            for kind in sorted(evidence_types):
                self._record_evidence_locked(kind, now, wall)
            self._candidate_last_mono = now
            self._candidate_last_wall = wall
            self._last_full_evidence_mono = now
            self._last_full_evidence_wall = wall
        for kind in list(self._evidence):
            if kind not in evidence_types:
                if now - self._evidence[kind].last_mono > 0.0:
                    del self._evidence[kind]
        if is_new_span:
            self._candidate_person_count = 0
            self._candidate_confidence = 0.0
            self._candidate_peak_jpeg = None
            self._candidate_peak_score = -1.0
        if self._active_event is None:
            if (
                now >= self._cooldown_until
                and self._evidence
                and self._evidence_reached_threshold_locked(now)
            ):
                # Capture the promotion frame's peak and counts before
                # promotion; once formal, later frames only extend.
                if cand_peak > self._candidate_peak_score and cand_types:
                    encoded = _encode_peak_jpeg(
                        frame, int(self.settings.events.max_thumbnail_bytes)
                    )
                    if encoded is not None:
                        self._candidate_peak_jpeg = encoded
                        self._candidate_peak_score = float(cand_peak)
                self._candidate_person_count = max(
                    self._candidate_person_count, int(person_count)
                )
                self._candidate_confidence = max(
                    self._candidate_confidence, float(max_confidence)
                )
                self._promote_candidate_locked(now)
        event = self._active_event
        if event is not None:
            boundary_reached = now - event.start_mono >= max_duration or event.last_active_mono - event.start_mono >= max_duration
            if boundary_reached:
                self._finalize_strict_locked(
                    emissions,
                    end_mono=min(event.last_active_mono, event.start_mono + max_duration),
                    end_wall=self._boundary_wall_locked(event),
                )
                return
            self._refresh_formal_types_locked(event, now)
            extend_types = {
                kind
                for kind in event.types & evidence_types
                if self._evidence.get(kind) is not None
            }
            # A type whose real evidence span has already reached the threshold
            # (even when it only now reached it inside this formal event, i.e.
            # staggered types) keeps the formal episode alive for as long as
            # the type's own evidence continues.  Its own evidence span is the
            # continuity proof; the gap since the event's previous last-active
            # evidence (possibly another type's) must not end it.
            reached_types = {
                kind
                for kind in evidence_types
                if self._evidence_span_locked(kind, now) >= threshold
            }
            extends_event = bool(extend_types or reached_types)
            within_gap = now - event.last_active_mono <= max_gap
            if extends_event and (reached_types or (was_continuing and within_gap)):
                event.last_active_mono = now
                event.last_active_wall = wall
                event.last_activity_wall = wall
                event.person_count = max(event.person_count, int(person_count))
                event.confidence = max(event.confidence, float(max_confidence))
                event.last_strong_wall = wall
            elif weak_extension:

                event.last_active_mono = now
                event.last_active_wall = wall
                event.last_activity_wall = wall
                event.person_count = max(event.person_count, int(person_count))
                event.confidence = max(event.confidence, float(max_confidence))
                event.last_weak_wall = wall
            if cand_peak > event.peak_score and cand_types and (
                any_trigger or weak_extension
            ):
                encoded = _encode_peak_jpeg(
                    frame, int(self.settings.events.max_thumbnail_bytes)
                )
                if encoded is not None:
                    event.peak_jpeg = encoded
                    event.peak_score = float(cand_peak)
            last = event.last_active_mono
            if now - event.start_mono >= max_duration or last - event.start_mono >= max_duration:
                # Hard boundary: never let a sample after max count; settle at
                # the last real evidence strictly before the boundary.  If the
                # evidence that crossed the boundary is the sample at ``now``,
                # the event still ends at the last evidence inside the window.
                self._finalize_strict_locked(
                    emissions,
                    end_mono=min(last, event.start_mono + max_duration),
                    end_wall=self._boundary_wall_locked(event),
                )
                return
            if not any_trigger and not weak_extension and now - event.last_active_mono >= grace:
                self._finalize_strict_locked(
                    emissions,
                    end_mono=event.last_active_mono,
                    end_wall=event.last_active_wall,
                )
                return
        self._housekeep_short_locked(now, wall)
        self._candidate_person_count = max(
            self._candidate_person_count,
            0 if not any_trigger else int(person_count),
        )
        self._candidate_confidence = max(
            self._candidate_confidence, 0.0 if not any_trigger else float(max_confidence)
        )
        if cand_types and (any_trigger or weak_extension):
            if cand_peak > self._candidate_peak_score:
                encoded = _encode_peak_jpeg(
                    frame, int(self.settings.events.max_thumbnail_bytes)
                )
                if encoded is not None:
                    self._candidate_peak_jpeg = encoded
                    self._candidate_peak_score = float(cand_peak)
        self._previous_trigger_frame = bool(evidence_types)
    def _housekeep_short_locked(self, now: float, wall: datetime) -> None:
        if self._active_event is not None:
            return
        if self._evidence:
            # Evidence still exists (below threshold) only if it is fresh;
            # stale evidence is already removed/handled above.
            return
        if self._candidate_last_mono is None:
            return
        window = self.settings.events.activity_window
        if now - self._candidate_last_mono >= float(window.end_grace_seconds):
            # Sub-threshold alert is recorded only (short_alerts), never posted.
            self._bump("short_alerts")
            self._candidate_last_mono = None
            self._candidate_last_wall = None
            self._candidate_person_count = 0
            self._candidate_confidence = 0.0
            self._candidate_peak_jpeg = None
            self._candidate_peak_score = -1.0

    def _promote_candidate_locked(self, now: float) -> None:
        threshold = self._evidence_threshold_seconds()
        first = min(self._evidence.values(), key=lambda item: item.start_mono)
        spans = {k: self._evidence_span_locked(k, now) for k in self._evidence}
        best = max(spans.values())
        last = max((item.last_mono for item in self._evidence.values()), default=now)
        wall = self._candidate_last_wall
        event = _ActiveEvent(
            external_id=f"yolo-{self.settings.stream_id}-{uuid.uuid4().hex}",
            start_mono=first.start_mono,
            start_wall=self._start_wall_for_locked(first.start_mono, wall or self._wall_time(), now),
            last_active_mono=last,
            last_active_wall=wall,
            last_activity_wall=wall,
            types={kind for kind in self._evidence if self._evidence_span_locked(kind, now) >= threshold},
            peak_score=self._candidate_peak_score,
            peak_jpeg=self._candidate_peak_jpeg,
            person_count=self._candidate_person_count,
            confidence=self._candidate_confidence,
            last_strong_wall=wall,
            formal=True,
            evidence_seconds=best,
            threshold_seconds=threshold,
        )
        self._active_event = event
        # Preserve independent per-type evidence spans after promotion so
        # staggered types can reach their own threshold and be added later.

    @staticmethod
    def _start_wall_for_locked(start_mono: float, wall: datetime, now: float) -> datetime:
        return wall - timedelta(seconds=max(0.0, now - start_mono))

    def _refresh_formal_types_locked(self, event: _ActiveEvent, now: float) -> None:
        threshold = self._evidence_threshold_seconds()
        for kind in list(self._evidence):
            if self._evidence_span_locked(kind, now) >= threshold:
                event.types.add(kind)

    def _finalize_strict_locked(
        self, emissions: list[_EventEmission], *, end_mono: float, end_wall: datetime | None
    ) -> None:
        event = self._active_event
        if event is not None:
            emissions.append(self._finalize(event, end_mono, end_wall or event.last_active_wall))
            self._active_event = None
            self._cooldown_until = end_mono + float(
                self.settings.events.activity_window.cooldown_seconds
            )
        else:
            if self._evidence or self._candidate_last_mono is not None:
                self._bump("short_alerts")
        self._drop_all_evidence_locked()

    def _settle_strict_episode_locked(
        self,
        emissions: list[_EventEmission],
        *,
        end_mono: float,
    ) -> None:
        event = self._active_event
        if event is not None:
            emissions.append(self._finalize(event, end_mono, event.last_active_wall))
            self._active_event = None
            self._cooldown_until = end_mono + float(
                self.settings.events.activity_window.cooldown_seconds
            )
        else:
            if self._evidence or self._candidate_last_mono is not None:
                self._bump("short_alerts")
    def _finalize(self, event: _ActiveEvent, end_mono: float, end_wall: datetime) -> _EventEmission:
        formal = bool(event.formal)
        duration = max(0.0, float(end_mono) - float(event.start_mono))
        if formal:
            # A formal strict-mode event is only emitted after its real,
            # metered evidence span reached the threshold.  The configured
            # minimum is that threshold (never a way to pad a short event),
            # and ``end`` is the last real evidence, never a later no-evidence
            # frame.  The minimum can never push the event past the strict
            # ``max_duration_seconds`` hard boundary.
            max_duration = float(
                self.settings.events.activity_window.max_duration_seconds
            )
            minimum = max(
                0.001,
                min(
                    max_duration,
                    max(float(event.threshold_seconds), float(event.evidence_seconds)),
                ),
            )
        else:
            minimum_ms = (
                int(self.settings.events.activity_window.min_event_duration_ms)
                if self.settings.events.activity_window.enabled
                else int(self.settings.events.min_event_duration_ms)
            )
            minimum = max(0.001, minimum_ms / 1000.0)
        minimum_end = event.start_wall + timedelta(seconds=minimum)
        monotonic_end = event.start_wall + timedelta(seconds=max(duration, minimum))
        # Preserve the actual last-frame wall time in the normal case.  A wall
        # clock rollback cannot produce an inverted interval: fall back to the
        # monotonic duration anchored at start.  Legacy single-frame/same-second
        # events get the configured minimum positive duration.
        if end_wall is None or end_wall < event.start_wall:
            finish = monotonic_end
        elif end_wall < minimum_end:
            finish = minimum_end
        else:
            finish = end_wall
        if formal:
            hard_end = event.start_wall + timedelta(
                seconds=float(self.settings.events.activity_window.max_duration_seconds)
            )
            if finish > hard_end:
                finish = hard_end
        ordered = [
            item
            for item in ("bed_motion", "other_person", "main_person_leave_area")
            if item in event.types
        ]
        if not ordered:
            ordered = sorted(event.types)
        confidence = min(1.0, max(0.0, float(event.confidence)))
        duration_ms = max(0, int(round((finish - event.start_wall).total_seconds() * 1000.0)))
        return _EventEmission(
            external_id=event.external_id,
            start_wall=event.start_wall,
            end_wall=finish,
            types=ordered,
            person_count=max(0, int(event.person_count)),
            confidence=round(confidence, 4),
            peak_jpeg=event.peak_jpeg,
            duration_ms=duration_ms,
            last_activity_wall=event.last_activity_wall or finish,
            last_strong_wall=event.last_strong_wall,
            last_weak_wall=event.last_weak_wall,
            frames=1,
            timezone="Asia/Shanghai",
            formal=formal,
            evidence_seconds=round(float(max(0.0, event.evidence_seconds)), 3),
            threshold_seconds=round(float(max(0.0, event.threshold_seconds)), 3),
        )

    # ------------------------------------------------------------- event queue
    def _queue_emission(self, emission: _EventEmission, *, allow_without_worker: bool = False) -> None:
        if self._nas_client is None:
            self._bump("events_dropped")
            self._bump("events_dropped_nas_unconfigured")
            return
        if not allow_without_worker:
            self._ensure_workers()
        try:
            self._events.put_nowait(emission)
        except queue.Full:
            self._bump("events_dropped")
            self._bump("events_dropped_queue_full")
            self._set_error("event queue full; event dropped")
            return
        self._bump("events_queued")

    def _build_event_payload(
        self, emission: _EventEmission, caption: str | None = None
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "camera_id": self.settings.event_camera_id,
            "external_id": emission.external_id,
            "start": iso_utc_ms(emission.start_wall),
            "end": iso_utc_ms(emission.end_wall),
            "person_count": emission.person_count,
            "confidence": emission.confidence,
            "source": "yolo-monitor",
            "event_types": list(emission.types),
        }
        if emission.peak_jpeg is not None:
            payload["thumbnail_base64"] = base64.b64encode(emission.peak_jpeg).decode("ascii")
        if caption:
            payload["caption"] = caption
            payload["caption_json"] = {
                "model": self.settings.vision.model,
                "prompt_version": CAPTION_PROMPT_VERSION,
                "frames": 1,
                "event_start_ms": int(round(emission.start_wall.timestamp() * 1000)),
                "event_end_ms": int(round(emission.end_wall.timestamp() * 1000)),
                "event_duration_ms": int(emission.duration_ms),
                "event_start": iso_utc_ms(emission.start_wall),
                "event_end": iso_utc_ms(emission.end_wall),
                "duration_seconds": round(emission.duration_ms / 1000.0, 3),
                "event_types": list(emission.types),
                "person_count": int(emission.person_count),
                "timezone": "Asia/Shanghai",
            }
        return payload

    def _process_emission(self, emission: _EventEmission) -> None:
        caption: str | None = None
        if (
            self._caption_client is not None
            and emission.peak_jpeg is not None
            and self._nas_client is not None
        ):
            self._bump("caption_calls")
            try:
                text = self._caption_client.chat(
                    event_caption_prompt(
                        emission.types,
                        start=iso_utc_ms(emission.start_wall),
                        end=iso_utc_ms(emission.end_wall),
                        duration_seconds=emission.duration_ms / 1000.0,
                        person_count=emission.person_count,
                    ),
                    emission.peak_jpeg,
                )
            except (MissingApiKeyError, ApiConfigError):
                self._bump("caption_failures")
                self._set_error("caption API is not configured; event posted without caption")
                text = None
            except Exception as exc:
                self._bump("caption_failures")
                LOGGER.warning("event caption failed (%s)", type(exc).__name__)
                self._set_error("caption API failed; event posted without caption")
                text = None
            if isinstance(text, str):
                cleaned = " ".join(text.split())[:1000]
                if cleaned:
                    caption = cleaned
        payload = self._build_event_payload(emission, caption=caption)
        try:
            posted = bool(self._nas_client.post_event(payload)) if self._nas_client is not None else False
        except Exception as exc:
            LOGGER.warning("NAS event post failed (%s)", type(exc).__name__)
            posted = False
        if posted:
            self._bump("events_posted")
        else:
            self._bump("events_failed")
            self._set_error("NAS event post failed")
            LOGGER.warning("NAS event was not posted")

    # ------------------------------------------------------------- auto queue
    def _queue_auto_request(self, request: _AutoRequest) -> None:
        with self._lock:
            if self._stop_event.is_set():
                self._bump("auto_proposals_skipped")
                return
            if self._auto_requests.full():
                self._bump("auto_proposals_skipped")
                return
            self._auto_request_seq += 1
            request.sequence = self._auto_request_seq
        self._start_auto_worker()
        try:
            self._auto_requests.put_nowait(request)
        except queue.Full:
            self._bump("auto_proposals_skipped")

    def _process_auto_request(self, request: _AutoRequest) -> None:
        if (
            self._stop_event.is_set()
            or request.sequence != self._auto_request_seq
            or request.capture_generation != self._capture_generation
        ):
            self._bump("auto_proposals_rejected")
            return
        if self._caption_client is None:
            self._bump("auto_proposals_skipped")
            self._set_error("auto recalibration skipped: vision API is not configured")
            return
        try:
            snapshot = self.store.snapshot()
        except StoreError:
            self._bump("auto_proposals_rejected")
            return
        if (
            not bool(snapshot.get("auto_recalibrate"))
            or int(snapshot.get("auto_recalibrate_generation", 0))
            != request.auto_generation
        ):
            self._bump("auto_proposals_rejected")
            return
        current = snapshot.get("current")
        if (int(current["version"]) if current else 0) != request.base_version:
            self._bump("auto_proposals_rejected")
            return
        if snapshot.get("pending") is not None:
            self._bump("auto_proposals_rejected")
            return
        grid = self.settings.vision.grid
        self._bump("auto_api_calls")
        try:
            text = self._caption_client.chat(
                build_proposal_prompt(grid), encode_grid_frame(request.frame, grid)
            )
        except Exception as exc:
            self._bump("auto_api_failures")
            LOGGER.warning("auto proposal API failed (%s)", type(exc).__name__)
            self._set_error("auto recalibration failed")
            return
        try:
            proposal = parse_proposal_response(
                text, grid, limits=self.settings.roi_limits
            )
        except ProposalParseError:
            self._bump("auto_api_failures")
            self._set_error("auto recalibration returned an invalid proposal")
            return
        if (
            self._stop_event.is_set()
            or request.sequence != self._auto_request_seq
            or request.capture_generation != self._capture_generation
        ):
            self._bump("auto_proposals_rejected")
            return
        reference_jpeg = _encode_jpeg(request.frame, 90)
        if reference_jpeg is None:
            self._bump("auto_api_failures")
            return
        try:
            reference = self.store.save_reference(reference_jpeg)
        except StoreError:
            self._bump("auto_api_failures")
            self._set_error("auto reference frame could not be saved")
            return
        try:
            self.store.propose(
                proposal.bed_roi,
                proposal.person_roi,
                proposal.other_person_roi,
                sofa_roi=proposal.sofa_roi,
                effective_area=proposal.effective_area,
                confidence=proposal.confidence,
                source="auto",
                actor="auto",
                reference=reference,
                expected_base_version=request.base_version,
                expected_auto_generation=request.auto_generation,
            )
        except (ProposalConflictError, ProposalStaleError):
            self._bump("auto_proposals_rejected")
            self.store.delete_reference(reference)
            self._set_error("auto calibration proposal was discarded because state changed")
            return
        except StoreError:
            self._bump("auto_proposals_rejected")
            self.store.delete_reference(reference)
            return
        self._bump("auto_proposals_generated")
        with self._lock:
            self._camera_shifted = True

    # ------------------------------------------------------------- calibration
    def _refresh_shift_reference_locked(self, current: Mapping[str, Any] | None) -> None:
        if current is None:
            try:
                snapshot = self.store.snapshot()
                current = snapshot.get("current")
            except StoreError:
                current = None
        self._camera_shifted = False
        if current is None:
            self._shift_detector = None
            self._shift_reference_version = None
            return
        version = int(current["version"])
        self._shift_reference_version = version
        self._shift_detector = None
        reference = current.get("reference")
        if not reference:
            return
        try:
            raw = self.store.load_reference_bytes(reference)
        except StoreError:
            self._last_error = "reference frame unavailable"
            return
        try:
            decoded = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        except Exception:
            decoded = None
        if not isinstance(decoded, np.ndarray) or decoded.size == 0:
            self._last_error = "reference frame could not be decoded"
            return
        try:
            self._shift_detector = self._shift_factory(decoded)
        except Exception:
            self._shift_detector = None

    def get_calibration(self) -> dict[str, Any]:
        try:
            snapshot = self.store.snapshot()
        except StoreError:
            raise StorageError("calibration store is unavailable") from None
        return {
            "camera_id": snapshot["camera_id"],
            "stream_id": self.settings.stream_id,
            "event_camera_id": self.settings.event_camera_id,
            "auto_recalibrate": bool(snapshot["auto_recalibrate"]),
            "auto_recalibrate_generation": int(
                snapshot.get("auto_recalibrate_generation", 0)
            ),
            "current": snapshot["current"],
            "pending": snapshot["pending"],
            "history": snapshot["history"],
        }

    def _create_proposal(self, actor: str | None, source: str) -> dict[str, Any]:
        if self._caption_client is None:
            raise UnavailableError("vision API is not configured")
        try:
            operator = validate_actor(actor, default="auto" if source == "auto" else "api")
        except ValueError:
            raise ValidationError("actor is invalid") from None
        try:
            snapshot = self.store.snapshot()
        except StoreError:
            raise StorageError("calibration store is unavailable") from None
        if snapshot.get("pending") is not None:
            raise ConflictError("a pending calibration proposal already exists")
        current = snapshot.get("current")
        base_version = int(current["version"]) if current else 0
        generation = int(snapshot.get("auto_recalibrate_generation", 0))
        with self._lock:
            if self._latest_frame is None:
                raise UnavailableError("no camera frame available")
            frame = self._latest_frame.copy()
        grid = self.settings.vision.grid
        try:
            grid_jpeg = encode_grid_frame(frame, grid)
        except Exception:
            raise UnavailableError("camera frame could not be encoded") from None
        try:
            text = self._caption_client.chat(build_proposal_prompt(grid), grid_jpeg)
        except Exception as exc:
            LOGGER.warning("vision proposal API failed (%s)", type(exc).__name__)
            self._set_error("vision API is unavailable")
            raise UnavailableError("vision API is unavailable") from None
        try:
            proposal = parse_proposal_response(
                text, grid, limits=self.settings.roi_limits
            )
        except ProposalParseError:
            self._set_error("vision API returned an invalid proposal")
            raise UpstreamError("vision API returned an invalid proposal") from None
        reference_jpeg = _encode_jpeg(frame, 90)
        if reference_jpeg is None:
            raise UnavailableError("camera frame could not be encoded")
        try:
            reference = self.store.save_reference(reference_jpeg)
        except StoreError:
            raise StorageError("reference frame could not be saved") from None
        try:
            pending = self.store.propose(
                proposal.bed_roi,
                proposal.person_roi,
                proposal.other_person_roi,
                sofa_roi=proposal.sofa_roi,
                effective_area=proposal.effective_area,
                confidence=proposal.confidence,
                source=source,
                actor=operator,
                reference=reference,
                expected_base_version=base_version,
                expected_auto_generation=generation,
            )
            snapshot = self.store.snapshot()
        except (ProposalConflictError, ProposalStaleError):
            self.store.delete_reference(reference)
            raise ConflictError(
                "calibration state changed; refresh and review"
            ) from None
        except RoiValidationError:
            self.store.delete_reference(reference)
            raise UpstreamError("vision API proposal was rejected by validation") from None
        except ReferenceError:
            self.store.delete_reference(reference)
            raise ConflictError("reference frame is invalid; refresh and review") from None
        except StoreError:
            self.store.delete_reference(reference)
            raise StorageError("calibration store is unavailable") from None
        except ValueError:
            self.store.delete_reference(reference)
            raise ValidationError("invalid proposal") from None
        return {
            "current": snapshot["current"],
            "pending": pending,
            "auto_recalibrate": bool(snapshot["auto_recalibrate"]),
            "auto_recalibrate_generation": int(
                snapshot.get("auto_recalibrate_generation", 0)
            ),
        }

    def propose_api(self, actor: str | None = None) -> dict[str, Any]:
        return self._create_proposal(actor, "api")

    def _resolve_manual_frame(self, frame_id: Any) -> tuple[np.ndarray, str]:
        if frame_id is None:
            raise ValidationError("frame_id is required; request a preview lease")
        if not isinstance(frame_id, str):
            raise ValidationError("frame_id must be a lease string")
        if len(frame_id) > 128:
            raise ValidationError("frame_id is too long")
        match = LEASE_ID_PATTERN.fullmatch(frame_id)
        if match is None:
            raise ValidationError("frame_id is not a valid lease id")
        lease_epoch = match.group(1)
        if lease_epoch != self._lease_epoch:
            # A lease minted by another service process (e.g. before a
            # restart) can never match a lease in this process.
            raise ConflictError(
                "camera frame lease is not available; refresh preview"
            )
        with self._lock:
            now = self._monotonic()
            lease = self._frame_leases.pop(frame_id, None)
            if lease is None:
                # Was it purged earlier within its TTL window? Keep a short
                # tombstone so a tracked-but-expired lease reports 410 rather
                # than a generic 409.
                gone = self._gone_leases.get(frame_id)
                if gone is not None and now <= gone.expires_mono + 1e-6:
                    self._gone_leases.pop(frame_id, None)
                    raise GoneError("camera frame lease expired; refresh preview")
                raise ConflictError(
                    "camera frame lease is not available; refresh preview"
                )
            if now > lease.expires_mono:
                self._gone_leases[frame_id] = _GoneLease(
                    expires_mono=lease.expires_mono + 1e-6
                )
                self._metrics["leases_expired"] = int(
                    self._metrics.get("leases_expired", 0)
                ) + 1
                raise GoneError("camera frame lease expired; refresh preview")
            if (
                lease.capture_generation != self._capture_generation
                or not self._camera_connected
            ):
                raise ConflictError(
                    "camera frame lease is not available; refresh preview"
                )
            self._metrics["leases_consumed"] = int(
                self._metrics.get("leases_consumed", 0)
            ) + 1
            return lease.frame.copy(), frame_id

    def apply_manual(
        self,
        bed_roi: Any,
        person_roi: Any,
        other_person_roi: Any = None,
        actor: str | None = None,
        *,
        frame_id: Any,
        sofa_roi: Any = None,
        effective_area: str | None = None,
    ) -> dict[str, Any]:
        try:
            operator = validate_actor(actor, default="web")
        except ValueError:
            raise ValidationError("actor is invalid") from None
        try:
            validate_calibration_rois(
                bed_roi,
                person_roi,
                other_person_roi,
                self.settings.roi_limits,
                sofa_roi,
                effective=effective_area,
            )
        except RoiValidationError as exc:
            raise ValidationError(str(exc)) from None
        frame, _captured_frame_id = self._resolve_manual_frame(frame_id)
        reference_jpeg = _encode_jpeg(frame, 90)
        if reference_jpeg is None:
            raise ConflictError("camera frame could not be encoded; refresh preview")
        try:
            reference = self.store.save_reference(reference_jpeg)
        except StoreError:
            raise StorageError("reference frame could not be saved") from None
        try:
            current = self.store.apply_manual(
                bed_roi,
                person_roi,
                other_person_roi,
                actor=operator,
                reference=reference,
                sofa_roi=sofa_roi,
                effective_area=effective_area,
            )
            snapshot = self.store.snapshot()
        except ReferenceError:
            self.store.delete_reference(reference)
            raise ConflictError("reference frame is invalid; refresh preview") from None
        except RoiValidationError as exc:
            self.store.delete_reference(reference)
            raise ValidationError(str(exc)) from None
        except StoreError:
            self.store.delete_reference(reference)
            raise StorageError("calibration store is unavailable") from None
        except ValueError:
            self.store.delete_reference(reference)
            raise ValidationError("invalid calibration") from None
        with self._lock:
            self._refresh_shift_reference_locked(current)
        return {
            "current": current,
            "pending": snapshot["pending"],
            "auto_recalibrate": bool(snapshot["auto_recalibrate"]),
            "auto_recalibrate_generation": int(
                snapshot.get("auto_recalibrate_generation", 0)
            ),
        }

    def confirm(self, actor: str | None = None, proposal_id: str | None = None) -> dict[str, Any]:
        try:
            operator = validate_actor(actor, default="web")
        except ValueError:
            raise ValidationError("actor is invalid") from None
        if not isinstance(proposal_id, str) or not proposal_id:
            raise ValidationError("proposal_id is required")
        try:
            current = self.store.confirm(operator, proposal_id)
            snapshot = self.store.snapshot()
        except PendingMissingError:
            raise ConflictError("no pending calibration proposal") from None
        except (ProposalMismatchError, PendingStaleError, ProposalStaleError):
            raise ConflictError(
                "pending calibration proposal changed; refresh and review"
            ) from None
        except ReferenceError:
            raise ConflictError("pending reference frame is invalid; refresh and review") from None
        except StoreError:
            raise StorageError("calibration store is unavailable") from None
        with self._lock:
            self._refresh_shift_reference_locked(current)
        return {
            "current": current,
            "pending": snapshot["pending"],
            "auto_recalibrate": bool(snapshot["auto_recalibrate"]),
            "auto_recalibrate_generation": int(
                snapshot.get("auto_recalibrate_generation", 0)
            ),
        }

    def reject(self, proposal_id: str | None = None) -> dict[str, Any]:
        if not isinstance(proposal_id, str) or not proposal_id:
            raise ValidationError("proposal_id is required")
        try:
            self.store.reject(proposal_id)
            snapshot = self.store.snapshot()
        except PendingMissingError:
            raise ConflictError("no pending calibration proposal") from None
        except (ProposalMismatchError, PendingStaleError):
            raise ConflictError(
                "pending calibration proposal changed; refresh and review"
            ) from None
        except ReferenceError:
            raise ConflictError("pending reference frame is invalid; refresh and review") from None
        except StoreError:
            raise StorageError("calibration store is unavailable") from None
        return {
            "rejected": True,
            "current": snapshot["current"],
            "pending": snapshot["pending"],
            "auto_recalibrate": bool(snapshot["auto_recalibrate"]),
            "auto_recalibrate_generation": int(
                snapshot.get("auto_recalibrate_generation", 0)
            ),
        }

    def set_auto_recalibrate(self, enabled: bool) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise ValidationError("enabled must be a boolean")
        try:
            value = self.store.set_auto_recalibrate(enabled)
            snapshot = self.store.snapshot()
        except StoreError:
            raise StorageError("calibration store is unavailable") from None
        return {
            "auto_recalibrate": bool(value),
            "auto_recalibrate_generation": int(
                snapshot.get("auto_recalibrate_generation", 0)
            ),
        }

    # ------------------------------------------------------------- status/preview
    def get_status(self) -> dict[str, Any]:
        with self._lock:
            current = None
            pending = None
            auto = False
            generation = 0
            try:
                snapshot = self.store.snapshot()
                current = snapshot["current"]
                pending = snapshot["pending"]
                auto = bool(snapshot["auto_recalibrate"])
                generation = int(snapshot.get("auto_recalibrate_generation", 0))
            except StoreError:
                self._last_error = self._last_error or "calibration store unavailable"
            now_mono = self._monotonic()
            age = None
            if self._latest_frame_mono is not None:
                age = round(max(0.0, now_mono - self._latest_frame_mono), 3)
            metrics = dict(self._metrics)
            matches = (
                None
                if not self._nas_camera_id
                else self._nas_camera_id == self.settings.event_camera_id
            )
            warning = None
            if matches is False:
                warning = "event_camera_id does not match configured NAS camera_id"
            payload = {
                "lease_epoch": self._lease_epoch,
            "service_instance_id": self._lease_epoch,
            "running": bool(self._running),
                "model": Path(self.settings.models.detector_path).name,
                "pose_model": Path(self.settings.models.pose_path).name,
                "device": self.device,
                "device_degraded": bool(self.device_degraded),
                "device_note": self.device_note,
                "camera_connected": bool(self._camera_connected),
                "last_frame_at": _iso_or_none(self._last_frame_at),
                "latest_frame_id": self._latest_frame_id,
                "last_frame_age_seconds": age,
                "stream_generation": int(self._capture_generation),
                "current_calibration": current,
                "pending_proposal": pending,
                "auto_recalibrate": auto,
                "auto_recalibrate_generation": generation,
                "caption_configured": self.caption_configured,
                "nas_event_posting": self.nas_event_posting,
                "last_error": self._last_error,
                "camera_shifted": bool(self._camera_shifted),
                "event_camera_id": self.settings.event_camera_id,
                "stream_id": self.settings.stream_id,
                "nas_camera_id": self._nas_camera_id,
                "event_camera_id_matches_nas": matches,
                "camera_id_warning": warning,
                "event_queue_size": self._events.qsize(),
                "event_queue_capacity": int(self._events.maxsize),
                "frame_lease_count": len(self._frame_leases),
                "frame_lease_max_count": int(
                    self.settings.camera.frame_lease_max_count
                ),
                "frame_lease_max_ttl_seconds": float(
                    self.settings.camera.frame_lease_max_ttl_seconds
                ),
                "nas_attempts": getattr(self._nas_client, "attempts", None),
                "nas_retries": getattr(self._nas_client, "retries", None),
                "auto_in_flight": bool(self._auto_in_flight),
                "auto_request_sequence": int(self._auto_request_seq),
                "capture_generation": int(self._capture_generation),
                "workers_running": bool(
                    (self._event_worker is not None and self._event_worker.is_alive())
                    or (self._auto_worker is not None and self._auto_worker.is_alive())
                ),
                "capture_thread_alive": bool(
                    self._thread is not None and self._thread.is_alive()
                ),
            }
            payload.update(metrics)
        return payload

    def get_health(self) -> dict[str, Any]:
        status = self.get_status()
        return {
            "status": "ok",
            "running": status["running"],
            "model": status["model"],
            "pose_model": status["pose_model"],
            "device": status["device"],
            "camera_connected": status["camera_connected"],
            "calibration_configured": status["current_calibration"] is not None,
        }

    def _validated_lease_ttl(self, lease_seconds: Any) -> float | None:
        if lease_seconds is None:
            return None
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float)):
            raise ValidationError("lease_seconds must be a positive number")
        value = float(lease_seconds)
        if not math.isfinite(value) or value <= 0:
            raise ValidationError("lease_seconds must be a positive number")
        maximum = float(self.settings.camera.frame_lease_max_ttl_seconds)
        return min(value, maximum)

    def get_preview_with_lease(
        self,
        variant: str = "current",
        proposal_id: str | None = None,
        lease_seconds: float | None = None,
    ) -> tuple[bytes, int | None, float | None, bool]:
        if variant not in {"current", "pending", "raw"}:
            raise ValidationError("invalid preview variant")
        lease_ttl = self._validated_lease_ttl(lease_seconds)
        cache_key = None
        if variant == "pending":
            try:
                snapshot = self.store.snapshot()
            except StoreError:
                raise StorageError("calibration store is unavailable") from None
            pending = snapshot.get("pending")
            if pending is None:
                raise ConflictError("no pending calibration proposal")
            if proposal_id is not None and pending.get("proposal_id") != proposal_id:
                raise ConflictError(
                    "pending calibration proposal changed; refresh and review"
                )
            try:
                raw = self.store.load_reference_bytes(pending.get("reference"))
            except StoreError:
                raise ConflictError(
                    "pending reference frame is invalid; refresh and review"
                ) from None
            try:
                frame = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
            except Exception:
                frame = None
            if not isinstance(frame, np.ndarray) or frame.size == 0:
                raise ConflictError(
                    "pending reference frame could not be decoded; refresh and review"
                )
            frame = self._draw_overlay(frame, pending, [], [])
            encoded = _encode_jpeg(frame, 85)
            if encoded is None:
                raise UnavailableError("camera frame could not be encoded")
            # Pending previews never create leases (they show the proposal's
            # stored reference frame, not a fresh source frame).
            return encoded, None, None, False
        with self._lock:
            if self._latest_frame is None or self._latest_frame_id is None:
                raise UnavailableError("no camera frame available")
            now = self._monotonic()
            self._purge_leases_locked(now, keep_gone=False)
            freshness_limit = float(
                self.settings.camera.manual_frame_max_age_seconds
            )
            frame_age = (
                None
                if self._latest_frame_mono is None
                else max(0.0, now - self._latest_frame_mono)
            )
            source_frame_id = self._latest_frame_id
            generation_current = (
                self._latest_frame_generation is not None
                and self._latest_frame_generation == self._capture_generation
            )
            stale_reason: str | None = None
            if self._stop_event.is_set():
                stale_reason = "camera is not running"
            elif not self._camera_connected or not generation_current:
                stale_reason = "camera frame is stale or disconnected; refresh preview"
            elif frame_age is None or frame_age > freshness_limit:
                stale_reason = "camera frame is stale or disconnected; refresh preview"
            if lease_ttl is not None and stale_reason is not None:
                if stale_reason == "camera is not running":
                    raise UnavailableError(stale_reason)
                raise ConflictError(stale_reason)
            if lease_ttl is None and stale_reason == "camera is not running":
                # A stopped service never serves a cached preview.
                raise UnavailableError(stale_reason)
            frame = self._latest_frame.copy()
            detections = list(self._latest_detections)
            poses = list(self._latest_poses)
            lease_id: int | None = None
            created_ttl: float | None = None
            stale = stale_reason is not None
            source_frame_mono = self._latest_frame_mono
            source_frame_generation = self._latest_frame_generation
            source_detections = list(self._latest_detections)
            source_poses = list(self._latest_poses)
            if lease_ttl is not None:
                lease = self._create_lease_locked(
                    frame,
                    source_frame_id,
                    self._capture_generation,
                    lease_ttl,
                    now,
                )
                lease_id = lease.lease_id
                created_ttl = lease_ttl
            if variant != "raw" and lease_ttl is None:
                # Determine the calibration revision without holding a second
                # deep copy while encoding; the store has its own validated
                # mtime/size cache.
                try:
                    rois_for_key = self.store.snapshot().get("current")
                    calibration_version = (
                        int(rois_for_key.get("version", 0))
                        if isinstance(rois_for_key, Mapping)
                        else -1
                    )
                except (StoreError, TypeError, ValueError):
                    rois_for_key = None
                    calibration_version = -2
                cache_key = (
                    variant,
                    source_frame_id,
                    source_frame_mono,
                    source_frame_generation,
                    json.dumps(rois_for_key, sort_keys=True, default=str),
                    tuple(source_detections),
                    tuple(source_poses),
                    stale,
                )
                # The cache key includes every rendered input.  Invalidate it
                # eagerly when calibration changes so a same-named file/frame
                # after a manual edit can never serve an older overlay.
                if getattr(self, "_preview_cache_calibration", None) != calibration_version:
                    self._preview_cache.clear()
                    self._preview_cache_calibration = calibration_version
                cached = self._preview_cache.get(cache_key)
                if cached is not None:
                    return cached + (stale,)
        if variant != "raw":
            rois: Mapping[str, Any] | None = None
            try:
                snapshot = self.store.snapshot()
                rois = snapshot.get("current")
            except StoreError:
                rois = None
            frame = self._draw_overlay(frame, rois, detections, poses)
        encoded = _encode_jpeg(frame, 85)
        if encoded is None:
            raise UnavailableError("camera frame could not be encoded")
        if cache_key is not None:
            self._preview_cache.clear()
            self._preview_cache[cache_key] = (encoded, None, None)
        # For non-lease previews the header identifies the captured source
        # frame; only leased previews return a unique edit-lease id.
        preview_frame_id = lease_id if lease_id is not None else source_frame_id
        return encoded, preview_frame_id, created_ttl, stale

    def get_preview_with_frame(
        self,
        variant: str = "current",
        proposal_id: str | None = None,
        lease_seconds: float | None = None,
    ) -> tuple[bytes, int | None]:
        jpeg, frame_id, _ttl, _stale = self.get_preview_with_lease(
            variant, proposal_id, lease_seconds
        )
        return jpeg, frame_id

    def get_preview(self, variant: str = "current", proposal_id: str | None = None) -> bytes:
        return self.get_preview_with_lease(variant, proposal_id)[0]

    @staticmethod
    def _draw_overlay(
        frame: np.ndarray,
        rois: Mapping[str, Any] | None,
        detections: list[Detection],
        poses: list[PoseObservation],
    ) -> np.ndarray:
        canvas = frame.copy()
        height, width = canvas.shape[:2]

        def point(x: float, y: float) -> tuple[int, int]:
            px = int(round(min(1.0, max(0.0, x)) * (width - 1)))
            py = int(round(min(1.0, max(0.0, y)) * (height - 1)))
            return px, py

        def draw_roi(roi: Any, color: tuple[int, int, int], label: str) -> None:
            if not isinstance(roi, (list, tuple)) or len(roi) != 4:
                return
            x0, y0, x1, y1 = (float(v) for v in roi)
            p0 = point(x0, y0)
            p1 = point(x1, y1)
            cv2.rectangle(canvas, p0, p1, color, 2)
            cv2.putText(
                canvas,
                label,
                (p0[0] + 3, max(12, p0[1] + 16)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.5,
                color,
                1,
                cv2.LINE_AA,
            )

        if isinstance(rois, Mapping):
            bed = rois.get("bed_roi")
            if bed is not None:
                draw_roi(bed, (255, 128, 0), "bed")
            draw_roi(rois.get("person_roi"), (0, 255, 0), "person_roi")
            other = rois.get("other_person_roi")
            if other is not None:
                draw_roi(other, (255, 0, 255), "other_person")
            sofa = rois.get("sofa_roi")
            if sofa is not None:
                draw_roi(sofa, (255, 0, 0), "sofa")
        for pose in poses:
            for x, y, score in pose.keypoints:
                if score >= KEYPOINT_MIN_SCORE:
                    cv2.circle(canvas, point(x, y), 2, (255, 255, 0), -1)
        for detection in detections:
            p0 = point(detection.bbox[0], detection.bbox[1])
            p1 = point(detection.bbox[2], detection.bbox[3])
            cv2.rectangle(canvas, p0, p1, (0, 255, 255), 1)
            cv2.putText(
                canvas,
                f"person {detection.confidence:.2f}",
                (p0[0] + 2, max(12, p0[1] - 4)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.45,
                (0, 255, 255),
                1,
                cv2.LINE_AA,
            )
        return canvas

    # ------------------------------------------------------------------ caption
    def caption_clip(
        self,
        video_bytes: bytes,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> dict[str, Any]:
        if self._caption_client is None:
            raise UnavailableError("caption API is not configured")
        if not isinstance(video_bytes, (bytes, bytearray)) or not video_bytes:
            raise ValidationError("clip file is required")
        payload = bytes(video_bytes)
        if len(payload) > int(self.settings.vision.max_clip_bytes):
            raise PayloadTooLargeError("clip exceeds the size limit")
        for name, value in (("start_ms", start_ms), ("end_ms", end_ms)):
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value < 0
            ):
                raise ValidationError(f"{name} must be a non-negative integer")
        if start_ms is not None and end_ms is not None and end_ms <= start_ms:
            raise ValidationError("end_ms must be greater than start_ms")
        try:
            frames = self._clip_sampler(
                payload, start_ms, end_ms, int(self.settings.vision.max_clip_frames)
            )
        except ClipTooLargeError:
            raise PayloadTooLargeError("clip exceeds the size limit") from None
        except ClipError as exc:
            raise ValidationError(str(exc)) from None
        except Exception:
            raise ValidationError("clip could not be decoded") from None
        if not isinstance(frames, (list, tuple)) or not frames:
            raise ValidationError("clip could not be decoded")
        frames = list(frames)[:3]
        captions: list[str] = []
        for frame_bytes in frames:
            if not isinstance(frame_bytes, (bytes, bytearray)) or not frame_bytes:
                raise ValidationError("clip could not be decoded")
            try:
                text = self._caption_client.chat(
                    clip_caption_prompt(start_ms, end_ms), bytes(frame_bytes)
                )
            except (MissingApiKeyError, ApiConfigError):
                self._set_error("caption API is not configured")
                raise UnavailableError("caption API is not configured") from None
            except Exception as exc:
                LOGGER.warning("caption API failed (%s)", type(exc).__name__)
                self._set_error("caption API failed")
                raise UpstreamError("caption API failed") from None
            if not isinstance(text, str) or not text.strip():
                raise UpstreamError("caption API returned an empty caption")
            cleaned = " ".join(text.split())[:500]
            if cleaned not in captions:
                captions.append(cleaned)
        if not captions:
            raise UpstreamError("caption API returned an empty caption")
        return {"caption": " ".join(captions)[:1500], "frames": len(frames)}


def build_default_service(
    settings: ServiceSettings,
    *,
    environ: Mapping[str, str] | None = None,
    auto_start: bool = True,
) -> MonitorService:
    """Wire real (lazy) detectors, camera, vision client and NAS client."""

    import os

    from .camera import build_frame_source
    from .detector import build_detectors
    from .vision import build_vision_client

    env = os.environ if environ is None else environ
    store = CalibrationStore(
        settings.store,
        camera_id=settings.camera_id,
        reference_dir=settings.reference_dir,
        limits=settings.roi_limits,
        initial_auto_recalibrate=settings.auto_recalibrate,
    )
    detector, pose, device, degraded, note = build_detectors(settings)
    frame_source = build_frame_source(settings, env)
    try:
        caption_client = build_vision_client(settings, env)
    except Exception:
        caption_client = None
    nas_client = NasEventClient.from_settings(settings, env)
    nas_camera_id = str(env.get(settings.nas.camera_id_env, "") or "").strip() or None
    if nas_camera_id is not None and len(nas_camera_id) > 64:
        nas_camera_id = None
    service = MonitorService(
        settings,
        store,
        detector,
        pose,
        frame_source=frame_source,
        caption_client=caption_client,
        nas_client=nas_client,
        nas_camera_id=nas_camera_id,
        auto_start=auto_start,
    )
    service.device = device
    service.device_degraded = degraded
    service.device_note = note
    return service


__all__ = [
    "MonitorService",
    "build_default_service",
    "default_shift_detector_factory",
]
