"""Shared data models and geometry helpers for the camera-watch prototype.

ROIs are always expressed in normalised image coordinates ``[x0, y0, x1, y1]``
with ``0 <= x0 < x1 <= 1`` and ``0 <= y0 < y1 <= 1``.  Everything in this
module is pure Python/NumPy so it can be tested without a camera or network.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from enum import Enum
from math import isfinite
import math
from typing import Any, Mapping, Sequence

import numpy as np


def _finite_number(value: Any) -> bool:
    try:
        return isfinite(float(value))
    except (OverflowError, TypeError, ValueError):
        return False


class RoiValidationError(ValueError):
    """Raised when an ROI, a homography or a warped ROI is not acceptable."""


@dataclass(frozen=True)
class RoiLimits:
    """Configurable sanity limits for bed/door ROIs.

    Defaults follow ``docs/camera-watch-contract.md``.  A deployment may relax
    ``max_bed_door_iou`` for a door that is adjacent to the bed, but the value
    must be explicit in that deployment's configuration.
    """

    bed_min_area: float = 0.02
    bed_max_area: float = 0.95
    door_min_area: float = 0.005
    door_max_area: float = 0.5
    max_bed_door_iou: float = 0.2
    warp_min_aspect_change: float = 0.25
    warp_max_aspect_change: float = 4.0

    def validate_schema(self) -> None:
        """Validate types and single-field ranges (no cross-field rules)."""

        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"ROI limit {item.name} must be numeric")
            if not _finite_number(value) or value < 0:
                raise ValueError(
                    f"ROI limit {item.name} must be finite and non-negative"
                )
        for name in (
            "bed_min_area",
            "bed_max_area",
            "door_min_area",
            "door_max_area",
        ):
            if getattr(self, name) > 1.0:
                raise ValueError(f"ROI limit {name} must be within [0, 1]")
        if not (0.0 <= self.max_bed_door_iou <= 1.0):
            raise ValueError("max_bed_door_iou must be within [0, 1]")
        if self.warp_min_aspect_change <= 0 or self.warp_max_aspect_change <= 0:
            raise ValueError("warp aspect limits must be positive")

    def validate(self) -> None:
        """Full validation, including cross-field area/aspect ordering."""

        self.validate_schema()
        if not (0.0 <= self.bed_min_area < self.bed_max_area <= 1.0):
            raise ValueError("bed area limits must satisfy 0 <= min < max <= 1")
        if not (0.0 <= self.door_min_area < self.door_max_area <= 1.0):
            raise ValueError("door area limits must satisfy 0 <= min < max <= 1")
        if not (0.0 < self.warp_min_aspect_change < self.warp_max_aspect_change):
            raise ValueError("warp aspect limits must satisfy 0 < min < max")


DEFAULT_ROI_LIMITS = RoiLimits()


@dataclass(frozen=True)
class NormalizedRoi:
    """Validated normalised rectangle."""

    x0: float
    y0: float
    x1: float
    y1: float

    def __post_init__(self) -> None:
        # Direct construction must not bypass the invariants enforced by
        # ``from_any``; callers may construct NormalizedRoi without validation.
        for value in (self.x0, self.y0, self.x1, self.y1):
            if isinstance(value, bool) or not isinstance(
                value, (int, float, np.integer, np.floating)
            ):
                raise RoiValidationError("ROI coordinates must be real numbers")
            if not isfinite(float(value)):
                raise RoiValidationError("ROI coordinates must be finite")
        if not (0.0 <= self.x0 < self.x1 <= 1.0) or not (
            0.0 <= self.y0 < self.y1 <= 1.0
        ):
            raise RoiValidationError(
                "ROI must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1"
            )

    def to_list(self) -> list[float]:
        return [float(self.x0), float(self.y0), float(self.x1), float(self.y1)]

    @classmethod
    def from_any(cls, value: "NormalizedRoi | Sequence[float]") -> "NormalizedRoi":
        if isinstance(value, cls):
            return value
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            raise RoiValidationError("ROI must be a sequence of four numbers")
        if len(value) != 4:
            raise RoiValidationError("ROI must contain exactly four numbers")
        numbers: list[float] = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, (int, float, np.integer, np.floating)):
                raise RoiValidationError("ROI coordinates must be real numbers")
            number = float(item)
            if not isfinite(number):
                raise RoiValidationError("ROI coordinates must be finite")
            numbers.append(number)
        x0, y0, x1, y1 = numbers
        if not (0.0 <= x0 < x1 <= 1.0) or not (0.0 <= y0 < y1 <= 1.0):
            raise RoiValidationError(
                "ROI must satisfy 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1"
            )
        return cls(x0=x0, y0=y0, x1=x1, y1=y1)

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def area(self) -> float:
        return self.width * self.height

    @property
    def aspect_ratio(self) -> float:
        return self.width / self.height


def _coerce_roi(value: "NormalizedRoi | Sequence[float]") -> NormalizedRoi:
    return NormalizedRoi.from_any(value)


def _area_bounds(kind: str, limits: RoiLimits) -> tuple[float, float]:
    if kind == "bed":
        return limits.bed_min_area, limits.bed_max_area
    if kind == "door":
        return limits.door_min_area, limits.door_max_area
    raise RoiValidationError(f"unknown ROI kind: {kind!r}")


def validate_roi(
    value: "NormalizedRoi | Sequence[float]",
    kind: str = "bed",
    limits: RoiLimits | None = None,
) -> NormalizedRoi:
    """Validate coordinate ordering and the kind-specific area range."""

    limits = limits or DEFAULT_ROI_LIMITS
    roi = _coerce_roi(value)
    minimum, maximum = _area_bounds(kind, limits)
    if not (minimum <= roi.area <= maximum):
        raise RoiValidationError(
            f"{kind} ROI area {roi.area:.6f} is outside [{minimum}, {maximum}]"
        )
    return roi


def roi_area(value: "NormalizedRoi | Sequence[float]") -> float:
    return _coerce_roi(value).area


def roi_iou(
    left: "NormalizedRoi | Sequence[float]",
    right: "NormalizedRoi | Sequence[float]",
) -> float:
    """Intersection-over-union of two normalised rectangles."""

    a = _coerce_roi(left)
    b = _coerce_roi(right)
    ix0 = max(a.x0, b.x0)
    iy0 = max(a.y0, b.y0)
    ix1 = min(a.x1, b.x1)
    iy1 = min(a.y1, b.y1)
    iw = max(0.0, ix1 - ix0)
    ih = max(0.0, iy1 - iy0)
    intersection = iw * ih
    if intersection <= 0.0:
        return 0.0
    union = a.area + b.area - intersection
    if union <= 0.0:
        return 0.0
    return float(intersection / union)


def validate_calibration_rois(
    bed: "NormalizedRoi | Sequence[float]",
    door: "NormalizedRoi | Sequence[float] | None" = None,
    limits: RoiLimits | None = None,
) -> tuple[NormalizedRoi, NormalizedRoi | None]:
    """Validate a bed ROI and an optional door ROI as a coherent pair."""

    limits = limits or DEFAULT_ROI_LIMITS
    bed_roi = validate_roi(bed, "bed", limits)
    door_roi = validate_roi(door, "door", limits) if door is not None else None
    if door_roi is not None:
        overlap = roi_iou(bed_roi, door_roi)
        if overlap > limits.max_bed_door_iou:
            raise RoiValidationError(
                f"bed and door ROIs overlap too much (IoU {overlap:.3f} > "
                f"{limits.max_bed_door_iou})"
            )
    return bed_roi, door_roi


def validate_homography(value: Any) -> np.ndarray:
    """Return a finite, orientation-preserving 3x3 homography.

    The matrix is normalised so ``H[2,2] == 1`` and must be safe to apply to
    the whole normalised frame:

    * no singular or reflected linear part (determinant <= 0 is rejected);
    * no projection pole inside or close to the picture: the affine
      denominator ``h20*x + h21*y + 1`` must stay clearly positive at all four
      corners of the unit square (its extrema are at the corners);
    * projective terms are limited to a stable camera range.
    """

    try:
        matrix = np.asarray(value, dtype=np.float64)
    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
        raise RoiValidationError("homography must be a 3x3 numeric matrix") from exc
    if matrix.shape != (3, 3):
        raise RoiValidationError("homography must be a 3x3 matrix")
    if not np.all(np.isfinite(matrix)):
        raise RoiValidationError("homography contains non-finite values")
    scale = float(matrix[2, 2])
    if abs(scale) < 1e-9:
        raise RoiValidationError("homography is degenerate (H[2,2] is zero)")
    matrix = matrix / scale
    # A projective term that is enormous makes normalised-coordinate warps
    # meaningless for a fixed camera; reject it instead of silently clipping.
    if float(np.max(np.abs(matrix[2, :2]))) > 1.0:
        raise RoiValidationError("homography is not a stable camera transform")
    determinant = float(
        matrix[0, 0] * matrix[1, 1] - matrix[0, 1] * matrix[1, 0]
    )
    if not math.isfinite(determinant) or determinant <= 1e-9:
        raise RoiValidationError(
            "homography is singular or mirrored (non-positive determinant)"
        )
    denominators = (
        1.0,
        1.0 + float(matrix[2, 0]),
        1.0 + float(matrix[2, 1]),
        1.0 + float(matrix[2, 0]) + float(matrix[2, 1]),
    )
    if min(denominators) <= 0.05:
        raise RoiValidationError(
            "homography has a projection pole inside or too close to the frame"
        )
    return matrix


def transform_points(
    homography: Any, points: Sequence[Sequence[float]] | np.ndarray
) -> np.ndarray:
    """Apply a homography to ``(x, y)`` points, refusing points at infinity."""

    matrix = validate_homography(homography)
    array = np.asarray(points, dtype=np.float64)
    if array.ndim != 2 or array.shape[1] != 2:
        raise RoiValidationError("points must have shape (N, 2)")
    homogeneous = np.concatenate(
        [array, np.ones((array.shape[0], 1), dtype=np.float64)], axis=1
    )
    projected = homogeneous @ matrix.T
    weights = projected[:, 2]
    if np.any(np.abs(weights) < 1e-9):
        raise RoiValidationError("homography maps a point to infinity")
    return projected[:, :2] / weights[:, None]


def warp_roi(
    roi: "NormalizedRoi | Sequence[float]",
    homography: Any,
    *,
    kind: str = "bed",
    limits: RoiLimits | None = None,
) -> list[float]:
    """Warp a normalised ROI through a homography and validate the result.

    The four corners are transformed, the axis-aligned bounding box of the
    transformed corners is returned.  A box that leaves the frame, contains
    points at infinity, has an invalid area or an implausible aspect ratio is
    rejected rather than clipped: clipping would silently hide a bad camera
    transform.
    """

    limits = limits or DEFAULT_ROI_LIMITS
    original = validate_roi(roi, kind, limits)
    corners = [
        [original.x0, original.y0],
        [original.x1, original.y0],
        [original.x1, original.y1],
        [original.x0, original.y1],
    ]
    transformed = transform_points(homography, corners)
    x0 = float(np.min(transformed[:, 0]))
    y0 = float(np.min(transformed[:, 1]))
    x1 = float(np.max(transformed[:, 0]))
    y1 = float(np.max(transformed[:, 1]))
    epsilon = 1e-7
    if x0 < -epsilon or y0 < -epsilon or x1 > 1.0 + epsilon or y1 > 1.0 + epsilon:
        raise RoiValidationError("warped ROI leaves the frame")
    x0 = min(1.0, max(0.0, x0))
    y0 = min(1.0, max(0.0, y0))
    x1 = min(1.0, max(0.0, x1))
    y1 = min(1.0, max(0.0, y1))
    warped = validate_roi([x0, y0, x1, y1], kind, limits)
    aspect_change = warped.aspect_ratio / original.aspect_ratio
    if not (
        limits.warp_min_aspect_change <= aspect_change <= limits.warp_max_aspect_change
    ):
        raise RoiValidationError(
            "warped ROI aspect ratio changed too much "
            f"(factor {aspect_change:.3f})"
        )
    return warped.to_list()


class WatchState(str, Enum):
    """State machine states from the contract."""

    VALID = "VALID"
    SUSPECT = "SUSPECT"
    INVALID = "INVALID"
    PENDING = "PENDING"


@dataclass
class MotionAssessment:
    """Result of comparing one current frame with one reference frame."""

    reliable: bool
    classification: str  # "small", "large", "suspect" or "inconclusive"
    translation: float = 0.0
    scale: float = 1.0
    rotation_deg: float = 0.0
    inliers: int = 0
    matches: int = 0
    inlier_ratio: float = 0.0
    h_inliers: int = 0
    affine_inliers: int = 0
    affine_inlier_ratio: float = 0.0
    ssim: float = 0.0
    reason: str = ""
    homography: list[list[float]] | None = None
    reference_index: int = -1

    @property
    def suspicious(self) -> bool:
        return self.classification in {"suspect", "large"}

    def to_dict(self, *, include_homography: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "reliable": self.reliable,
            "classification": self.classification,
            "translation": round(self.translation, 6),
            "scale": round(self.scale, 6),
            "rotation_deg": round(self.rotation_deg, 3),
            "inliers": self.inliers,
            "matches": self.matches,
            "inlier_ratio": round(self.inlier_ratio, 4),
            "h_inliers": self.h_inliers,
            "affine_inliers": self.affine_inliers,
            "affine_inlier_ratio": round(self.affine_inlier_ratio, 4),
            "ssim": round(self.ssim, 4),
            "reason": self.reason,
            "reference_index": self.reference_index,
        }
        if include_homography and self.homography is not None:
            payload["homography"] = self.homography
        return payload


@dataclass(frozen=True)
class MotionThresholds:
    """Thresholds for camera displacement classification.

    Translation is the displacement of the image centre divided by the frame
    diagonal (``sqrt(2)`` in normalised coordinates), as in the contract.
    """

    max_features: int = 1000
    min_good_matches: int = 12
    min_inliers: int = 10
    min_inlier_ratio: float = 0.25
    ratio_test: float = 0.75
    ransac_threshold: float = 0.005
    small_max_translation: float = 0.08
    small_min_scale: float = 0.92
    small_max_scale: float = 1.08
    small_max_rotation_deg: float = 4.0
    small_min_inlier_ratio: float = 0.25
    large_translation: float = 0.15
    large_min_scale: float = 0.85
    large_max_scale: float = 1.15
    large_rotation_deg: float = 8.0
    ssim_unreliable_threshold: float = 0.55
    # Reference/current sampling-space guards (see H1/H2 in the audit).
    aspect_ratio_tolerance: float = 0.02
    homography_affine_tolerance: float = 0.02
    min_inlier_x_span: float = 0.5
    min_inlier_y_span: float = 0.5
    min_occupied_cells: int = 4
    occupied_grid_rows: int = 3
    occupied_grid_cols: int = 3

    def validate_schema(self) -> None:
        """Validate types and single-field ranges (no cross-field rules)."""

        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"threshold {item.name} must be numeric")
            if not _finite_number(value) or value < 0:
                raise ValueError(
                    f"threshold {item.name} must be finite and non-negative"
                )
        for name in (
            "max_features",
            "min_good_matches",
            "min_inliers",
            "min_occupied_cells",
            "occupied_grid_rows",
            "occupied_grid_cols",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"threshold {name} must be an integer")
        if self.max_features < 1:
            raise ValueError("max_features must be positive")
        if self.min_good_matches < 1:
            raise ValueError("min_good_matches must be positive")
        if self.min_inliers < 1:
            raise ValueError("min_inliers must be positive")
        if not (0.0 < self.min_inlier_ratio <= 1.0):
            raise ValueError("min_inlier_ratio must be within (0, 1]")
        if not (0.0 < self.ransac_threshold):
            raise ValueError("ransac_threshold must be positive")
        if not (0.0 < self.small_min_inlier_ratio <= 1.0):
            raise ValueError("small_min_inlier_ratio must be within (0, 1]")
        if not (0.0 < self.aspect_ratio_tolerance <= 1.0):
            raise ValueError("aspect_ratio_tolerance must be within (0, 1]")
        for name in (
            "small_min_scale",
            "small_max_scale",
            "large_min_scale",
            "large_max_scale",
        ):
            if getattr(self, name) <= 0.0:
                raise ValueError(f"{name} must be positive")
        if not (0.0 < self.ratio_test < 1.0):
            raise ValueError("ratio_test must be within (0, 1)")
        if not (0.0 < self.ssim_unreliable_threshold <= 1.0):
            raise ValueError("ssim_unreliable_threshold must be within (0, 1]")
        if not (0.0 < self.min_inlier_x_span <= 1.0) or not (
            0.0 < self.min_inlier_y_span <= 1.0
        ):
            raise ValueError("inlier span thresholds must be within (0, 1]")
        if self.occupied_grid_rows < 1 or self.occupied_grid_cols < 1:
            raise ValueError("occupied grid dimensions must be positive")
        if self.min_occupied_cells < 1:
            raise ValueError("min_occupied_cells must be positive")
        if not (0.0 <= self.homography_affine_tolerance <= 1.0):
            raise ValueError("homography_affine_tolerance must be within [0, 1]")

    def validate(self) -> None:
        """Full validation, including cross-field threshold relations."""

        self.validate_schema()
        if not (self.small_min_scale < self.small_max_scale):
            raise ValueError("small scale thresholds are inconsistent")
        if not (self.large_min_scale < self.large_max_scale):
            raise ValueError("large scale thresholds are inconsistent")
        if (
            self.small_min_scale < self.large_min_scale
            or self.small_max_scale > self.large_max_scale
        ):
            raise ValueError("small scale thresholds must lie within large scale bounds")
        if self.small_max_translation > self.large_translation:
            raise ValueError("small_max_translation must not exceed large_translation")
        if self.small_max_rotation_deg > self.large_rotation_deg:
            raise ValueError(
                "small_max_rotation_deg must not exceed large_rotation_deg"
            )
        if self.min_occupied_cells > self.occupied_grid_rows * self.occupied_grid_cols:
            raise ValueError("min_occupied_cells must not exceed the grid cell count")


@dataclass
class CalibrationVersion:
    """One immutable calibration version (mirrors the config JSON entry)."""

    version: int
    bed_roi: list[float]
    door_roi: list[float] | None = None
    confidence: float = 0.0
    operator: str = "manual"
    source: str = "grid-api"
    created_at: str = ""
    reference: dict[str, Any] | None = None
    homography: list[list[float]] | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "bed_roi": list(self.bed_roi),
            "door_roi": list(self.door_roi) if self.door_roi is not None else None,
            "confidence": float(self.confidence),
            "operator": self.operator,
            "source": self.source,
            "created_at": self.created_at,
            "reference": dict(self.reference) if self.reference else None,
            "homography": self.homography,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "CalibrationVersion":
        return cls(
            version=int(payload["version"]),
            bed_roi=[float(v) for v in payload["bed_roi"]],
            door_roi=(
                [float(v) for v in payload["door_roi"]]
                if payload.get("door_roi") is not None
                else None
            ),
            confidence=float(payload.get("confidence", 0.0)),
            operator=str(payload.get("operator", "manual")),
            source=str(payload.get("source", "grid-api")),
            created_at=str(payload.get("created_at", "")),
            reference=(
                dict(payload["reference"])
                if isinstance(payload.get("reference"), Mapping)
                else None
            ),
            homography=payload.get("homography"),
            notes=str(payload.get("notes", "")),
        )


@dataclass
class WatchStatus:
    """Serializable snapshot of the watcher state."""

    state: WatchState = WatchState.VALID
    suspect_streak: int = 0
    calibration_attempts: int = 0
    last_reason: str = ""
    last_action: str = ""
    updated_at: str = field(default_factory=lambda: iso_utc(utc_now()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "suspect_streak": self.suspect_streak,
            "calibration_attempts": self.calibration_attempts,
            "last_reason": self.last_reason,
            "last_action": self.last_action,
            "updated_at": self.updated_at,
        }


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime | str | None = None) -> str:
    """Format a datetime as ISO-8601 UTC with a ``Z`` suffix.

    Strings are passed through unchanged so tests can inject fixed timestamps;
    naive datetimes are interpreted as UTC.
    """

    if value is None:
        value = utc_now()
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = [
    "CalibrationVersion",
    "DEFAULT_ROI_LIMITS",
    "MotionAssessment",
    "MotionThresholds",
    "NormalizedRoi",
    "RoiLimits",
    "RoiValidationError",
    "WatchState",
    "WatchStatus",
    "iso_utc",
    "roi_area",
    "roi_iou",
    "transform_points",
    "utc_now",
    "validate_calibration_rois",
    "validate_homography",
    "validate_roi",
    "warp_roi",
]
