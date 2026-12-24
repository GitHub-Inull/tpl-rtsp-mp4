"""Strict YAML configuration loading for the camera_watch prototype.

The loader maps a single YAML document onto settings shared by the ``watch``
and ``calibrate`` CLIs.  Unknown keys/sections, wrong types, non-finite or
out-of-range values are rejected; errors never include YAML snippets, source
credentials or full configured values.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml
from yaml.events import (
    AliasEvent,
    MappingEndEvent,
    MappingStartEvent,
    SequenceEndEvent,
    SequenceStartEvent,
)

from .api_client import (
    DEFAULT_API_KEY_ENV,
    DEFAULT_API_URL,
    DEFAULT_MODEL,
    VisionApiClient,
    VisionApiConfig,
    VisionApiError,
)
from .models import DEFAULT_ROI_LIMITS, MotionThresholds, RoiLimits

MAX_CONFIG_BYTES = 1_048_576
MAX_YAML_NODES = 10_000
MAX_YAML_DEPTH = 32


class SettingsError(ValueError):
    """Raised for unreadable, unsafe or invalid configuration; no values echoed."""


class CalibrationError(ValueError):
    """Base class for calibration input/parse errors."""


class CalibrationInputError(CalibrationError):
    pass


class CalibrationParseError(CalibrationError):
    pass


GRID_PATTERN = re.compile(r"\s*(\d+)\s*(?:[xX×]\s*(\d+))?\s*")


def _finite_number(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        return False


def _validate_grid_value(value: Any) -> None:
    if isinstance(value, bool):
        raise CalibrationInputError("grid size must be an integer or 'NxM'")
    if not isinstance(value, (int, str)) and hasattr(value, "rows") and hasattr(
        value, "cols"
    ):
        # Keep the public GridSpec object accepted (M9).
        rows, cols = value.rows, value.cols
        if (
            isinstance(rows, bool)
            or isinstance(cols, bool)
            or not isinstance(rows, int)
            or not isinstance(cols, int)
        ):
            raise CalibrationInputError("grid size must be an integer or 'NxM'")
    elif isinstance(value, int):
        rows = cols = value
    elif isinstance(value, str):
        match = GRID_PATTERN.fullmatch(value)
        if not match:
            raise CalibrationInputError("grid must look like 4 or 4x4")
        rows = int(match.group(1))
        cols = int(match.group(2)) if match.group(2) else rows
    else:
        raise CalibrationInputError("grid size must be an integer or 'NxM'")
    if not (2 <= rows <= 8 and 2 <= cols <= 8):
        raise CalibrationInputError("grid rows/columns must be between 2 and 8")


@dataclass
class CalibrationConfig:
    grid: "int | str" = 4
    min_confidence: float = 0.7
    min_consensus: int = 2
    min_iou: float = 0.5
    max_frames: int = 5
    limits: RoiLimits = DEFAULT_ROI_LIMITS
    deduplicate_frames: bool = True
    duplicate_mean_abs_threshold: float = 0.25

    def validate_schema(self) -> None:
        """Validate field types and single-field ranges (no cross fields)."""

        _validate_grid_value(self.grid)
        if not _finite_number(self.min_confidence) or not (
            0.0 <= self.min_confidence <= 1.0
        ):
            raise CalibrationInputError("min_confidence must be within [0, 1]")
        if (
            isinstance(self.min_consensus, bool)
            or not isinstance(self.min_consensus, int)
            or self.min_consensus < 1
        ):
            raise CalibrationInputError("min_consensus must be a positive integer")
        if not _finite_number(self.min_iou) or not (0.0 < self.min_iou <= 1.0):
            raise CalibrationInputError("min_iou must be within (0, 1]")
        if (
            isinstance(self.max_frames, bool)
            or not isinstance(self.max_frames, int)
            or self.max_frames < 1
        ):
            raise CalibrationInputError("max_frames must be a positive integer")
        if self.max_frames > 10:
            raise CalibrationInputError("max_frames above 10 is not supported")
        if not _finite_number(self.duplicate_mean_abs_threshold) or (
            self.duplicate_mean_abs_threshold < 0
        ):
            raise CalibrationInputError(
                "duplicate_mean_abs_threshold must be finite and >= 0"
            )
        try:
            self.limits.validate_schema()
        except ValueError as exc:
            raise CalibrationInputError(str(exc)) from None

    def validate(self) -> None:
        """Full validation, including cross-field calibration semantics."""

        self.validate_schema()
        if self.min_consensus > self.max_frames:
            raise CalibrationInputError("min_consensus must not exceed max_frames")
        try:
            self.limits.validate()
        except ValueError as exc:
            raise CalibrationInputError(str(exc)) from None


@dataclass
class WatchConfig:
    suspect_confirmations: int = 3
    auto_calibrate: bool = False
    calibration_cooldown_seconds: float = 300.0
    max_calibration_attempts: int = 3
    frame_buffer_size: int = 5
    min_calibration_frames: int = 3
    calibration_sample_max_age_seconds: float = 600.0
    dry_run: bool = False
    thresholds: MotionThresholds = field(default_factory=MotionThresholds)
    calibration: CalibrationConfig = field(default_factory=CalibrationConfig)
    min_frame_mean: float = 8.0
    max_frame_mean: float = 247.0
    min_frame_std: float = 8.0
    min_frame_sharpness: float = 5.0
    duplicate_ssim_threshold: float = 0.999
    background_mask_margin: float = 0.01

    def validate_schema(self) -> None:
        """Validate field types and single-field ranges (no cross fields)."""

        if (
            isinstance(self.suspect_confirmations, bool)
            or not isinstance(self.suspect_confirmations, int)
            or self.suspect_confirmations < 1
        ):
            raise ValueError("suspect_confirmations must be a positive integer")
        if not _finite_number(self.calibration_cooldown_seconds) or (
            self.calibration_cooldown_seconds < 0
        ):
            raise ValueError("calibration_cooldown_seconds must be finite and >= 0")
        if (
            isinstance(self.max_calibration_attempts, bool)
            or not isinstance(self.max_calibration_attempts, int)
            or self.max_calibration_attempts < 0
        ):
            raise ValueError("max_calibration_attempts must be a non-negative integer")
        if (
            isinstance(self.frame_buffer_size, bool)
            or not isinstance(self.frame_buffer_size, int)
            or self.frame_buffer_size < 1
        ):
            raise ValueError("frame_buffer_size must be a positive integer")
        if (
            isinstance(self.min_calibration_frames, bool)
            or not isinstance(self.min_calibration_frames, int)
            or self.min_calibration_frames < 1
        ):
            raise ValueError("min_calibration_frames must be a positive integer")
        if (
            not _finite_number(self.calibration_sample_max_age_seconds)
            or self.calibration_sample_max_age_seconds <= 0
        ):
            raise ValueError(
                "calibration_sample_max_age_seconds must be finite and positive"
            )
        for name in (
            "min_frame_mean",
            "max_frame_mean",
            "min_frame_std",
            "min_frame_sharpness",
        ):
            value = getattr(self, name)
            if not _finite_number(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")
        for name in ("min_frame_mean", "max_frame_mean", "min_frame_std"):
            if getattr(self, name) > 255.0:
                raise ValueError(f"{name} must be within [0, 255]")
        if self.min_frame_sharpness > 1_000_000.0:
            raise ValueError("min_frame_sharpness is unreasonably large")
        if not _finite_number(self.duplicate_ssim_threshold) or not (
            0.0 < self.duplicate_ssim_threshold <= 1.0
        ):
            raise ValueError("duplicate_ssim_threshold must be within (0, 1]")
        if not _finite_number(self.background_mask_margin) or not (
            0.0 <= self.background_mask_margin <= 0.5
        ):
            raise ValueError("background_mask_margin must be within [0, 0.5]")
        self.thresholds.validate_schema()
        self.calibration.validate_schema()

    def validate(self) -> None:
        """Full validation, including cross-field watch/calibration semantics."""

        self.validate_schema()
        if self.min_calibration_frames > self.frame_buffer_size:
            raise ValueError(
                "min_calibration_frames must not exceed frame_buffer_size"
            )
        if not (0.0 <= self.min_frame_mean < self.max_frame_mean <= 255.0):
            raise ValueError(
                "frame mean thresholds must satisfy 0 <= min < max <= 255"
            )
        self.thresholds.validate()
        self.calibration.validate()
        if self.min_calibration_frames < self.calibration.min_consensus:
            raise ValueError(
                "min_calibration_frames must be at least calibration.min_consensus"
            )


@dataclass
class Settings:
    """Effective settings shared by both CLIs (defaults < file < CLI)."""

    camera_id: str = "camera-1"
    store: str | None = None
    reference_dir: str | None = None
    references: list[str] = field(default_factory=list)
    source: str | None = None
    images: list[str] = field(default_factory=list)
    lighting: list[str] = field(default_factory=list)
    interval: float = 1.0
    once: bool = False
    dry_run: bool = False
    reconnect_attempts: int = 2
    operator: str = "manual"
    notes: str = ""
    watch: WatchConfig = field(default_factory=WatchConfig)
    calibration: CalibrationConfig = field(default_factory=CalibrationConfig)
    api: VisionApiConfig = field(default_factory=VisionApiConfig)

    def __post_init__(self) -> None:
        self.sync_watch()

    def sync_watch(self) -> None:
        """Keep WatchConfig's top-level-managed fields in sync."""

        self.watch.calibration = self.calibration
        self.watch.dry_run = self.dry_run


