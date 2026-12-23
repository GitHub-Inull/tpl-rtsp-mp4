"""Tests for ROI/homography models used by the camera-watch prototype."""

from __future__ import annotations

import math

import numpy as np
import pytest

from tools.camera_watch.models import (
    DEFAULT_ROI_LIMITS,
    CalibrationVersion,
    MotionThresholds,
    NormalizedRoi,
    RoiLimits,
    RoiValidationError,
    WatchState,
    iso_utc,
    roi_area,
    roi_iou,
    transform_points,
    validate_calibration_rois,
    validate_homography,
    validate_roi,
    warp_roi,
)

IDENTITY = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]


def translation(dx: float, dy: float) -> list[list[float]]:
    return [[1.0, 0.0, dx], [0.0, 1.0, dy], [0.0, 0.0, 1.0]]


def test_validate_roi_accepts_valid_bed_and_returns_coerced_values():
    roi = validate_roi([0.1, 0.2, 0.9, 0.9], "bed")
    assert isinstance(roi, NormalizedRoi)
    assert roi.to_list() == [0.1, 0.2, 0.9, 0.9]
    assert roi.area == pytest.approx(0.56)
    assert roi.aspect_ratio == pytest.approx(0.8 / 0.7)


@pytest.mark.parametrize(
    "value",
    [
        [0.5, 0.2, 0.4, 0.8],  # x0 >= x1
        [0.1, 0.8, 0.9, 0.7],  # y0 >= y1
        [-0.01, 0.2, 0.5, 0.8],
        [0.1, 0.2, 1.01, 0.8],
        [0.1, 0.2, 0.5],
        [0.1, 0.2, 0.5, 0.8, 0.9],
        "0.1,0.2,0.5,0.8",
        [float("nan"), 0.2, 0.5, 0.8],
        [float("inf"), 0.2, 0.5, 0.8],
        [True, 0.2, 0.5, 0.8],
        [0.1, "0.2", 0.5, 0.8],
        None,
    ],
)
def test_validate_roi_rejects_malformed_values(value):
    with pytest.raises(RoiValidationError):
        validate_roi(value, "bed")


def test_roi_area_bounds_are_kind_specific():
    with pytest.raises(RoiValidationError):
        validate_roi([0.0, 0.0, 0.1, 0.1], "bed")  # 0.01 < 0.02
    with pytest.raises(RoiValidationError):
        validate_roi([0.0, 0.0, 1.0, 0.99], "bed")  # 0.99 > 0.95
    with pytest.raises(RoiValidationError):
        validate_roi([0.0, 0.0, 0.05, 0.05], "door")  # 0.0025 < 0.005
    with pytest.raises(RoiValidationError):
        validate_roi([0.0, 0.0, 0.8, 0.8], "door")  # 0.64 > 0.5
    assert validate_roi([0.0, 0.0, 0.3, 0.3], "door").area == pytest.approx(0.09)
    with pytest.raises(RoiValidationError):
        validate_roi([0.2, 0.2, 0.4, 0.4], "window")


def test_roi_iou_and_area():
    a = [0.0, 0.0, 0.5, 0.5]
    b = [0.25, 0.25, 0.75, 0.75]
    assert roi_area(a) == pytest.approx(0.25)
    assert roi_iou(a, a) == pytest.approx(1.0)
    assert roi_iou(a, [0.5, 0.5, 1.0, 1.0]) == 0.0
    # intersection 0.25*0.25=0.0625, union 0.25+0.25-0.0625=0.4375
    assert roi_iou(a, b) == pytest.approx(0.0625 / 0.4375)
    assert roi_iou(NormalizedRoi(0, 0, 0.5, 0.5), a) == pytest.approx(1.0)


