"""Normalised ROI validation for bed / main person / other person / sofa.

ROIs are ``[x0, y0, x1, y1]`` in normalised image coordinates with
``0 <= x0 < x1 <= 1`` and ``0 <= y0 < y1 <= 1``.  There is deliberately no
``door_roi`` in this schema.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from tools.camera_watch.models import NormalizedRoi, roi_iou

ROI_KEYS = ("bed_roi", "person_roi", "other_person_roi", "sofa_roi")


class RoiValidationError(ValueError):
    """An ROI (or a set of ROIs) violates the schema; the message is safe."""


def _finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return False
    return number == number and number not in (float("inf"), float("-inf"))


@dataclass(frozen=True)
class YoloRoiLimits:
    bed_min_area: float = 0.02
    bed_max_area: float = 0.95
    person_min_area: float = 0.01
    person_max_area: float = 0.95
    other_person_min_area: float = 0.005
    other_person_max_area: float = 0.9
    sofa_min_area: float = 0.005
    sofa_max_area: float = 0.9
    min_person_bed_overlap: float = 0.1
    max_other_person_iou: float = 0.5

    def validate(self) -> None:
        pairs = (
            ("bed_min_area", "bed_max_area", self.bed_min_area, self.bed_max_area),
            (
                "person_min_area",
                "person_max_area",
                self.person_min_area,
                self.person_max_area,
            ),
            (
                "other_person_min_area",
                "other_person_max_area",
                self.other_person_min_area,
                self.other_person_max_area,
            ),
            ("sofa_min_area", "sofa_max_area", self.sofa_min_area, self.sofa_max_area),
        )
        for min_name, max_name, minimum, maximum in pairs:
            for name, value in ((min_name, minimum), (max_name, maximum)):
                if not _finite_number(value) or not (0.0 <= float(value) <= 1.0):
                    raise ValueError(f"{name} must be a finite number within [0, 1]")
            if not (0.0 <= float(minimum) < float(maximum) <= 1.0):
                raise ValueError(
                    f"{min_name}/{max_name} must satisfy 0 <= min < max <= 1"
                )
        if not _finite_number(self.min_person_bed_overlap) or not (
            0.0 <= float(self.min_person_bed_overlap) <= 1.0
        ):
            raise ValueError("min_person_bed_overlap must be within [0, 1]")
        if not _finite_number(self.max_other_person_iou) or not (
            0.0 <= float(self.max_other_person_iou) <= 1.0
        ):
            raise ValueError("max_other_person_iou must be within [0, 1]")


def _normalize_roi(value: Any, name: str) -> NormalizedRoi:
    if isinstance(value, NormalizedRoi):
        return value
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise RoiValidationError(f"{name} must be four numbers")
    try:
        return NormalizedRoi.from_any(value)
    except Exception as exc:  # RoiValidationError from the shared models
        raise RoiValidationError(f"{name} is invalid: {exc}") from None


def _check_area(kind: str, roi: NormalizedRoi, minimum: float, maximum: float) -> None:
    if not (float(minimum) <= roi.area <= float(maximum)):
        raise RoiValidationError(
            f"{kind} ROI area {roi.area:.4f} is outside [{minimum}, {maximum}]"
        )


def _intersection_area(left: NormalizedRoi, right: NormalizedRoi) -> float:
    width = max(0.0, min(left.x1, right.x1) - max(left.x0, right.x0))
    height = max(0.0, min(left.y1, right.y1) - max(left.y0, right.y0))
    return width * height


def overlap_fraction(
    inner: "NormalizedRoi | Sequence[float]", outer: "NormalizedRoi | Sequence[float]"
) -> float:
    """Fraction of ``inner``'s area covered by ``outer``."""

    a = _normalize_roi(inner, "inner")
    b = _normalize_roi(outer, "outer")
    if a.area <= 0.0:
        return 0.0
    return float(_intersection_area(a, b) / a.area)


def center_inside(
    roi: "NormalizedRoi | Sequence[float]", container: "NormalizedRoi | Sequence[float]"
) -> bool:
    a = _normalize_roi(roi, "roi")
    b = _normalize_roi(container, "container")
    cx = (a.x0 + a.x1) / 2.0
    cy = (a.y0 + a.y1) / 2.0
    return b.x0 <= cx <= b.x1 and b.y0 <= cy <= b.y1


@dataclass(frozen=True)
class ValidatedRois:
    bed_roi: list[float]
    person_roi: list[float]
    other_person_roi: list[float] | None
    sofa_roi: list[float] | None = None

    def to_dict(self) -> dict[str, list[float] | None]:
        return {
            "bed_roi": list(self.bed_roi),
            "person_roi": list(self.person_roi),
            "other_person_roi": (
                list(self.other_person_roi)
                if self.other_person_roi is not None
                else None
            ),
            "sofa_roi": list(self.sofa_roi) if self.sofa_roi is not None else None,
        }


def validate_calibration_rois(
    bed_roi: Any,
    person_roi: Any,
    other_person_roi: Any = None,
    limits: YoloRoiLimits | None = None,
    sofa_roi: Any = None,
) -> ValidatedRois:
    """Validate the full bed/person/other triple as one coherent schema."""

    limits = limits or YoloRoiLimits()
    bed = _normalize_roi(bed_roi, "bed_roi")
    person = _normalize_roi(person_roi, "person_roi")
    _check_area("bed", bed, limits.bed_min_area, limits.bed_max_area)
    _check_area("person", person, limits.person_min_area, limits.person_max_area)
    overlap = _intersection_area(person, bed) / person.area
    if overlap + 1e-12 < float(limits.min_person_bed_overlap):
        raise RoiValidationError(
            "person_roi and bed_roi overlap too little "
            f"(coverage {overlap:.3f} < {limits.min_person_bed_overlap})"
        )
    other: NormalizedRoi | None = None
    if other_person_roi is not None:
        other = _normalize_roi(other_person_roi, "other_person_roi")
        _check_area(
            "other_person",
            other,
            limits.other_person_min_area,
            limits.other_person_max_area,
        )
        if roi_iou(other, person) > float(limits.max_other_person_iou):
            raise RoiValidationError(
                "other_person_roi overlaps person_roi too much"
            )
        if roi_iou(other, bed) > float(limits.max_other_person_iou):
            raise RoiValidationError("other_person_roi overlaps bed_roi too much")
    sofa: NormalizedRoi | None = None
    if sofa_roi is not None:
        sofa = _normalize_roi(sofa_roi, "sofa_roi")
        _check_area("sofa", sofa, limits.sofa_min_area, limits.sofa_max_area)
    return ValidatedRois(
        bed_roi=bed.to_list(),
        person_roi=person.to_list(),
        other_person_roi=other.to_list() if other is not None else None,
        sofa_roi=sofa.to_list() if sofa is not None else None,
    )


__all__ = [
    "ROI_KEYS",
    "RoiValidationError",
    "ValidatedRois",
    "YoloRoiLimits",
    "center_inside",
    "overlap_fraction",
    "validate_calibration_rois",
]