# ------------------------------------------------------------------------ YAML
class _ConfigYamlError(Exception):
    pass


class _StrictLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(loader, node, deep=False):
    mapping: dict[str, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise _ConfigYamlError()
        if key in mapping:
            raise _ConfigYamlError()
        mapping[key] = loader.construct_object(value_node, deep=True)
    return mapping


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)

TOP_LEVEL_KEYS = {
    "camera_id",
    "store",
    "reference_dir",
    "references",
    "source",
    "images",
    "lighting",
    "interval",
    "once",
    "dry_run",
    "reconnect_attempts",
    "operator",
    "notes",
    "watch",
    "calibration",
    "api",
}
ENV_SOURCE_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _validate_yaml_events(text: str) -> None:
    """Bound node count/depth and reject anchors/aliases before construction."""

    depth = 0
    count = 0
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            count += 1
            if count > MAX_YAML_NODES:
                raise _ConfigYamlError()
            if isinstance(event, AliasEvent) or getattr(event, "anchor", None) is not None:
                raise _ConfigYamlError()
            if isinstance(event, (MappingStartEvent, SequenceStartEvent)):
                depth += 1
                if depth > MAX_YAML_DEPTH:
                    raise _ConfigYamlError()
            elif isinstance(event, (MappingEndEvent, SequenceEndEvent)):
                depth -= 1
    except yaml.YAMLError as exc:
        raise _ConfigYamlError() from exc