def test_validate_calibration_rois_overlap_limit_and_explicit_relaxation():
    bed = [0.0, 0.0, 0.5, 0.5]
    overlapping_door = [0.1, 0.1, 0.6, 0.6]
    with pytest.raises(RoiValidationError):
        validate_calibration_rois(bed, overlapping_door)
    relaxed = RoiLimits(max_bed_door_iou=0.6)
    validated_bed, validated_door = validate_calibration_rois(
        bed, overlapping_door, relaxed
    )
    assert validated_bed.to_list() == bed
    assert validated_door.to_list() == overlapping_door
    # A null door is allowed.
    assert validate_calibration_rois(bed, None)[1] is None
    # A door that is too large is still rejected even when overlap is relaxed.
    with pytest.raises(RoiValidationError):
        validate_calibration_rois([0.0, 0.0, 0.5, 0.5], [0.0, 0.0, 0.9, 0.7])


@pytest.mark.parametrize(
    "matrix",
    [
        [[1, 0], [0, 1]],
        [[1, 0, 0], [0, 1, 0], [0, 0, 0]],
        [[1, 0, 0], [0, float("nan"), 0], [0, 0, 1]],
        [[1, 0, 0], [0, 1, 0], [2.0, 0, 1]],
        "not-a-matrix",
    ],
)
def test_validate_homography_rejects_degenerate_or_malformed(matrix):
    with pytest.raises(RoiValidationError):
        validate_homography(matrix)


def test_validate_homography_normalises_scale():
    matrix = validate_homography([[2, 0, 0], [0, 2, 0], [0, 0, 2]])
    assert matrix[2, 2] == pytest.approx(1.0)
    assert matrix[0, 0] == pytest.approx(1.0)


def test_transform_points_rejects_points_at_infinity():
    points = transform_points(translation(0.1, -0.2), [[0.2, 0.3], [0.9, 0.1]])
    assert np.allclose(points, [[0.3, 0.1], [1.0, -0.1]])
    with pytest.raises(RoiValidationError):
        transform_points([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [-1.0, 0.0, 1.0]], [[1.0, 0.5]])


def test_warp_roi_identity_and_translation():
    roi = [0.2, 0.3, 0.6, 0.8]
    assert warp_roi(roi, IDENTITY) == pytest.approx(roi)
    warped = warp_roi(roi, translation(0.05, -0.02), kind="bed")
    assert warped == pytest.approx([0.25, 0.28, 0.65, 0.78])
    door = warp_roi([0.7, 0.0, 0.9, 0.3], translation(-0.02, 0.02), kind="door")
    assert door == pytest.approx([0.68, 0.02, 0.88, 0.32])


def test_warp_roi_rejects_out_of_frame_and_rejects_clipping():
    roi = [0.8, 0.1, 0.95, 0.6]
    with pytest.raises(RoiValidationError):
        warp_roi(roi, translation(0.1, 0.0))
    with pytest.raises(RoiValidationError):
        warp_roi([0.05, 0.1, 0.4, 0.6], translation(-0.1, 0.0))
    with pytest.raises(RoiValidationError):
        warp_roi([0.2, 0.1, 0.5, 0.4], translation(0.0, 0.8))


