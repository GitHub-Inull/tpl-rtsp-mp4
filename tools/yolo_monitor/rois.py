"""Normalised ROI validation for bed / main person / other person / sofa.

ROIs are ``[x0, y0, x1, y1]`` in normalised image coordinates with
``0 <= x0 < x1 <= 1`` and ``0 <= y0 < y1 <= 1``.  There is deliberately no
``door_roi`` in this schema.

``bed_roi`` is the default/secondary area and ``sofa_roi`` is the optional
alternative area.  Exactly one of them is the *effective* area of a
calibration: the one ``person_roi`` is mostly covered by (the main person is
on the sofa -> bed is the default for the person area; the person is on the
bed -> the sofa area is the default when available).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from tools.camera_watch.models import NormalizedRoi, roi_iou

ROI_KEYS = ("bed_roi", "person_roi", "other_person_roi", "sofa_roi")
AREA_KEYS = ("bed", "sofa")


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
    # Minimum fraction of person_roi that must be covered by ONE area: the
    # effective bed/sofa area (or, when a ledger only carries the other area,
    # by that area alone).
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


def effective_area(
    person: "NormalizedRoi | Sequence[float]",
    bed: "NormalizedRoi | Sequence[float] | None",
    sofa: "NormalizedRoi | Sequence[float] | None",
) -> str:
    """Return the area the main person region belongs to: ``bed`` or ``sofa``.

    The bed is the default: only a sofa that covers more of ``person_roi``
    than the bed does (strictly) makes the sofa the effective area.  When only
    one of the two areas exists it is always the effective one.
    """

    person_roi = _normalize_roi(person, "person_roi")
    bed_roi = _normalize_roi(bed, "bed_roi") if bed is not None else None
    sofa_roi = _normalize_roi(sofa, "sofa_roi") if sofa is not None else None
    if sofa_roi is None:
        return "bed"
    if bed_roi is None:
        return "sofa"
    bed_overlap = _intersection_area(person_roi, bed_roi) / person_roi.area
    sofa_overlap = _intersection_area(person_roi, sofa_roi) / person_roi.area
    # A tie keeps the bed: it is the default area.
    return "sofa" if sofa_overlap > bed_overlap + 1e-12 else "bed"


@dataclass(frozen=True)
class ValidatedRois:
    bed_roi: list[float] | None
    person_roi: list[float]
    other_person_roi: list[float] | None
    sofa_roi: list[float] | None = None
    effective_area: str = "bed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "bed_roi": list(self.bed_roi) if self.bed_roi is not None else None,
            "person_roi": list(self.person_roi),
            "other_person_roi": (
                list(self.other_person_roi)
                if self.other_person_roi is not None
                else None
            ),
            "sofa_roi": list(self.sofa_roi) if self.sofa_roi is not None else None,
            "effective_area": self.effective_area,
        }


def validate_calibration_rois(
    bed_roi: Any,
    person_roi: Any,
    other_person_roi: Any = None,
    limits: YoloRoiLimits | None = None,
    sofa_roi: Any = None,
    *,
    effective: str | None = None,
    require_coverage: bool = True,
) -> ValidatedRois:
    """Validate the bed/sofa/person/other quadruple as one coherent schema.

    ``bed_roi`` and ``sofa_roi`` are each optional but at least one of them is
    required.  ``require_coverage`` enforces that at least
    ``limits.min_person_bed_overlap`` (default 10 %) of ``person_roi`` is
    covered by the effective area; proposals pass ``False`` here because they
    are normalised by :func:`normalize_proposal_areas` first.
    """

    limits = limits or YoloRoiLimits()
    if effective is not None and effective not in AREA_KEYS:
        raise RoiValidationError("effective area must be bed or sofa")
    bed_box: NormalizedRoi | None = None
    if bed_roi is not None:
        bed_box = _normalize_roi(bed_roi, "bed_roi")
        _check_area("bed", bed_box, limits.bed_min_area, limits.bed_max_area)
    person = _normalize_roi(person_roi, "person_roi")
    _check_area("person", person, limits.person_min_area, limits.person_max_area)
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
        if bed_box is not None and roi_iou(other, bed_box) > float(limits.max_other_person_iou):
            raise RoiValidationError("other_person_roi overlaps bed_roi too much")
    sofa: NormalizedRoi | None = None
    if sofa_roi is not None:
        sofa = _normalize_roi(sofa_roi, "sofa_roi")
        _check_area("sofa", sofa, limits.sofa_min_area, limits.sofa_max_area)
    if bed_box is None and sofa is None:
        raise RoiValidationError(
            "bed_roi or sofa_roi is required (at least one area)"
        )
    if effective is None:
        effective = effective_area(person, bed_box, sofa)
    if effective == "bed" and bed_box is None:
        raise RoiValidationError("effective area bed requires bed_roi")
    if effective == "sofa" and sofa is None:
        raise RoiValidationError("effective area sofa requires sofa_roi")
    if require_coverage:
        if effective == "sofa":
            coverage = _intersection_area(person, sofa) / person.area
        else:
            coverage = _intersection_area(person, bed_box) / person.area
        if coverage + 1e-12 < float(limits.min_person_bed_overlap):
            raise RoiValidationError(
                f"person_roi must be at least {limits.min_person_bed_overlap:g} "
                f"covered by {effective}_roi (coverage {coverage:.3f})"
            )
    return ValidatedRois(
        bed_roi=bed_box.to_list() if bed_box is not None else None,
        person_roi=person.to_list(),
        other_person_roi=other.to_list() if other is not None else None,
        sofa_roi=sofa.to_list() if sofa is not None else None,
        effective_area=effective,
    )


def _coordinate_list(value: Any) -> list[float] | None:
    """Return four finite numbers for a box-shaped value, else ``None``."""

    if isinstance(value, NormalizedRoi):
        return value.to_list()
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        return None
    if len(value) != 4:
        return None
    numbers: list[float] = []
    for item in value:
        if not _finite_number(item):
            return None
        numbers.append(float(item))
    return numbers


def _intersection_fraction(person: NormalizedRoi, rect: Sequence[float]) -> float:
    """Fraction of ``person``'s area inside the normalised box ``rect``."""

    x0, y0, x1, y1 = (float(item) for item in rect)
    width = max(0.0, min(person.x1, x1) - max(person.x0, x0))
    height = max(0.0, min(person.y1, y1) - max(person.y0, y0))
    if person.area <= 0.0:
        return 0.0
    return width * height / person.area