def _read_yaml(path: Path) -> Any:
    try:
        with path.open("rb") as handle:
            payload = handle.read(MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        raise SettingsError("configuration file not found") from None
    except OSError:
        raise SettingsError("configuration file could not be read") from None
    if len(payload) > MAX_CONFIG_BYTES:
        raise SettingsError("configuration file is too large")
    try:
        text = payload.decode("utf-8")
    except UnicodeError:
        raise SettingsError("configuration file could not be read") from None
    try:
        _validate_yaml_events(text)
        return yaml.load(text, Loader=_StrictLoader)
    except _ConfigYamlError:
        raise SettingsError(
            "configuration structure is invalid (aliases, duplicate/non-string "
            "keys, or excessive depth/size)"
        ) from None
    except (yaml.YAMLError, RecursionError, ValueError, OverflowError):
        raise SettingsError("configuration file is not valid YAML") from None


def _is_url(value: str) -> bool:
    return "://" in value and bool(re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value))


def _resolve_local_path(value: Any, base_dir: Path, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"{name} must be a non-empty string path")
    if any(ord(char) < 32 for char in value):
        raise SettingsError(f"{name} contains control characters")
    if _is_url(value):
        raise SettingsError(f"{name} must be a local path, not a URL")
    path = Path(value)
    if not path.is_absolute():
        path = base_dir / path
    return str(path.resolve())


def _resolve_optional_path(value: Any, base_dir: Path, name: str) -> str | None:
    if value is None:
        return None
    return _resolve_local_path(value, base_dir, name)


