"""YAML configuration for the YOLO monitoring service.

The file contains placeholders only: secrets (service token, camera RTSP URL,
NAS token, vision API key) are always read from environment variables named in
the file.  Unknown keys and invalid values are rejected with safe messages.
"""

from __future__ import annotations

import math
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

from .errors import ConfigError
from .rois import YoloRoiLimits

ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
REASONING_EFFORTS = frozenset({"none", "low", "medium", "high"})
DEVICE_PATTERN = re.compile(r"^(auto|cpu|cuda(?::\d{1,2})?)$")
CAMERA_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


@dataclass(frozen=True)
class ModelSettings:
    detector_path: str = "yolov8n.pt"
    pose_path: str = "yolov8n-pose.pt"
    device: str = "auto"
    confidence: float = 0.35
    pose_confidence: float = 0.3
    iou: float = 0.45
    image_size: int = 640


@dataclass(frozen=True)
class CameraSettings:
    loop_interval_seconds: float = 0.2
    reconnect_seconds: float = 2.0
    read_failures_before_reconnect: int = 3
    read_timeout_ms: int = 5000
    # Legacy field retained for config compatibility; manual calibration now
    # requires an explicit bounded frame lease instead of a latest-frame age.
    manual_frame_max_age_seconds: float = 5.0
    frame_lease_max_count: int = 8
    frame_lease_max_ttl_seconds: float = 30.0


@dataclass(frozen=True)
class ActivityWindowSettings:
    """Episode hysteresis settings that aggregate one person's action window.

    With ``enabled=true`` the activity window is a *strict* episode: formal
    events are only emitted once one type's real, metered evidence span reaches
    ``min_observed_seconds`` (never padded with ``min_event_duration_ms``).
    Silence, unknown frame gaps and stream gaps are not evidence, and a gap
    longer than ``max_evidence_gap_seconds`` starts a new evidence span.
    ``weak`` only extends an episode already started by strong motion or an
    other-person trigger; it never starts a standalone event.  Legacy fields on
    EventSettings remain the behaviour when ``enabled`` is explicitly disabled.
    """

    enabled: bool = True
    weak_motion_threshold: float = 0.35
    weak_confirm_frames: int = 2
    end_grace_seconds: float = 5.0
    cooldown_seconds: float = 5.0
    max_duration_seconds: float = 300.0
    min_event_duration_ms: int = 1000
    min_observed_seconds: float = 30.0
    max_evidence_gap_seconds: float = 5.0


@dataclass(frozen=True)
class MainTrackingSettings:
    """Short-lived identity matching for the calibrated main person.

    The detector has no cross-frame track ID.  Keeping the last main bbox and
    matching the next ROI-missed person against it prevents a main person who
    stands up and crosses an ROI boundary from being re-labelled as somebody
    else.  The event is explicit (main_person_leave_area), not inferred from
    caption text.
    """

    enabled: bool = False
    match_iou: float = 0.25
    match_distance: float = 0.15
    track_timeout_seconds: float = 5.0
    leave_area_confirm_frames: int = 2


@dataclass(frozen=True)
class EventSettings:
    bed_motion_confirm_frames: int = 2
    other_person_confirm_frames: int = 1
    duplicate_iou: float = 0.7
    person_roi_min_overlap: float = 0.3
    baseline_persons: int = 1
    bbox_center_threshold: float = 0.02
    bbox_area_threshold: float = 0.15
    keypoint_threshold: float = 0.015
    keypoint_min_visible: int = 3
    frame_diff_threshold: float = 0.04
    end_grace_seconds: float = 2.0
    cooldown_seconds: float = 30.0
    max_duration_seconds: float = 120.0
    min_event_duration_ms: int = 1
    activity_window: ActivityWindowSettings = field(default_factory=ActivityWindowSettings)
    main_tracking: MainTrackingSettings = field(default_factory=MainTrackingSettings)
    max_thumbnail_bytes: int = 2 * 1024 * 1024
    event_queue_maxsize: int = 32
    shutdown_flush_seconds: float = 5.0