def test_warp_roi_rejects_implausible_aspect_change_and_degenerate_homography():
    roi = [0.1, 0.2, 0.2, 0.6]
    stretch_x_five = [[5.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    with pytest.raises(RoiValidationError):
        warp_roi(roi, stretch_x_five, kind="bed")
    with pytest.raises(RoiValidationError):
        warp_roi(roi, [[1, 0, 0], [0, 1, 0], [0, 0, 0]])
    # A transform that maps a corner to infinity is refused, not clipped.
    edge_roi = [0.5, 0.2, 0.7, 0.6]
    with pytest.raises(RoiValidationError):
        warp_roi(
            edge_roi,
            [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [-2.0, 0.0, 1.0]],
            kind="bed",
        )


def test_warp_roi_requires_input_area_to_be_valid_for_its_kind():
    with pytest.raises(RoiValidationError):
        warp_roi([0.0, 0.0, 0.05, 0.05], IDENTITY, kind="bed")


def test_direct_normalized_roi_construction_cannot_bypass_validation():
    with pytest.raises(RoiValidationError):
        NormalizedRoi(0.5, 0.2, 0.4, 0.8)
    with pytest.raises(RoiValidationError):
        NormalizedRoi(-0.1, 0.2, 0.4, 0.8)
    with pytest.raises(RoiValidationError):
        NormalizedRoi(0.1, 0.2, 1.2, 0.8)
    with pytest.raises(RoiValidationError):
        NormalizedRoi(float("nan"), 0.2, 0.4, 0.8)
    with pytest.raises(RoiValidationError):
        NormalizedRoi(True, 0.2, 0.4, 0.8)
    valid = NormalizedRoi(0.1, 0.2, 0.4, 0.8)
    assert valid.to_list() == [0.1, 0.2, 0.4, 0.8]


def test_validate_homography_rejects_singular_mirrored_and_pole_transforms():
    # Singular linear part (audit H2): previously accepted, then partly failed
    # only later during ROI warping.
    with pytest.raises(RoiValidationError):
        validate_homography([[0.5, 0, 0], [0, 0, 0.5], [0, 0, 1]])
    # Reflection/mirroring has a negative determinant.
    with pytest.raises(RoiValidationError):
        validate_homography([[-1, 0, 1], [0, 1, 0], [0, 0, 1]])
    # A pole/denominator sign change inside or at the edge of the unit frame.
    with pytest.raises(RoiValidationError):
        validate_homography([[1, 0, 0], [0, 1, 0], [-1.5, 0.2, 1]])
    with pytest.raises(RoiValidationError):
        validate_homography([[1, 0, 0], [0, 1, 0], [0, -0.96, 1]])
    # A stable rotation/translation is accepted.
    angle = math.radians(15)
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    matrix = validate_homography(
        [[cos_a, -sin_a, 0.1], [sin_a, cos_a, -0.05], [0, 0, 1]]
    )
    assert matrix[2, 2] == pytest.approx(1.0)


def test_motion_thresholds_validate_rejects_nonfinite_and_inconsistent_values():
    MotionThresholds().validate()
    for bad in (
        MotionThresholds(small_max_translation=float("nan")),
        MotionThresholds(large_translation=-1.0),
        MotionThresholds(small_min_scale=2.0, small_max_scale=1.0),
        MotionThresholds(ratio_test=1.0),
        MotionThresholds(min_inlier_x_span=0.0),
        MotionThresholds(min_occupied_cells=0),
    ):
        with pytest.raises(ValueError):
            bad.validate()


def test_default_limits_match_contract_values():
    assert DEFAULT_ROI_LIMITS.bed_min_area == 0.02
    assert DEFAULT_ROI_LIMITS.bed_max_area == 0.95
    assert DEFAULT_ROI_LIMITS.door_min_area == 0.005
    assert DEFAULT_ROI_LIMITS.door_max_area == 0.5
    assert DEFAULT_ROI_LIMITS.max_bed_door_iou == 0.2


def test_calibration_version_round_trip_and_time_formatting():
    reference = {"path": "refs/ref.jpg", "sha256": "a" * 64, "lighting": "day"}
    version = CalibrationVersion(
        version=2,
        bed_roi=[0.1, 0.2, 0.7, 0.8],
        door_roi=None,
        confidence=0.8,
        operator="auto",
        source="grid-api",
        created_at="2026-12-23T12:00:00Z",
        reference=reference,
        homography=IDENTITY,
    )
    restored = CalibrationVersion.from_dict(version.to_dict())
    assert restored.to_dict() == version.to_dict()
    assert iso_utc("fixed") == "fixed"
    assert iso_utc()  # current UTC render, format sanity
    assert iso_utc(__import__("datetime").datetime(2026, 1, 2, 3, 4, 5)) == (
        "2026-01-02T03:04:05Z"
    )
    assert WatchState("VALID") is WatchState.VALID
    assert math.isfinite(0.5)