def _resolve_path_list(value: Any, base_dir: Path, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise SettingsError(f"{name} must be a list of paths")
    paths: list[str] = []
    for item in value:
        paths.append(_resolve_local_path(item, base_dir, name))
    return paths


def _validate_source_syntax(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SettingsError("source must be a non-empty string")
    if value.startswith("env:"):
        name = value[4:].strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise SettingsError("source environment reference is invalid")
    else:
        # Reject malformed interpolation syntax (e.g. "${not-valid}" or an
        # unterminated "${") instead of treating it as a local path.
        without_valid = ENV_SOURCE_PATTERN.sub("", value)
        if "${" in without_valid:
            raise SettingsError("source environment reference is invalid")
    if any(ord(char) < 32 for char in value):
        raise SettingsError("source contains control characters")
    return value


def validate_source_syntax(value: Any) -> str:
    """Validate an already-effective source string (no environment lookup)."""

    return _validate_source_syntax(value)


def _expand_source_value(value: Any, env: Mapping[str, str]) -> str:
    value = _validate_source_syntax(value)
    if value.startswith("env:"):
        name = value[4:].strip()
        if name not in env:
            raise SettingsError(f"source environment variable {name} is not set")
        expanded = env[name]
    else:
        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in env:
                raise SettingsError(f"source environment variable {name} is not set")
            return env[name]

        expanded = ENV_SOURCE_PATTERN.sub(replace, value)
    if not expanded.strip():
        raise SettingsError("source is empty after environment expansion")
    if any(ord(char) < 32 for char in expanded):
        raise SettingsError("source contains control characters")
    return expanded


def _resolve_source(value: Any, base_dir: Path, env: Mapping[str, str]) -> str | None:
    if value is None:
        return None
    expanded = _expand_source_value(value, env)
    if _is_url(expanded):
        return expanded
    return _resolve_local_path(expanded, base_dir, "source")


# ----------------------------------------------------------------- type checks
def _require_mapping(value: Any, section: str) -> Mapping[str, Any]:
    if value is None or not isinstance(value, Mapping):
        raise SettingsError(f"{section} must be a mapping")
    return value


def _reject_unknown(values: Mapping[str, Any], allowed: set[str], section: str) -> None:
    if set(values) - allowed:
        # Do not echo arbitrary key names: they might themselves be secrets.
        raise SettingsError(f"unknown configuration key in {section}")


def _coerce_by_default(default: Any, value: Any, name: str) -> Any:
    if default is None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise SettingsError(f"{name} must be a string or null")
        return value
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise SettingsError(f"{name} must be a boolean")
        return value
    if isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, int):
            raise SettingsError(f"{name} must be an integer")
        if abs(value) > 10**18:
            raise SettingsError(f"{name} is out of range")
        return value
    if isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SettingsError(f"{name} must be a finite number")
        try:
            number = float(value)
        except OverflowError:
            raise SettingsError(f"{name} is out of range") from None
        if not math.isfinite(number):
            raise SettingsError(f"{name} must be a finite number")
        return number
    if isinstance(default, str):
        if not isinstance(value, str):
            raise SettingsError(f"{name} must be a string")
        return value
    raise SettingsError(f"{name} has an unsupported configuration type")


def _coerce_grid(value: Any, name: str) -> Any:
    try:
        _validate_grid_value(value)
    except CalibrationInputError as exc:
        raise SettingsError(str(exc)) from None
    return value


def _build_motion_thresholds(values: Any) -> MotionThresholds:
    data = _require_mapping(values, "watch.thresholds")
    _reject_unknown(
        data,
        {item.name for item in fields(MotionThresholds)},
        "watch.thresholds",
    )
    kwargs: dict[str, Any] = {}
    for item in fields(MotionThresholds):
        if item.name in data:
            kwargs[item.name] = _coerce_by_default(
                item.default, data[item.name], f"watch.thresholds.{item.name}"
            )
    config = MotionThresholds(**kwargs)
    try:
        config.validate_schema()
    except (ValueError, OverflowError) as exc:
        raise SettingsError(f"invalid thresholds: {exc}") from None
    return config


def _build_roi_limits(values: Any) -> RoiLimits:
    data = _require_mapping(values, "calibration.limits")
    _reject_unknown(
        data, {item.name for item in fields(RoiLimits)}, "calibration.limits"
    )
    kwargs: dict[str, Any] = {}
    for item in fields(RoiLimits):
        if item.name in data:
            kwargs[item.name] = _coerce_by_default(
                item.default, data[item.name], f"calibration.limits.{item.name}"
            )
    config = RoiLimits(**kwargs)
    try:
        config.validate_schema()
    except (ValueError, OverflowError) as exc:
        raise SettingsError(f"invalid calibration limits: {exc}") from None
    return config


def _build_calibration(values: Any) -> CalibrationConfig:
    data = _require_mapping(values, "calibration")
    _reject_unknown(
        data,
        {item.name for item in fields(CalibrationConfig)},
        "calibration",
    )
    kwargs: dict[str, Any] = {}
    for item in fields(CalibrationConfig):
        if item.name not in data:
            continue
        if item.name == "grid":
            kwargs[item.name] = _coerce_grid(
                data[item.name], f"calibration.{item.name}"
            )
        elif item.name == "limits":
            kwargs[item.name] = _build_roi_limits(data[item.name])
        else:
            kwargs[item.name] = _coerce_by_default(
                item.default, data[item.name], f"calibration.{item.name}"
            )
    config = CalibrationConfig(**kwargs)
    try:
        config.validate_schema()
    except (CalibrationError, ValueError, OverflowError) as exc:
        raise SettingsError(f"invalid calibration configuration: {exc}") from None
    return config


def _build_watch(values: Any, calibration: CalibrationConfig) -> WatchConfig:
    data = _require_mapping(values, "watch")
    allowed = {item.name for item in fields(WatchConfig)} - {"calibration", "dry_run"}
    _reject_unknown(data, allowed, "watch")
    kwargs: dict[str, Any] = {"calibration": calibration}
    for item in fields(WatchConfig):
        if item.name in {"calibration", "dry_run", "thresholds"}:
            continue
        if item.name in data:
            kwargs[item.name] = _coerce_by_default(
                item.default, data[item.name], f"watch.{item.name}"
            )
    kwargs["thresholds"] = _build_motion_thresholds(data.get("thresholds", {}))
    config = WatchConfig(**kwargs)
    try:
        config.validate_schema()
    except (CalibrationError, ValueError, OverflowError) as exc:
        raise SettingsError(f"invalid watch configuration: {exc}") from None
    return config


def validate_api_config(config: VisionApiConfig) -> None:
    """Validate the final effective API config (no key read, no network)."""

    try:
        VisionApiClient(config)
    except (VisionApiError, OverflowError) as exc:
        raise SettingsError(f"invalid API configuration: {exc}") from None


def _build_api(
    values: Any,
    env: Mapping[str, str],
    api_overrides: Mapping[str, Any] | None = None,
) -> VisionApiConfig:
    data = _require_mapping(values, "api")
    _reject_unknown(
        data, {item.name for item in fields(VisionApiConfig)}, "api"
    )
    # Preserve the pre-config behaviour: these three API fields had
    # environment-variable defaults.  A config file overrides them; CLI
    # overrides are applied before the final effective API is validated.
    kwargs: dict[str, Any] = {
        "url": env.get("CAMERA_WATCH_API_URL", DEFAULT_API_URL),
        "model": env.get("CAMERA_WATCH_MODEL", DEFAULT_MODEL),
        "api_key_env": env.get("CAMERA_WATCH_API_KEY_ENV", DEFAULT_API_KEY_ENV),
    }
    defaults = {item.name: item.default for item in fields(VisionApiConfig)}
    for item in fields(VisionApiConfig):
        if item.name in data:
            kwargs[item.name] = _coerce_by_default(
                item.default, data[item.name], f"api.{item.name}"
            )
    if api_overrides:
        for key, value in api_overrides.items():
            if key not in defaults:
                raise SettingsError("unknown API override field")
            kwargs[key] = _coerce_by_default(defaults[key], value, f"api.{key}")
    return VisionApiConfig(**kwargs)


def _build_settings(
    data: Mapping[str, Any],
    base_dir: Path,
    env: Mapping[str, str],
    *,
    resolve_source: bool = True,
    api_overrides: Mapping[str, Any] | None = None,
    validate_api: bool = True,
    validate_lighting_pair: bool = False,
) -> Settings:
    _reject_unknown(data, TOP_LEVEL_KEYS, "top-level")

    def scalar_string(name: str, default: str, *, allow_empty: bool = False) -> str:
        value = data.get(name, default)
        if not isinstance(value, str):
            raise SettingsError(f"{name} must be a string")
        if not allow_empty and not value.strip():
            raise SettingsError(f"{name} must not be empty")
        return value

    camera_id = scalar_string("camera_id", "camera-1")
    operator = scalar_string("operator", "manual")
    notes = scalar_string("notes", "", allow_empty=True)
    interval = data.get("interval", 1.0)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise SettingsError("interval must be a finite number")
    try:
        interval = float(interval)
    except OverflowError:
        raise SettingsError("interval is out of range") from None
    if not math.isfinite(interval) or interval < 0:
        raise SettingsError("interval must be a finite number >= 0")
    once = data.get("once", False)
    if not isinstance(once, bool):
        raise SettingsError("once must be a boolean")
    dry_run = data.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise SettingsError("dry_run must be a boolean")
    reconnect_attempts = data.get("reconnect_attempts", 2)
    if isinstance(reconnect_attempts, bool) or not isinstance(reconnect_attempts, int):
        raise SettingsError("reconnect_attempts must be an integer")
    if not (0 <= reconnect_attempts <= 10):
        raise SettingsError("reconnect_attempts must be between 0 and 10")

    store = _resolve_optional_path(data.get("store"), base_dir, "store")
    reference_dir = _resolve_optional_path(
        data.get("reference_dir"), base_dir, "reference_dir"
    )
    references = _resolve_path_list(data.get("references"), base_dir, "references")
    images = _resolve_path_list(data.get("images"), base_dir, "images")
    raw_lighting = data.get("lighting")
    if raw_lighting is None:
        lighting: list[str] = []
    elif not isinstance(raw_lighting, list):
        raise SettingsError("lighting must be a list of strings")
    else:
        lighting = []
        for label in raw_lighting:
            if not isinstance(label, str) or not label.strip():
                raise SettingsError("lighting must be a list of non-empty strings")
            lighting.append(label)
    if (
        validate_lighting_pair
        and lighting
        and len(lighting) != len(images)
    ):
        raise SettingsError("lighting must match images in count")
    if resolve_source:
        source = _resolve_source(data.get("source"), base_dir, env)
    else:
        raw_source = data.get("source")
        if raw_source is not None:
            _validate_source_syntax(raw_source)
        source = raw_source

    calibration = _build_calibration(data.get("calibration", {}))
    watch = _build_watch(data.get("watch", {}), calibration)
    api = _build_api(data.get("api", {}), env, api_overrides)
    settings = Settings(
        camera_id=camera_id,
        store=store,
        reference_dir=reference_dir,
        references=references,
        source=source,
        images=images,
        lighting=lighting,
        interval=interval,
        once=once,
        dry_run=dry_run,
        reconnect_attempts=reconnect_attempts,
        operator=operator,
        notes=notes,
        watch=watch,
        calibration=calibration,
        api=api,
    )
    if validate_api:
        validate_api_config(settings.api)
    return settings


def load_settings(
    path: str | os.PathLike[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    resolve_source: bool = True,
    api_overrides: Mapping[str, Any] | None = None,
    validate_api: bool | None = None,
    validate_lighting_pair: bool = False,
) -> Settings:
    """Load settings from an optional YAML file; no path returns defaults.

    ``validate_api`` controls the final effective API combination (URL,
    authority/port, env-var name, limits).  YAML field types are always
    checked.  For a config file the default is to validate; with no config
    file (only environment defaults) validation is deferred to the caller
    because the API may not be used.  CLI callers explicitly choose whether
    the final merged API is actually used.
    """

    if path is None:
        env = os.environ if environ is None else environ
        settings = Settings(api=_build_api({}, env, api_overrides))
        if bool(validate_api):
            validate_api_config(settings.api)
        return settings
    config_path = Path(path)
    data = _read_yaml(config_path)
    if data is None:
        data = {}
    if not isinstance(data, Mapping):
        raise SettingsError("configuration root must be a mapping")
    base_dir = config_path.resolve().parent
    return _build_settings(
        data,
        base_dir,
        os.environ if environ is None else environ,
        resolve_source=resolve_source,
        api_overrides=api_overrides,
        validate_api=True if validate_api is None else validate_api,
        validate_lighting_pair=validate_lighting_pair,
    )


__all__ = [
    "CalibrationConfig",
    "CalibrationError",
    "CalibrationInputError",
    "CalibrationParseError",
    "Settings",
    "SettingsError",
    "TOP_LEVEL_KEYS",
    "VisionApiConfig",
    "WatchConfig",
    "load_settings",
    "validate_api_config",
    "validate_source_syntax",
]