@dataclass(frozen=True)
class NasSettings:
    api_url_env: str = "NAS_API_URL"
    api_token_env: str = "API_TOKEN"
    camera_id_env: str = "NAS_CAMERA_ID"
    timeout: float = 10.0
    max_retries: int = 2
    max_response_bytes: int = 65536


@dataclass(frozen=True)
class VisionSettings:
    url: str = "https://api.openai.com/v1/chat/completions"
    model: str = "gpt-4o-mini"
    api_key_env: str = "YOLO_VISION_API_KEY"
    timeout: float = 30.0
    max_retries: int = 2
    max_response_bytes: int = 1_048_576
    max_output_tokens: int = 600
    max_image_bytes: int = 8_388_608
    max_in_flight_requests: int = 1
    allow_http: bool = False
    reasoning_effort: str | None = "none"
    grid: int | str = 4
    max_clip_bytes: int = 33_554_432
    max_clip_frames: int = 3


@dataclass(frozen=True)
class ServiceSettings:
    camera_id: str = "camera2"
    stream_id: str = "camera2"
    event_camera_id: str = "camera1"
    store: str = "data/calibration.json"
    reference_dir: str = "data/refs"
    source: str = "env:YOLO_CAMERA_SOURCE"
    service_token_env: str = "YOLO_SERVICE_TOKEN"
    auto_recalibrate: bool = False
    models: ModelSettings = field(default_factory=ModelSettings)
    camera: CameraSettings = field(default_factory=CameraSettings)
    events: EventSettings = field(default_factory=EventSettings)
    roi_limits: YoloRoiLimits = field(default_factory=YoloRoiLimits)
    nas: NasSettings = field(default_factory=NasSettings)
    vision: VisionSettings = field(default_factory=VisionSettings)


TOP_LEVEL_KEYS = {
    "camera_id",
    "stream_id",
    "event_camera_id",
    "store",
    "reference_dir",
    "source",
    "service_token_env",
    "auto_recalibrate",
    "models",
    "camera",
    "events",
    "roi_limits",
    "nas",
    "vision",
}
MODEL_KEYS = {
    "detector_path",
    "pose_path",
    "device",
    "confidence",
    "pose_confidence",
    "iou",
    "image_size",
}
CAMERA_KEYS = {name for name in CameraSettings.__dataclass_fields__}
EVENT_KEYS = {name for name in EventSettings.__dataclass_fields__}
ACTIVITY_WINDOW_KEYS = {name for name in ActivityWindowSettings.__dataclass_fields__}
MAIN_TRACKING_KEYS = {name for name in MainTrackingSettings.__dataclass_fields__}
NAS_KEYS = {name for name in NasSettings.__dataclass_fields__}
VISION_KEYS = {name for name in VisionSettings.__dataclass_fields__}
ROI_LIMIT_KEYS = {name for name in YoloRoiLimits.__dataclass_fields__}


class _StrictLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(loader: _StrictLoader, node: yaml.MappingNode, deep=False):
    mapping: dict[str, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str) or key in mapping:
            raise ConfigError("configuration contains duplicate or non-string keys")
        mapping[key] = loader.construct_object(value_node, deep=True)
    return mapping


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError("configuration file could not be read") from exc
    try:
        data = yaml.load(text, Loader=_StrictLoader)
    except ConfigError:
        raise
    except yaml.YAMLError as exc:
        raise ConfigError("configuration file is not valid YAML") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError("configuration root must be a mapping")
    return data