def normalize_proposal_areas(
    bed_roi: Any,
    person_roi: Any,
    sofa_roi: Any,
    limits: YoloRoiLimits | None = None,
) -> tuple[Any, Any, Any]:
    """Make the area the main person lies in the proposal's effective area.

    A proposal names the single area the person is in (bed or sofa, never
    both as competing candidates): a person on the sofa yields ``bed_roi=None``
    and a sofa ROI; a person on the bed yields ``sofa_roi=None``.  When the
    model returned both areas, the area covering ``person_roi`` more (bed on
    a tie or when neither reaches the minimum coverage) is kept; malformed
    values fall through to normal validation.
    """

    limits = limits or YoloRoiLimits()
    bed = _coordinate_list(bed_roi)
    sofa = _coordinate_list(sofa_roi)
    person = _coordinate_list(person_roi)
    if bed is None or sofa is None or person is None:
        return bed_roi, person_roi, sofa_roi
    try:
        person_roi_value = NormalizedRoi(*person)
    except Exception:
        return bed_roi, person_roi, sofa_roi
    bed_overlap = _intersection_fraction(person_roi_value, bed)
    sofa_overlap = _intersection_fraction(person_roi_value, sofa)
    minimum = float(limits.min_person_bed_overlap)
    if sofa_overlap + 1e-12 >= minimum and sofa_overlap > bed_overlap + 1e-12:
        return None, person_roi, sofa_roi
    return bed_roi, person_roi, None


def effective_area_from_rois(
    rois: "Mapping[str, Any] | ValidatedRois | None",
) -> str:
    """Best-effort effective area for legacy ledgers without ``effective_area``."""

    if isinstance(rois, ValidatedRois):
        return rois.effective_area
    if not isinstance(rois, Mapping):
        return "bed"
    person = rois.get("person_roi")
    bed = rois.get("bed_roi")
    sofa = rois.get("sofa_roi")
    if sofa is None and bed is not None:
        return "bed"
    if bed is None and sofa is not None:
        return "sofa"
    try:
        return effective_area(person, bed, sofa)
    except RoiValidationError:
        return "bed"


def effective_area_roi(rois: "Mapping[str, Any] | None") -> list[float] | None:
    """Return the ROI of the calibration's effective area (bed or sofa)."""

    if not isinstance(rois, Mapping):
        return None
    if rois.get("effective_area") == "sofa":
        sofa = rois.get("sofa_roi")
        return list(sofa) if isinstance(sofa, (list, tuple)) else None
    if rois.get("effective_area") == "bed":
        bed = rois.get("bed_roi")
        return list(bed) if isinstance(bed, (list, tuple)) else None
    # Legacy ledger entry without effective_area: derive it.
    return effective_area_roi(
        {
            "bed_roi": rois.get("bed_roi"),
            "person_roi": rois.get("person_roi"),
            "sofa_roi": rois.get("sofa_roi"),
            "effective_area": effective_area_from_rois(rois),
        }
    )


__all__ = [
    "AREA_KEYS",
    "ROI_KEYS",
    "RoiValidationError",
    "ValidatedRois",
    "YoloRoiLimits",
    "center_inside",
    "effective_area",
    "effective_area_from_rois",
    "effective_area_roi",
    "normalize_proposal_areas",
    "overlap_fraction",
    "validate_calibration_rois",
]