def _section(values: Mapping[str, Any], name: str, allowed: set[str]) -> dict[str, Any]:
    raw = values.get(name, {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{name} must be a mapping")
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigError(f"{name} contains unknown keys")
    return dict(raw)


def _strict_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be a boolean")
    return value


def _strict_str(
    value: Any, name: str, *, allow_empty: bool = False, max_length: int = 512
) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a string")
    if not allow_empty and not value.strip():
        raise ConfigError(f"{name} must be a non-empty string")
    if len(value) > max_length or any(ord(char) < 32 for char in value):
        raise ConfigError(f"{name} is invalid")
    return value


def _env_name(value: Any, name: str) -> str:
    text = _strict_str(value, name, max_length=128).strip()
    if not ENV_NAME_PATTERN.fullmatch(text):
        raise ConfigError(f"{name} must be an environment variable name")
    return text


def _number(
    value: Any,
    name: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    minimum_exclusive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be a number")
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        raise ConfigError(f"{name} must be a finite number") from None
    if not math.isfinite(number):
        raise ConfigError(f"{name} must be a finite number")
    if minimum is not None:
        if minimum_exclusive and not number > minimum:
            raise ConfigError(f"{name} must be greater than {minimum}")
        if not minimum_exclusive and number < minimum:
            raise ConfigError(f"{name} must be at least {minimum}")
    if maximum is not None and number > maximum:
        raise ConfigError(f"{name} must be at most {maximum}")
    return number


def _integer(
    value: Any,
    name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be at most {maximum}")
    return value


def _grid_value(value: Any) -> int | str:
    if isinstance(value, bool):
        raise ConfigError("vision.grid must be an integer or 'NxM'")
    if isinstance(value, int):
        rows = cols = value
        if not (2 <= rows <= 8 and 2 <= cols <= 8):
            raise ConfigError("vision.grid dimensions must be between 2 and 8")
        return value
    if isinstance(value, str):
        match = re.fullmatch(r"\s*(\d+)\s*(?:[xX×]\s*(\d+))?\s*", value)
        if not match:
            raise ConfigError("vision.grid must be an integer or 'NxM'")
        rows = int(match.group(1))
        cols = int(match.group(2)) if match.group(2) else rows
        if not (2 <= rows <= 8 and 2 <= cols <= 8):
            raise ConfigError("vision.grid dimensions must be between 2 and 8")
        return value.strip()
    raise ConfigError("vision.grid must be an integer or 'NxM'")


def _resolve_local_path(value: Any, base: Path, name: str) -> str:
    text = _strict_str(value, name, max_length=1024).strip()
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        return str(candidate.resolve())
    except OSError as exc:
        raise ConfigError(f"{name} could not be resolved") from exc


def _validate_source_text(value: Any) -> str:
    text = _strict_str(value, "source", max_length=4096)
    if any(char.isspace() for char in text):
        # Environment references and URLs/paths never contain spaces.
        raise ConfigError("source is invalid")
    if text.startswith("env:"):
        var = text[4:]
        if not ENV_NAME_PATTERN.fullmatch(var):
            raise ConfigError("source environment variable name is invalid")
        return text
    if text.startswith("${") and text.endswith("}"):
        var = text[2:-1]
        if not ENV_NAME_PATTERN.fullmatch(var):
            raise ConfigError("source environment variable name is invalid")
        return text
    return text


def _build_models(raw: Mapping[str, Any]) -> ModelSettings:
    defaults = ModelSettings()
    values: dict[str, Any] = {
        "detector_path": _strict_str(
            raw.get("detector_path", defaults.detector_path),
            "models.detector_path",
            max_length=1024,
        ),
        "pose_path": _strict_str(
            raw.get("pose_path", defaults.pose_path),
            "models.pose_path",
            max_length=1024,
        ),
        "device": _strict_str(
            raw.get("device", defaults.device), "models.device", max_length=32
        ),
        "confidence": _number(
            raw.get("confidence", defaults.confidence),
            "models.confidence",
            minimum=0.0,
            maximum=1.0,
        ),
        "pose_confidence": _number(
            raw.get("pose_confidence", defaults.pose_confidence),
            "models.pose_confidence",
            minimum=0.0,
            maximum=1.0,
        ),
        "iou": _number(
            raw.get("iou", defaults.iou),
            "models.iou",
            minimum=0.0,
            maximum=1.0,
        ),
        "image_size": _integer(
            raw.get("image_size", defaults.image_size),
            "models.image_size",
            minimum=64,
            maximum=4096,
        ),
    }
    if not DEVICE_PATTERN.fullmatch(values["device"]):
        raise ConfigError("models.device must be auto, cpu or cuda:N")
    return ModelSettings(**values)


def _build_camera(raw: Mapping[str, Any]) -> CameraSettings:
    defaults = CameraSettings()
    return CameraSettings(
        loop_interval_seconds=_number(
            raw.get("loop_interval_seconds", defaults.loop_interval_seconds),
            "camera.loop_interval_seconds",
            minimum=0.0,
            maximum=60.0,
        ),
        reconnect_seconds=_number(
            raw.get("reconnect_seconds", defaults.reconnect_seconds),
            "camera.reconnect_seconds",
            minimum=0.0,
            maximum=300.0,
        ),
        read_failures_before_reconnect=_integer(
            raw.get(
                "read_failures_before_reconnect",
                defaults.read_failures_before_reconnect,
            ),
            "camera.read_failures_before_reconnect",
            minimum=1,
            maximum=100,
        ),
        read_timeout_ms=_integer(
            raw.get("read_timeout_ms", defaults.read_timeout_ms),
            "camera.read_timeout_ms",
            minimum=100,
            maximum=120_000,
        ),
        manual_frame_max_age_seconds=_number(
            raw.get(
                "manual_frame_max_age_seconds",
                defaults.manual_frame_max_age_seconds,
            ),
            "camera.manual_frame_max_age_seconds",
            minimum=0.0,
            maximum=3600.0,
            minimum_exclusive=True,
        ),
        frame_lease_max_count=_integer(
            raw.get("frame_lease_max_count", defaults.frame_lease_max_count),
            "camera.frame_lease_max_count",
            minimum=1,
            maximum=64,
        ),
        frame_lease_max_ttl_seconds=_number(
            raw.get(
                "frame_lease_max_ttl_seconds",
                defaults.frame_lease_max_ttl_seconds,
            ),
            "camera.frame_lease_max_ttl_seconds",
            minimum=0.0,
            maximum=3600.0,
            minimum_exclusive=True,
        ),
    )


def _build_activity_window(raw: Mapping[str, Any]) -> ActivityWindowSettings:
    defaults = ActivityWindowSettings()
    get = lambda name: raw.get(name, getattr(defaults, name))  # noqa: E731
    values = {
        "enabled": _strict_bool(get("enabled"), "events.activity_window.enabled"),
        "weak_motion_threshold": _number(
            get("weak_motion_threshold"),
            "events.activity_window.weak_motion_threshold",
            minimum=0.0,
            maximum=1.0,
            minimum_exclusive=True,
        ),
        "weak_confirm_frames": _integer(
            get("weak_confirm_frames"),
            "events.activity_window.weak_confirm_frames",
            minimum=1,
            maximum=100,
        ),
        "end_grace_seconds": _number(
            get("end_grace_seconds"),
            "events.activity_window.end_grace_seconds",
            minimum=0.0,
            maximum=3600.0,
        ),
        "cooldown_seconds": _number(
            get("cooldown_seconds"),
            "events.activity_window.cooldown_seconds",
            minimum=0.0,
            maximum=86_400.0,
        ),
        "max_duration_seconds": _number(
            get("max_duration_seconds"),
            "events.activity_window.max_duration_seconds",
            minimum=0.0,
            maximum=86_400.0,
            minimum_exclusive=True,
        ),
        "min_event_duration_ms": _integer(
            get("min_event_duration_ms"),
            "events.activity_window.min_event_duration_ms",
            minimum=1,
            maximum=60_000,
        ),
        "min_observed_seconds": _number(
            get("min_observed_seconds"),
            "events.activity_window.min_observed_seconds",
            minimum=0.0,
            maximum=86_400.0,
            minimum_exclusive=True,
        ),
        "max_evidence_gap_seconds": _number(
            get("max_evidence_gap_seconds"),
            "events.activity_window.max_evidence_gap_seconds",
            minimum=0.0,
            maximum=86_400.0,
            minimum_exclusive=True,
        ),
    }
    window = ActivityWindowSettings(**values)
    if window.enabled and window.min_observed_seconds < 30.0:
        raise ConfigError(
            "events.activity_window.min_observed_seconds must be at least 30 "
            "when activity_window.enabled is true"
        )
    if window.min_observed_seconds > window.max_duration_seconds:
        raise ConfigError(
            "events.activity_window.min_observed_seconds must not exceed "
            "max_duration_seconds"
        )
    if window.max_evidence_gap_seconds > window.min_observed_seconds:
        raise ConfigError(
            "events.activity_window.max_evidence_gap_seconds must not exceed "
            "min_observed_seconds"
        )
    if window.max_evidence_gap_seconds > window.end_grace_seconds:
        raise ConfigError(
            "events.activity_window.max_evidence_gap_seconds must not exceed "
            "end_grace_seconds"
        )
    return window


def _build_main_tracking(raw: Mapping[str, Any]) -> MainTrackingSettings:
    defaults = MainTrackingSettings()
    get = lambda name: raw.get(name, getattr(defaults, name))  # noqa: E731
    return MainTrackingSettings(
        enabled=_strict_bool(
            get("enabled"), "events.main_tracking.enabled"
        ),
        match_iou=_number(
            get("match_iou"),
            "events.main_tracking.match_iou",
            minimum=0.0,
            maximum=1.0,
        ),
        match_distance=_number(
            get("match_distance"),
            "events.main_tracking.match_distance",
            minimum=0.0,
            maximum=2.0,
        ),
        track_timeout_seconds=_number(
            get("track_timeout_seconds"),
            "events.main_tracking.track_timeout_seconds",
            minimum=0.0,
            maximum=3600.0,
        ),
        leave_area_confirm_frames=_integer(
            get("leave_area_confirm_frames"),
            "events.main_tracking.leave_area_confirm_frames",
            minimum=1,
            maximum=100,
        ),
    )


def _build_events(raw: Mapping[str, Any]) -> EventSettings:
    defaults = EventSettings()
    get = lambda name: raw.get(name, getattr(defaults, name))  # noqa: E731
    activity_raw = raw.get("activity_window", {})
    if activity_raw is None:
        activity_raw = {}
    if not isinstance(activity_raw, dict):
        raise ConfigError("events.activity_window must be a mapping")
    activity_unknown = set(activity_raw) - ACTIVITY_WINDOW_KEYS
    if activity_unknown:
        raise ConfigError("events.activity_window contains unknown keys")
    main_tracking_raw = raw.get("main_tracking", {})
    if main_tracking_raw is None:
        main_tracking_raw = {}
    if not isinstance(main_tracking_raw, dict):
        raise ConfigError("events.main_tracking must be a mapping")
    main_tracking_unknown = set(main_tracking_raw) - MAIN_TRACKING_KEYS
    if main_tracking_unknown:
        raise ConfigError("events.main_tracking contains unknown keys")
    events = EventSettings(
        bed_motion_confirm_frames=_integer(
            get("bed_motion_confirm_frames"),
            "events.bed_motion_confirm_frames",
            minimum=1,
            maximum=100,
        ),
        other_person_confirm_frames=_integer(
            get("other_person_confirm_frames"),
            "events.other_person_confirm_frames",
            minimum=1,
            maximum=100,
        ),
        duplicate_iou=_number(
            get("duplicate_iou"), "events.duplicate_iou", minimum=0.0, maximum=1.0
        ),
        person_roi_min_overlap=_number(
            get("person_roi_min_overlap"),
            "events.person_roi_min_overlap",
            minimum=0.0,
            maximum=1.0,
        ),
        baseline_persons=_integer(
            get("baseline_persons"), "events.baseline_persons", minimum=0, maximum=100
        ),
        bbox_center_threshold=_number(
            get("bbox_center_threshold"),
            "events.bbox_center_threshold",
            minimum=0.0,
            maximum=1.0,
            minimum_exclusive=True,
        ),
        bbox_area_threshold=_number(
            get("bbox_area_threshold"),
            "events.bbox_area_threshold",
            minimum=0.0,
            maximum=10.0,
            minimum_exclusive=True,
        ),
        keypoint_threshold=_number(
            get("keypoint_threshold"),
            "events.keypoint_threshold",
            minimum=0.0,
            maximum=1.0,
            minimum_exclusive=True,
        ),
        keypoint_min_visible=_integer(
            get("keypoint_min_visible"),
            "events.keypoint_min_visible",
            minimum=1,
            maximum=17,
        ),
        frame_diff_threshold=_number(
            get("frame_diff_threshold"),
            "events.frame_diff_threshold",
            minimum=0.0,
            maximum=1.0,
            minimum_exclusive=True,
        ),
        end_grace_seconds=_number(
            get("end_grace_seconds"),
            "events.end_grace_seconds",
            minimum=0.0,
            maximum=3600.0,
        ),
        cooldown_seconds=_number(
            get("cooldown_seconds"),
            "events.cooldown_seconds",
            minimum=0.0,
            maximum=86_400.0,
        ),
        max_duration_seconds=_number(
            get("max_duration_seconds"),
            "events.max_duration_seconds",
            minimum=0.0,
            maximum=86_400.0,
            minimum_exclusive=True,
        ),
        min_event_duration_ms=_integer(
            get("min_event_duration_ms"),
            "events.min_event_duration_ms",
            minimum=1,
            maximum=60_000,
        ),
        activity_window=_build_activity_window(activity_raw),
        main_tracking=_build_main_tracking(main_tracking_raw),
        max_thumbnail_bytes=_integer(
            get("max_thumbnail_bytes"),
            "events.max_thumbnail_bytes",
            minimum=1024,
            maximum=2 * 1024 * 1024,
        ),
        event_queue_maxsize=_integer(
            get("event_queue_maxsize"),
            "events.event_queue_maxsize",
            minimum=1,
            maximum=1000,
        ),
        shutdown_flush_seconds=_number(
            get("shutdown_flush_seconds"),
            "events.shutdown_flush_seconds",
            minimum=0.0,
            maximum=600.0,
        ),
    )
    if events.bed_motion_confirm_frames < 1 or events.other_person_confirm_frames < 1:
        raise ConfigError("event confirmation frame counts must be positive")
    return events


def _build_roi_limits(raw: Mapping[str, Any]) -> YoloRoiLimits:
    defaults = YoloRoiLimits()
    values = {
        name: _number(raw.get(name, getattr(defaults, name)), f"roi_limits.{name}")
        for name in ROI_LIMIT_KEYS
    }
    try:
        limits = YoloRoiLimits(**values)
        limits.validate()
    except ValueError as exc:
        raise ConfigError(str(exc)) from None
    return limits


def _build_nas(raw: Mapping[str, Any]) -> NasSettings:
    defaults = NasSettings()
    return NasSettings(
        api_url_env=_env_name(
            raw.get("api_url_env", defaults.api_url_env), "nas.api_url_env"
        ),
        api_token_env=_env_name(
            raw.get("api_token_env", defaults.api_token_env), "nas.api_token_env"
        ),
        camera_id_env=_env_name(
            raw.get("camera_id_env", defaults.camera_id_env), "nas.camera_id_env"
        ),
        timeout=_number(
            raw.get("timeout", defaults.timeout),
            "nas.timeout",
            minimum=0.0,
            maximum=600.0,
            minimum_exclusive=True,
        ),
        max_retries=_integer(
            raw.get("max_retries", defaults.max_retries),
            "nas.max_retries",
            minimum=0,
            maximum=10,
        ),
        max_response_bytes=_integer(
            raw.get("max_response_bytes", defaults.max_response_bytes),
            "nas.max_response_bytes",
            minimum=1,
            maximum=10_485_760,
        ),
    )


def _build_vision(raw: Mapping[str, Any]) -> VisionSettings:
    defaults = VisionSettings()
    get = lambda name: raw.get(name, getattr(defaults, name))  # noqa: E731
    allow_http = _strict_bool(get("allow_http"), "vision.allow_http")
    url = _strict_str(get("url"), "vision.url", max_length=2048)
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        raise ConfigError("vision.url is not a valid URL") from None
    if (
        any(ord(char) < 32 or char.isspace() for char in url)
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ConfigError("vision.url must be an http(s) URL without credentials")
    if parsed.scheme == "http" and not allow_http:
        raise ConfigError(
            "vision.url must use HTTPS unless vision.allow_http is true"
        )
    reasoning = get("reasoning_effort")
    if reasoning is not None:
        reasoning = _strict_str(reasoning, "vision.reasoning_effort", max_length=16)
        if reasoning not in REASONING_EFFORTS:
            raise ConfigError(
                "vision.reasoning_effort must be one of none, low, medium, high"
            )
    grid = _grid_value(get("grid"))
    max_clip_frames = _integer(
        get("max_clip_frames"), "vision.max_clip_frames", minimum=1, maximum=3
    )
    return VisionSettings(
        url=url,
        model=_strict_str(get("model"), "vision.model", max_length=256),
        api_key_env=_env_name(get("api_key_env"), "vision.api_key_env"),
        timeout=_number(
            get("timeout"),
            "vision.timeout",
            minimum=0.0,
            maximum=600.0,
            minimum_exclusive=True,
        ),
        max_retries=_integer(get("max_retries"), "vision.max_retries", minimum=0, maximum=10),
        max_response_bytes=_integer(
            get("max_response_bytes"),
            "vision.max_response_bytes",
            minimum=1,
            maximum=10_485_760,
        ),
        max_output_tokens=_integer(
            get("max_output_tokens"),
            "vision.max_output_tokens",
            minimum=1,
            maximum=32_768,
        ),
        max_image_bytes=_integer(
            get("max_image_bytes"),
            "vision.max_image_bytes",
            minimum=1,
            maximum=268_435_456,
        ),
        max_in_flight_requests=_integer(
            get("max_in_flight_requests"),
            "vision.max_in_flight_requests",
            minimum=1,
            maximum=16,
        ),
        allow_http=allow_http,
        reasoning_effort=reasoning,
        grid=grid,
        max_clip_bytes=_integer(
            get("max_clip_bytes"),
            "vision.max_clip_bytes",
            minimum=1024,
            maximum=536_870_912,
        ),
        max_clip_frames=max_clip_frames,
    )


def load_config(path: str | os.PathLike[str]) -> ServiceSettings:
    """Load and strictly validate a YOLO monitor YAML configuration."""

    config_path = Path(path).expanduser()
    try:
        config_path = config_path.resolve()
    except OSError as exc:
        raise ConfigError("configuration path could not be resolved") from exc
    if not config_path.is_file():
        raise ConfigError("configuration file does not exist")
    raw = _read_yaml(config_path)
    unknown = set(raw) - TOP_LEVEL_KEYS
    if unknown:
        raise ConfigError("configuration contains unknown top-level keys")
    base = config_path.parent

    camera_id = _strict_str(raw.get("camera_id", "camera2"), "camera_id", max_length=64)
    if not CAMERA_ID_PATTERN.fullmatch(camera_id):
        raise ConfigError("camera_id must contain only letters, digits, '.', '_' or '-'")
    stream_id = _strict_str(
        raw.get("stream_id", camera_id), "stream_id", max_length=64
    )
    if not CAMERA_ID_PATTERN.fullmatch(stream_id):
        raise ConfigError("stream_id must contain only letters, digits, '.', '_' or '-'")
    event_camera_id = _strict_str(
        raw.get("event_camera_id", "camera1"), "event_camera_id", max_length=64
    )
    if not CAMERA_ID_PATTERN.fullmatch(event_camera_id):
        raise ConfigError(
            "event_camera_id must contain only letters, digits, '.', '_' or '-'"
        )
    store = _resolve_local_path(
        raw.get("store", "data/calibration.json"), base, "store"
    )
    reference_dir = _resolve_local_path(
        raw.get("reference_dir", "data/refs"), base, "reference_dir"
    )
    source = _validate_source_text(raw.get("source", "env:YOLO_CAMERA_SOURCE"))
    service_token_env = _env_name(
        raw.get("service_token_env", "YOLO_SERVICE_TOKEN"), "service_token_env"
    )
    auto_recalibrate = _strict_bool(
        raw.get("auto_recalibrate", False), "auto_recalibrate"
    )

    return ServiceSettings(
        camera_id=camera_id,
        stream_id=stream_id,
        event_camera_id=event_camera_id,
        store=store,
        reference_dir=reference_dir,
        source=source,
        service_token_env=service_token_env,
        auto_recalibrate=auto_recalibrate,
        models=_build_models(_section(raw, "models", MODEL_KEYS)),
        camera=_build_camera(_section(raw, "camera", CAMERA_KEYS)),
        events=_build_events(_section(raw, "events", EVENT_KEYS)),
        roi_limits=_build_roi_limits(_section(raw, "roi_limits", ROI_LIMIT_KEYS)),
        nas=_build_nas(_section(raw, "nas", NAS_KEYS)),
        vision=_build_vision(_section(raw, "vision", VISION_KEYS)),
    )


def service_token(settings: ServiceSettings, environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    return str(env.get(settings.service_token_env, "") or "").strip()


def resolve_source(settings: ServiceSettings, environ: Mapping[str, str] | None = None) -> str | None:
    """Resolve ``source`` (literal or ``env:NAME``) without logging it."""

    env = os.environ if environ is None else environ
    raw = settings.source.strip()
    if raw.startswith("env:"):
        value = str(env.get(raw[4:], "") or "").strip()
        return value or None
    if raw.startswith("${") and raw.endswith("}"):
        value = str(env.get(raw[2:-1], "") or "").strip()
        return value or None
    return raw or None


def vision_configured(
    settings: ServiceSettings, environ: Mapping[str, str] | None = None
) -> bool:
    env = os.environ if environ is None else environ
    return bool(str(env.get(settings.vision.api_key_env, "") or "").strip())


def redact_source(source: Any) -> str:
    """Render a camera source without credentials, query strings or userinfo."""

    text = str(source)
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return "<source>"
    if parsed.scheme and "://" in text:
        host = parsed.hostname or "<host>"
        try:
            port = parsed.port
        except ValueError:
            port = None
        return f"{parsed.scheme}://{host}" + (f":{port}" if port else "")
    return Path(text).name or "<source>"


__all__ = [
    "CameraSettings",
    "ConfigError",
    "ActivityWindowSettings",
    "MainTrackingSettings",
    "EventSettings",
    "ModelSettings",
    "NasSettings",
    "ServiceSettings",
    "VisionSettings",
    "load_config",
    "redact_source",
    "resolve_source",
    "service_token",
    "vision_configured",
]
