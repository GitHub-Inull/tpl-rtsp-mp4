"""Tests for motion detection, canonical ROI projection, state machine,
re-calibration sampling and CLI safety.

All fixtures are synthetic; APIs, video capture and clocks are mocked.  No
camera, RTSP server, network or real credential is used.
"""

from __future__ import annotations

import json
import time
import types
from datetime import datetime, timezone

import cv2
import numpy as np
import pytest

from tools.camera_watch import camera_watch as camera_watch_module
from tools.camera_watch.api_client import MissingApiKeyError
from tools.camera_watch.calibrate import CalibrationConfig, CalibrationRunResult
from tools.camera_watch.camera_watch import (
    CameraWatcher,
    MotionThresholds,
    ReferenceFrame,
    WatchConfig,
    _affine_consistent_with_homography,
    assess_motion,
    frame_quality,
    redact_source,
    structural_similarity,
)
from tools.camera_watch.models import MotionAssessment, WatchState
from tools.camera_watch.roi_store import RoiStore

FIXED_NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
BED = [0.2, 0.3, 0.6, 0.8]
DOOR = [0.7, 0.0, 0.9, 0.25]
GOOD_JSON = '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9}'


def make_texture(seed=7, shape=(360, 640)):
    rng = np.random.default_rng(seed)
    image = rng.integers(0, 255, (shape[0], shape[1], 3), dtype=np.uint8)
    image = cv2.GaussianBlur(image, (5, 5), 1.2)
    for _ in range(14):
        x = int(rng.integers(0, shape[1] - 50))
        y = int(rng.integers(0, shape[0] - 40))
        color = tuple(int(value) for value in rng.integers(0, 255, 3))
        if rng.random() < 0.5:
            cv2.rectangle(image, (x, y), (x + 40, y + 28), color, -1)
        else:
            cv2.circle(image, (x + 20, y + 20), 18, color, -1)
    return image


BASE = make_texture(7)


def shifted(image, dx=0.0, dy=0.0):
    height, width = image.shape[:2]
    matrix = np.float32([[1, 0, dx * width], [0, 1, dy * height]])
    return cv2.warpAffine(
        image, matrix, (width, height), borderMode=cv2.BORDER_REPLICATE
    )


def rotated(image, angle, scale=1.0):
    height, width = image.shape[:2]
    matrix = cv2.getRotationMatrix2D((width / 2.0, height / 2.0), angle, scale)
    return cv2.warpAffine(
        image, matrix, (width, height), borderMode=cv2.BORDER_REPLICATE
    )


def brightened(image, delta=60):
    return np.clip(image.astype(np.int16) + delta, 0, 255).astype(np.uint8)


def variant(image, seed=1, amp=4):
    """Same pose/scene with independent sensor noise (non-duplicate sample)."""

    rng = np.random.default_rng(seed)
    noise = rng.integers(-amp, amp + 1, image.shape, dtype=np.int16)
    return np.clip(image.astype(np.int16) + noise, 0, 255).astype(np.uint8)


def make_store(tmp_path, bed=BED, door=DOOR):
    store = RoiStore(tmp_path / "camera.json", now=lambda: FIXED_NOW)
    store.save_calibration(
        bed_roi=bed,
        door_roi=door,
        confidence=0.9,
        operator="manual",
        source="test",
    )
    return store


def make_store_with_reference(tmp_path, image=BASE, bed=BED, door=DOOR, lighting="day"):
    store = RoiStore(tmp_path / "camera.json", now=lambda: FIXED_NOW)
    reference = store.save_reference_frame(image, lighting=lighting)
    store.save_calibration(
        bed_roi=bed,
        door_roi=door,
        confidence=0.9,
        operator="manual",
        source="test",
        reference=reference,
    )
    return store, reference


def canonical_reference(store, reference, image=BASE, lighting="day"):
    return ReferenceFrame(
        image=image,
        path=reference["path"],
        sha256=reference["sha256"],
        lighting=lighting,
    )


class Clock:
    def __init__(self, value=0.0):
        self.value = value

    def __call__(self):
        return self.value


# ------------------------------------------------------------------------- SSIM
def test_structural_similarity_identical_bright_and_unrelated():
    assert structural_similarity(BASE, BASE) == pytest.approx(1.0, abs=1e-6)
    assert structural_similarity(BASE, brightened(BASE)) > 0.8
    assert structural_similarity(BASE, make_texture(99)) < 0.5
    blank = np.zeros((360, 640, 3), np.uint8)
    assert structural_similarity(blank, blank) == pytest.approx(1.0)
    gray = cv2.cvtColor(BASE, cv2.COLOR_BGR2GRAY)
    assert 0.0 <= structural_similarity(BASE, gray) <= 1.0
    with pytest.raises(ValueError):
        structural_similarity(np.zeros((0, 0, 3), np.uint8), BASE)


def test_frame_quality_rejects_black_flat_and_blurry_images():
    assert frame_quality(BASE)[0] is True
    assert frame_quality(np.zeros((360, 640, 3), np.uint8))[0] is False
    flat = np.full((360, 640, 3), 128, np.uint8)
    assert frame_quality(flat)[0] is False
    blur = cv2.GaussianBlur(BASE, (0, 0), 30)
    assert frame_quality(blur)[0] is False


# ------------------------------------------------------------------ H1 motion
def test_small_translation_uses_pixel_center_over_diagonal_and_warps_roi():
    current = shifted(BASE, dx=20 / 640.0, dy=10 / 360.0)
    assessment = assess_motion(BASE, current)
    assert assessment.reliable is True
    assert assessment.classification == "small"
    expected_translation = np.hypot(20.0, 10.0) / np.hypot(640.0, 360.0)
    assert assessment.translation == pytest.approx(expected_translation, abs=0.002)
    assert assessment.scale == pytest.approx(1.0, abs=0.03)
    assert abs(assessment.rotation_deg) < 0.5
    assert assessment.inliers <= assessment.h_inliers
    assert assessment.affine_inliers == assessment.inliers
    assert assessment.affine_inlier_ratio == pytest.approx(1.0, abs=0.05)
    assert assessment.homography is not None
    assert np.asarray(assessment.homography).shape == (3, 3)
    warped = camera_watch_module.warp_roi(
        BED, assessment.homography, kind="bed"
    )
    assert warped[0] == pytest.approx(0.2 + 20 / 640.0, abs=0.006)
    assert warped[1] == pytest.approx(0.3 + 10 / 360.0, abs=0.006)


def test_translation_boundaries_follow_contract_on_non_square_frames():
    diagonal = np.hypot(640.0, 360.0)
    # 120 px horizontal -> 0.16342, above the 0.15 large threshold.
    large = assess_motion(BASE, shifted(BASE, 120 / 640.0, 0.0))
    assert large.reliable is True
    assert large.translation == pytest.approx(120 / diagonal, abs=0.002)
    assert large.classification == "large"
    # 60 px horizontal -> 0.08171, above 0.08 but below 0.15.
    middle = assess_motion(BASE, shifted(BASE, 60 / 640.0, 0.0))
    assert middle.reliable is True
    assert middle.translation == pytest.approx(60 / diagonal, abs=0.002)
    assert middle.classification == "suspect"
    # A purely vertical 43 px shift -> 0.05856, below the 0.08 small threshold.
    vertical = assess_motion(BASE, shifted(BASE, 0.0, 43 / 360.0))
    assert vertical.reliable is True
    assert vertical.translation == pytest.approx(43 / diagonal, abs=0.002)
    assert vertical.classification == "small"


def test_medium_translation_is_suspect_and_large_motion_variants():
    assessment = assess_motion(BASE, shifted(BASE, dx=0.12, dy=0.0))
    assert assessment.reliable is True
    assert assessment.classification == "suspect"
    assert 0.08 < assessment.translation < 0.15

    translation = assess_motion(BASE, shifted(BASE, dx=0.4, dy=0.3))
    assert translation.reliable is True
    assert translation.classification == "large"
    assert translation.translation > 0.15

    rotation = assess_motion(BASE, rotated(BASE, 15))
    assert rotation.reliable is True
    assert rotation.classification == "large"
    assert abs(abs(rotation.rotation_deg) - 15.0) < 1.5

    zoom_in = assess_motion(BASE, rotated(BASE, 0, 1.25))
    assert zoom_in.reliable is True
    assert zoom_in.classification == "large"
    assert zoom_in.scale > 1.15

    zoom_out = assess_motion(BASE, rotated(BASE, 0, 0.8))
    assert zoom_out.reliable is True
    assert zoom_out.classification == "large"
    assert zoom_out.scale < 0.85


def test_resolution_change_with_same_aspect_is_not_treated_as_zoom():
    smaller = cv2.resize(BASE, (320, 180), interpolation=cv2.INTER_AREA)
    assessment = assess_motion(BASE, smaller)
    assert assessment.reliable is True
    assert assessment.classification == "small"
    assert assessment.translation < 0.01
    assert assessment.scale == pytest.approx(1.0, abs=0.03)


def test_aspect_ratio_change_is_unreliable_and_suspect():
    # Same scene squeezed into a different aspect ratio: unsupported crop /
    # aspect distortion must not be interpreted as camera zoom.
    squeezed = cv2.resize(BASE, (640, 480), interpolation=cv2.INTER_AREA)
    assessment = assess_motion(BASE, squeezed)
    assert assessment.reliable is False
    assert assessment.classification == "suspect"
    assert assessment.reason == "aspect_ratio_mismatch"
    assert assessment.homography is None


def test_unreliable_black_frames_are_reported_as_suspect_not_reliable():
    blank = np.zeros((360, 640, 3), np.uint8)
    same_blank = assess_motion(blank, blank)
    assert same_blank.reliable is False
    assert same_blank.classification == "inconclusive"
    assert same_blank.ssim == pytest.approx(1.0)
    assert "feature" in same_blank.reason

    current_black = assess_motion(BASE, blank)
    assert current_black.reliable is False
    assert current_black.classification == "suspect"
    assert current_black.ssim < MotionThresholds().ssim_unreliable_threshold
    assert current_black.homography is None


def test_lighting_change_with_small_geometry_is_not_suspicious():
    assessment = assess_motion(BASE, brightened(BASE))
    assert assessment.reliable is True
    assert assessment.classification == "small"
    assert assessment.ssim > 0.8
    assert assessment.suspicious is False


def test_infrared_like_grayscale_scene_still_has_small_reliable_geometry():
    gray = cv2.cvtColor(BASE, cv2.COLOR_BGR2GRAY)
    ir = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    assessment = assess_motion(BASE, ir)
    assert assessment.reliable is True
    assert assessment.classification == "small"
    assert assessment.translation < 0.01


def test_rotation_thresholds():
    small = assess_motion(BASE, rotated(BASE, 2))
    assert small.reliable is True
    assert small.classification == "small"
    assert abs(small.rotation_deg) < 4.0
    large = assess_motion(BASE, rotated(BASE, 12))
    assert large.classification == "large"


def test_custom_thresholds_change_classification():
    current = shifted(BASE, dx=20 / 640.0, dy=10 / 360.0)
    tight = MotionThresholds(small_max_translation=0.01)
    assessment = assess_motion(BASE, current, tight)
    assert assessment.classification == "suspect"


# ------------------------------------------------- H2 background/common-inlier
def test_homography_and_affine_consistency_check_rejects_different_transforms():
    height, width = 360, 640
    similarity = np.array(
        [[1.0, 0.0, 5.0], [0.0, 1.0, 3.0], [0.0, 0.0, 1.0]], dtype=np.float64
    )
    perspective = np.array(
        [[1.2, 0.1, 0.0], [-0.1, 1.0, 0.0], [0.2, -0.1, 1.0]], dtype=np.float64
    )
    probes = [(0, 0), (width - 1, 0), (0, height - 1), (width - 1, height - 1)]
    assert _affine_consistent_with_homography(
        similarity, similarity[:2, :], probes, tolerance_px=2.0
    )
    assert not _affine_consistent_with_homography(
        perspective, similarity, probes, tolerance_px=0.02 * np.hypot(width, height)
    )


def test_strong_perspective_is_not_reliable_and_cannot_change_roi_or_version(tmp_path):
    height, width = 360, 640
    source = np.float32([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]])
    target = np.float32([[80, 40], [width - 80, 10], [width - 20, height - 30], [0, height - 1]])
    matrix = cv2.getPerspectiveTransform(source, target)
    perspective = cv2.warpPerspective(
        BASE, matrix, (width, height), borderMode=cv2.BORDER_REPLICATE
    )
    assessment = assess_motion(BASE, perspective)
    assert assessment.reliable is False
    assert assessment.classification in {"suspect", "inconclusive"}
    assert assessment.homography is None

    store = make_store(tmp_path, door=None)
    before = (tmp_path / "camera.json").read_bytes()
    watcher = CameraWatcher(references=[ReferenceFrame(BASE)], store=store)
    result = watcher.process_frame(perspective)
    assert result.assessment.reliable is False
    assert result.persisted is False
    assert result.bed_roi == pytest.approx(BED)
    assert store.current_version == 1
    assert (tmp_path / "camera.json").read_bytes() == before
    assert watcher.references[0].image is BASE


def test_injected_degenerate_homography_cannot_warp_roi_or_save(
    tmp_path, monkeypatch
):
    store = make_store(tmp_path, door=None)
    before = (tmp_path / "camera.json").read_bytes()
    degenerate = MotionAssessment(
        reliable=True,
        classification="small",
        translation=0.01,
        scale=1.0,
        rotation_deg=0.0,
        inliers=50,
        matches=50,
        inlier_ratio=1.0,
        homography=[[0.5, 0.0, 0.0], [0.0, 0.0, 0.5], [0.0, 0.0, 1.0]],
    )

    def fake_assess(reference, current, thresholds=None, exclude_rois=None):
        return degenerate

    monkeypatch.setattr(camera_watch_module, "assess_motion", fake_assess)
    watcher = CameraWatcher(references=[ReferenceFrame(BASE)], store=store)
    result = watcher.process_frame(BASE)
    assert result.state == WatchState.SUSPECT
    assert result.action == "suspect"
    assert result.reason == "roi_warp_invalid"
    assert result.bed_roi == pytest.approx(BED)
    assert result.persisted is False
    assert store.current_version == 1
    assert (tmp_path / "camera.json").read_bytes() == before
    assert watcher.references[0].image is BASE


def test_local_moving_foreground_block_does_not_authorize_warp(tmp_path):
    rng = np.random.default_rng(123)
    background = make_texture(21)
    patch = cv2.GaussianBlur(
        rng.integers(0, 255, (180, 260, 3), dtype=np.uint8), (3, 3), 0.8
    )
    reference = background.copy()
    reference[90:270, 190:450] = patch
    current = background.copy()
    current[90:270, 190 + 35 : 450 + 35] = patch

    direct = assess_motion(reference, current)
    assert direct.reliable is False
    assert direct.reason == "insufficient_spatial_support"

    # ROIs far from the moving block: one local block carries most inliers,
    # so the background-support gate rejects it and nothing may be saved.
    store = make_store(
        tmp_path, bed=[0.0, 0.0, 0.2, 0.2], door=[0.8, 0.8, 0.95, 0.95]
    )
    before_reference = (tmp_path / "camera.json").read_bytes()
    watcher = CameraWatcher(
        references=[ReferenceFrame(reference)], store=store
    )
    result = watcher.process_frame(current)
    assert result.assessment.reliable is False
    assert result.state == WatchState.SUSPECT
    assert result.action == "hold"
    assert result.bed_roi is None
    assert result.door_roi is None
    assert result.roi_valid is False
    assert result.uncertain is True
    assert store.current_version == 1
    assert (tmp_path / "camera.json").read_bytes() == before_reference
    assert watcher.references[0].image is reference


def test_repeated_periodic_texture_is_not_trusted(tmp_path):
    # A periodic checkerboard gives many visually identical keypoints; the
    # unique-match + spatial/affine gates must refuse an ambiguous "motion".
    height, width, tile = 360, 640, 32
    pattern = np.zeros((height, width, 3), np.uint8)
    for y in range(0, height, tile):
        for x in range(0, width, tile):
            value = 220 if ((x // tile) + (y // tile)) % 2 == 0 else 30
            pattern[y : y + tile, x : x + tile] = value
    rng = np.random.default_rng(0)
    pattern = np.clip(
        pattern.astype(np.int16) + rng.integers(-6, 7, pattern.shape, dtype=np.int16),
        0,
        255,
    ).astype(np.uint8)
    assert frame_quality(pattern)[0] is True
    current = shifted(pattern, 20 / width, 10 / height)
    direct = assess_motion(pattern, current)
    assert direct.reliable is False

    store = make_store(tmp_path, door=None)
    before = (tmp_path / "camera.json").read_bytes()
    watcher = CameraWatcher(
        references=[ReferenceFrame(pattern)], store=store
    )
    result = watcher.process_frame(current)
    assert result.assessment.reliable is False
    assert result.persisted is False
    assert result.bed_roi == pytest.approx(BED)
    assert store.current_version == 1
    assert (tmp_path / "camera.json").read_bytes() == before


# ---------------------------------------------------------------- state machine
def test_large_motion_immediately_invalid_and_stays_invalid_without_api():
    watcher = CameraWatcher(references=[ReferenceFrame(BASE)], store=None)
    result = watcher.process_frame(shifted(BASE, 0.4, 0.3))
    assert result.state == WatchState.INVALID
    assert result.action == "invalid"
    assert result.calibration_attempted is False
    assert result.assessment.classification == "large"
    again = watcher.process_frame(BASE)
    assert again.state == WatchState.INVALID
    assert again.action == "none"


def test_three_consecutive_suspects_enter_invalid_and_stable_resets_streak():
    watcher = CameraWatcher(references=[ReferenceFrame(BASE)], store=None)
    medium = shifted(BASE, 0.12, 0.0)
    first = watcher.process_frame(medium)
    assert first.state == WatchState.SUSPECT
    assert first.action == "suspect"
    second = watcher.process_frame(medium)
    assert second.state == WatchState.SUSPECT
    stable = watcher.process_frame(BASE)
    assert stable.state == WatchState.VALID
    assert watcher.status.suspect_streak == 0
    assert watcher.process_frame(medium).state == WatchState.SUSPECT
    assert watcher.process_frame(medium).state == WatchState.SUSPECT
    assert watcher.process_frame(medium).state == WatchState.INVALID


def test_inconclusive_frame_breaks_the_consecutive_suspect_sequence(monkeypatch):
    sequence = [
        MotionAssessment(reliable=True, classification="suspect", reason="x"),
        MotionAssessment(reliable=False, classification="inconclusive", reason="low"),
        MotionAssessment(reliable=True, classification="suspect", reason="x"),
        MotionAssessment(reliable=False, classification="inconclusive", reason="low"),
        MotionAssessment(reliable=True, classification="suspect", reason="x"),
    ]
    iterator = iter(sequence)

    def fake_assess(reference, current, thresholds=None, exclude_rois=None):
        return next(iterator)

    monkeypatch.setattr(camera_watch_module, "assess_motion", fake_assess)
    watcher = CameraWatcher(references=[ReferenceFrame(BASE)], store=None)
    states = [watcher.process_frame(BASE).state for _ in range(5)]
    # Inconclusive is not movement evidence, but unverified geometry must not
    # keep or restore VALID; it stays SUSPECT and resets the confirmations.
    assert states == [
        WatchState.SUSPECT,
        WatchState.SUSPECT,
        WatchState.SUSPECT,
        WatchState.SUSPECT,
        WatchState.SUSPECT,
    ]
    assert watcher.status.suspect_streak == 1


def test_black_current_frames_escalate_after_confirmations_without_calibration():
    blank = np.zeros((360, 640, 3), np.uint8)
    watcher = CameraWatcher(references=[ReferenceFrame(BASE)], store=None)
    assert watcher.process_frame(blank).state == WatchState.SUSPECT
    assert watcher.process_frame(blank).state == WatchState.SUSPECT
    third = watcher.process_frame(blank)
    assert third.state == WatchState.INVALID
    assert third.assessment.reliable is False
    assert third.assessment.classification == "suspect"


def test_black_reference_is_invalid_and_not_reported_as_valid():
    blank = np.zeros((360, 640, 3), np.uint8)
    watcher = CameraWatcher(references=[ReferenceFrame(blank)], store=None)
    result = watcher.process_frame(BASE)
    assert result.state == WatchState.INVALID
    assert result.action == "invalid"
    assert result.reason == "reference_unusable"
    assert result.bed_roi is None


# --------------------------------------------------------------- multi-reference
def test_multi_reference_prefers_the_smallest_reliable_transform():
    other = shifted(BASE, 0.2, 0.0)
    current = shifted(BASE, 0.02, 0.0)
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE), ReferenceFrame(other)], store=None
    )
    result = watcher.process_frame(current)
    assert result.reference_index == 0
    assert result.uncertain is False
    assert result.assessment.reference_index == 0
    assert len(result.reference_attempts) == 2
    assert result.reference_attempts[0].classification == "small"


def test_multi_reference_falls_back_to_highest_ssim_when_all_unreliable(monkeypatch):
    calls = []

    def fake_assess(reference, current, thresholds=None, exclude_rois=None):
        value = 0.4 if not calls else 0.8
        calls.append(1)
        return MotionAssessment(
            reliable=False,
            classification="inconclusive",
            ssim=value,
            reason="insufficient_features",
        )

    monkeypatch.setattr(camera_watch_module, "assess_motion", fake_assess)
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE), ReferenceFrame(make_texture(8))],
        store=None,
    )
    result = watcher.process_frame(BASE)
    assert result.reference_index == 1
    assert result.uncertain is True


def test_unusable_black_reference_cannot_mask_a_missing_reference_scene():
    blank = np.zeros((360, 640, 3), np.uint8)
    noise = make_texture(11)
    watcher = CameraWatcher(
        references=[ReferenceFrame(noise), ReferenceFrame(blank)], store=None
    )
    result = watcher.process_frame(blank)
    # The all-black second reference is excluded from selection, so it cannot
    # win by SSIM and make the black frame look like a stable match.
    assert [item.reference_index for item in result.reference_attempts] == [0]
    assert result.reference_index == 0


# ---------------------------------------------------------------- H3 canonical ROI
def test_small_motion_projects_canonical_roi_without_persisting_or_rebasing(tmp_path):
    store, reference = make_store_with_reference(tmp_path)
    before = (tmp_path / "camera.json").read_bytes()
    watcher = CameraWatcher(
        references=[canonical_reference(store, reference)], store=store
    )
    current = shifted(BASE, 20 / 640.0, 10 / 360.0)
    result = watcher.process_frame(current)
    assert result.state == WatchState.VALID
    assert result.action == "warp"
    assert result.persisted is False
    assert result.saved_version is None
    assert result.roi_valid is True
    expected_bed = camera_watch_module.warp_roi(
        BED, result.assessment.homography, kind="bed"
    )
    assert result.bed_roi == pytest.approx(expected_bed)
    # Canonical config/reference and in-memory ROI are untouched.
    assert store.current_version == 1
    assert store.current["bed_roi"] == pytest.approx(BED)
    assert (tmp_path / "camera.json").read_bytes() == before
    assert len(list((tmp_path / "refs").glob("ref_*"))) == 1
    assert watcher.bed_roi == pytest.approx(BED)
    assert watcher.references[0].sha256 == reference["sha256"]
    assert watcher.references[0].image is BASE

    # The same camera pose is projected again from canonical, never from the
    # previous axis-aligned bbox.
    back = watcher.process_frame(BASE)
    assert back.bed_roi == pytest.approx(BED, abs=0.002)


def test_alternating_small_rotation_does_not_accumulate_bbox_growth(tmp_path):
    store, reference = make_store_with_reference(tmp_path, door=None)
    watcher = CameraWatcher(
        references=[canonical_reference(store, reference)], store=store
    )
    rotated_frame = rotated(BASE, 2)
    for _ in range(6):
        watcher.process_frame(rotated_frame)
        restored = watcher.process_frame(BASE)
        assert restored.bed_roi == pytest.approx(BED, abs=0.002)
    assert store.current_version == 1
    assert store.current["bed_roi"] == pytest.approx(BED)
    assert len(list((tmp_path / "refs").glob("ref_*"))) == 1


def test_restart_and_explicit_same_reference_never_reapply_old_displacement(tmp_path):
    store, reference = make_store_with_reference(tmp_path)
    current = shifted(BASE, 20 / 640.0, 10 / 360.0)
    first = CameraWatcher(
        references=[canonical_reference(store, reference)], store=store
    )
    result_one = first.process_frame(current)

    second = CameraWatcher(
        references=[canonical_reference(store, reference)], store=store
    )
    result_two = second.process_frame(current)
    assert result_two.bed_roi == pytest.approx(result_one.bed_roi, abs=0.0005)
    assert store.current_version == 1
    assert store.current["bed_roi"] == pytest.approx(BED)


def test_explicit_old_reference_mismatch_is_detect_only(tmp_path):
    store, reference = make_store_with_reference(tmp_path)
    before = (tmp_path / "camera.json").read_bytes()
    old_reference = ReferenceFrame(
        image=BASE, sha256="0" * 64, path="refs/old.jpg", lighting="day"
    )
    watcher = CameraWatcher(references=[old_reference], store=store)
    assert watcher.canonical_aligned is False
    result = watcher.process_frame(shifted(BASE, 20 / 640.0, 10 / 360.0))
    assert result.action == "detect_only"
    assert result.reason == "canonical_reference_mismatch"
    assert result.state == WatchState.SUSPECT
    assert result.bed_roi is None
    assert result.door_roi is None
    assert result.roi_valid is False
    assert result.uncertain is True
    assert result.persisted is False
    assert store.current_version == 1
    assert (tmp_path / "camera.json").read_bytes() == before
    assert len(list((tmp_path / "refs").glob("ref_*"))) == 1


def test_noncanonical_alternate_reference_may_detect_but_never_project_roi(tmp_path):
    store, reference = make_store_with_reference(tmp_path)
    # A differently shaped (e.g. alternate stream) reference: the canonical
    # reference cannot be evaluated reliably, so the alternate wins detection.
    alternate_image = cv2.resize(BASE, (640, 480), interpolation=cv2.INTER_AREA)
    watcher = CameraWatcher(
        references=[
            canonical_reference(store, reference),
            ReferenceFrame(image=alternate_image, lighting="night"),
        ],
        store=store,
    )
    result = watcher.process_frame(alternate_image)
    # The alternate reference wins the motion estimate, but only the canonical
    # reference may anchor the saved ROI coordinate system.  A detection-only
    # fallback must not output any usable ROI or reset to VALID.
    assert result.reference_index == 1
    assert result.action == "detect_only"
    assert result.reason == "noncanonical_reference_selected"
    assert result.state == WatchState.SUSPECT
    assert result.bed_roi is None
    assert result.door_roi is None
    assert result.roi_valid is False
    assert result.uncertain is True
    assert result.persisted is False
    assert store.current_version == 1


def test_unreliable_canonical_with_extra_reference_is_detection_only(
    tmp_path, monkeypatch
):
    canonical_image = BASE
    extra_image = make_texture(8)
    store, reference = make_store_with_reference(tmp_path, image=canonical_image)

    def fake_assess(reference_image, current, thresholds=None, exclude_rois=None):
        if reference_image is canonical_image:
            return MotionAssessment(
                reliable=False,
                classification="inconclusive",
                ssim=0.7,
                reason="insufficient_features",
            )
        # An extra (day/night or different-pose) reference appears to match.
        return MotionAssessment(
            reliable=True,
            classification="small",
            translation=0.0,
            scale=1.0,
            rotation_deg=0.0,
            inliers=80,
            matches=80,
            inlier_ratio=1.0,
            ssim=1.0,
            reason="small_motion",
        )

    monkeypatch.setattr(camera_watch_module, "assess_motion", fake_assess)
    watcher = CameraWatcher(
        references=[
            canonical_reference(store, reference, image=canonical_image),
            ReferenceFrame(image=extra_image, lighting="night"),
        ],
        store=store,
    )
    states = []
    for _ in range(3):
        result = watcher.process_frame(extra_image)
        states.append(result.state)
        assert result.reference_index == 1
        assert result.action in {"detect_only", "hold"}
        assert result.bed_roi is None
        assert result.door_roi is None
        assert result.roi_valid is False
        assert result.uncertain is True
        assert result.persisted is False
    assert states == [WatchState.SUSPECT, WatchState.SUSPECT, WatchState.INVALID]
    assert store.current_version == 1


def test_inconclusive_unverified_reference_is_never_valid(tmp_path, monkeypatch):
    canonical_image = BASE
    extra_image = make_texture(8)
    current = make_texture(9)
    store, reference = make_store_with_reference(tmp_path, image=canonical_image)

    def fake_assess(reference_image, frame, thresholds=None, exclude_rois=None):
        ssim = 0.4 if reference_image is canonical_image else 0.8
        return MotionAssessment(
            reliable=False,
            classification="inconclusive",
            ssim=ssim,
            reason="insufficient_features",
        )

    monkeypatch.setattr(camera_watch_module, "assess_motion", fake_assess)
    watcher = CameraWatcher(
        references=[
            canonical_reference(store, reference, image=canonical_image),
            ReferenceFrame(image=extra_image, lighting="night"),
        ],
        store=store,
    )
    for _ in range(3):
        result = watcher.process_frame(current)
        assert result.reference_index == 1
        assert result.state == WatchState.SUSPECT
        assert result.action == "hold"
        assert result.bed_roi is None
        assert result.door_roi is None
        assert result.roi_valid is False
        assert result.uncertain is True
        assert result.persisted is False
    # Inconclusive is not accumulated as movement evidence.
    assert watcher.status.suspect_streak == 0
    assert store.current_version == 1


def test_local_texture_alternate_reference_fallback_never_claims_valid(tmp_path):
    height, width = 480, 640
    background = np.full((height, width, 3), 100, np.uint8)
    rng = np.random.default_rng(5)
    patch = cv2.GaussianBlur(
        rng.integers(0, 255, (140, 160, 3), dtype=np.uint8), (3, 3), 0.8
    )
    extra = background.copy()
    extra[170:310, 210:370] = patch
    current = background.copy()
    current[170:310, 240:400] = patch
    assert frame_quality(extra)[0] is True
    assert frame_quality(current)[0] is True

    store, reference = make_store_with_reference(tmp_path, door=None)
    watcher = CameraWatcher(
        references=[
            canonical_reference(store, reference),
            ReferenceFrame(image=extra, lighting="night"),
        ],
        store=store,
    )
    for _ in range(3):
        result = watcher.process_frame(current)
        assert result.reference_index == 1
        assert result.state == WatchState.SUSPECT
        assert result.action == "hold"
        assert result.bed_roi is None
        assert result.door_roi is None
        assert result.roi_valid is False
        assert result.uncertain is True
        assert result.persisted is False
    assert watcher.status.suspect_streak == 0
    assert store.current_version == 1


def test_valid_frame_then_inconclusive_fallback_returns_to_suspect_not_valid(
    tmp_path, monkeypatch
):
    canonical_image = BASE
    extra_image = make_texture(8)
    good_current = make_texture(10)
    uncertain_current = make_texture(11)
    store, reference = make_store_with_reference(
        tmp_path, image=canonical_image, door=None
    )

    def fake_assess(reference_image, frame, thresholds=None, exclude_rois=None):
        if frame is good_current:
            if reference_image is canonical_image:
                return MotionAssessment(
                    reliable=True,
                    classification="small",
                    translation=0.0,
                    scale=1.0,
                    rotation_deg=0.0,
                    inliers=80,
                    matches=80,
                    inlier_ratio=1.0,
                    ssim=1.0,
                    reason="small_motion",
                    homography=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
                )
            return MotionAssessment(
                reliable=False,
                classification="inconclusive",
                ssim=0.2,
                reason="insufficient_features",
            )
        ssim = 0.4 if reference_image is canonical_image else 0.8
        return MotionAssessment(
            reliable=False,
            classification="inconclusive",
            ssim=ssim,
            reason="insufficient_features",
        )

    monkeypatch.setattr(camera_watch_module, "assess_motion", fake_assess)
    watcher = CameraWatcher(
        references=[
            canonical_reference(store, reference, image=canonical_image),
            ReferenceFrame(image=extra_image, lighting="night"),
        ],
        store=store,
    )
    good = watcher.process_frame(good_current)
    assert good.state == WatchState.VALID
    assert good.action == "warp"
    assert good.roi_valid is True
    assert good.bed_roi == pytest.approx(BED)
    assert store.current_version == 1

    fallback = watcher.process_frame(uncertain_current)
    assert fallback.state == WatchState.SUSPECT
    assert fallback.action == "hold"
    assert fallback.bed_roi is None
    assert fallback.door_roi is None
    assert fallback.roi_valid is False
    assert fallback.uncertain is True
    assert store.current_version == 1


def test_mismatched_reference_inconclusive_is_suspect(tmp_path, monkeypatch):
    store, reference = make_store_with_reference(tmp_path, door=None)
    old_reference = ReferenceFrame(image=BASE, sha256="0" * 64)

    def fake_assess(reference_image, frame, thresholds=None, exclude_rois=None):
        return MotionAssessment(
            reliable=False,
            classification="inconclusive",
            ssim=0.6,
            reason="insufficient_features",
        )

    monkeypatch.setattr(camera_watch_module, "assess_motion", fake_assess)
    watcher = CameraWatcher(references=[old_reference], store=store)
    result = watcher.process_frame(make_texture(9))
    assert watcher.canonical_aligned is False
    assert result.state == WatchState.SUSPECT
    assert result.action == "hold"
    assert result.reason == "canonical_reference_mismatch"
    assert result.bed_roi is None
    assert result.door_roi is None
    assert result.roi_valid is False
    assert result.persisted is False
    assert store.current_version == 1


def test_wrong_pose_extra_reference_cannot_mask_a_canonical_large_shift(tmp_path):
    store, reference = make_store_with_reference(tmp_path)
    large_current = shifted(BASE, 0.4, 0.3)
    watcher = CameraWatcher(
        references=[
            canonical_reference(store, reference),
            # An extra reference that already shows the new pose.  If it were
            # allowed to win, the actual canonical large shift would be hidden.
            ReferenceFrame(image=large_current.copy(), lighting="night"),
        ],
        store=store,
    )
    result = watcher.process_frame(large_current)
    assert result.reference_index == 0
    assert result.assessment.classification == "large"
    assert result.state == WatchState.INVALID
    assert result.action == "invalid"
    assert result.bed_roi == pytest.approx(BED)
    assert store.current_version == 1


def test_roi_warp_that_leaves_frame_is_rejected_without_version(tmp_path):
    store, reference = make_store_with_reference(
        tmp_path, bed=BED, door=[0.8, 0.1, 1.0, 0.4]
    )
    watcher = CameraWatcher(
        references=[canonical_reference(store, reference)], store=store
    )
    result = watcher.process_frame(shifted(BASE, 20 / 640.0, 0.0))
    assert result.state == WatchState.SUSPECT
    assert result.action == "suspect"
    assert result.reason == "roi_warp_invalid"
    assert result.saved_version is None
    assert store.current_version == 1
    assert result.bed_roi == pytest.approx(BED)


def test_dry_run_small_motion_never_writes(tmp_path):
    store, reference = make_store_with_reference(tmp_path)
    before = (tmp_path / "camera.json").read_bytes()
    watcher = CameraWatcher(
        references=[canonical_reference(store, reference)],
        store=store,
        config=WatchConfig(dry_run=True),
    )
    result = watcher.process_frame(shifted(BASE, 20 / 640.0, 10 / 360.0))
    assert result.state == WatchState.VALID
    assert result.action == "warp"
    assert result.persisted is False
    assert store.current_version == 1
    assert (tmp_path / "camera.json").read_bytes() == before
    assert len(list((tmp_path / "refs").glob("ref_*"))) == 1


# ------------------------------------------------------- H4/H5 auto-calibration
def _pending_calibrator(calls):
    def calibrate(frames):
        calls.append([frame.image.copy() for frame in frames])
        return CalibrationRunResult(status="pending", reason="low_confidence")

    return calibrate


def _large_variants(count=8, base=BASE):
    large = shifted(base, 0.4, 0.3)
    return [variant(large, seed=index) for index in range(1, count + 1)]


def test_auto_calibration_waits_for_distinct_current_pose_frames(tmp_path):
    store = make_store(tmp_path, door=None)
    calls = []
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=store,
        config=WatchConfig(
            auto_calibrate=True,
            calibration_cooldown_seconds=300.0,
            max_calibration_attempts=2,
        ),
        calibrate_fn=_pending_calibrator(calls),
        clock=Clock(0.0),
    )
    for _ in range(4):
        assert watcher.process_frame(BASE).state == WatchState.VALID
    large = shifted(BASE, 0.4, 0.3)
    # The same frozen large frame is one sample, not three votes.
    for _ in range(3):
        result = watcher.process_frame(large)
        assert result.state == WatchState.INVALID
        assert result.action == "waiting_for_frames"
        assert result.calibration_attempted is False
    assert calls == []
    assert store.current_version == 1

    variants = _large_variants(3)
    # The first frozen large frame is sample 1; two distinct current-pose
    # variants bring the buffer to three and buy exactly one calibration.
    for frame in variants[:2]:
        result = watcher.process_frame(frame)
    assert result.state == WatchState.PENDING
    assert result.calibration_attempted is True
    assert result.reason == "low_confidence"
    assert len(calls) == 1
    assert len(calls[0]) == 3
    # Only current-pose frames were sampled; the pre-invalid BASE frames were
    # never carried into the API payload.
    for image in calls[0]:
        assert assess_motion(BASE, image).classification == "large"


def test_auto_calibration_skips_black_and_duplicate_samples(tmp_path):
    store = make_store(tmp_path)
    calls = []
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=store,
        config=WatchConfig(auto_calibrate=True, calibration_cooldown_seconds=300.0),
        calibrate_fn=_pending_calibrator(calls),
        clock=Clock(0.0),
    )
    large = shifted(BASE, 0.4, 0.3)
    first = watcher.process_frame(large)
    assert first.state == WatchState.INVALID
    assert len(watcher._calibration_frames) == 1
    black = np.zeros((360, 640, 3), np.uint8)
    for _ in range(3):
        result = watcher.process_frame(black)
        assert result.calibration_attempted is False
        assert len(watcher._calibration_frames) == 1
    flat = np.full((360, 640, 3), 128, np.uint8)
    for _ in range(2):
        result = watcher.process_frame(flat)
        assert result.calibration_attempted is False
        assert len(watcher._calibration_frames) == 1
    assert calls == []
    watcher.process_frame(variant(large, seed=1))
    watcher.process_frame(variant(large, seed=2))
    watcher.process_frame(variant(large, seed=3))
    assert len(calls) == 1
    assert len(calls[0]) == 3
    assert all(frame_quality(image)[0] for image in calls[0])


def test_return_to_canonical_pose_recovers_without_calling_api(tmp_path):
    store = make_store(tmp_path, door=None)
    calls = []
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=store,
        config=WatchConfig(auto_calibrate=True, calibration_cooldown_seconds=300.0),
        calibrate_fn=_pending_calibrator(calls),
        clock=Clock(0.0),
    )
    for frame in _large_variants(3):
        result = watcher.process_frame(frame)
    assert result.state == WatchState.PENDING
    assert len(calls) == 1

    base_variant = variant(BASE, seed=9)
    recovered = watcher.process_frame(base_variant)
    assert recovered.state == WatchState.VALID
    assert recovered.action == "recovered"
    assert recovered.reason == "canonical_pose_restored"
    assert len(calls) == 1
    assert len(watcher._calibration_frames) == 0


def test_auto_calibration_cooldown_attempts_and_no_storm(tmp_path):
    store = make_store(tmp_path)
    calls = []
    clock = Clock(0.0)
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=store,
        config=WatchConfig(
            auto_calibrate=True,
            calibration_cooldown_seconds=300.0,
            max_calibration_attempts=2,
        ),
        calibrate_fn=_pending_calibrator(calls),
        clock=clock,
    )
    frames = _large_variants(8)
    for frame in frames[:3]:
        result = watcher.process_frame(frame)
    assert result.state == WatchState.PENDING
    assert len(calls) == 1

    clock.value = 299.0
    retry = watcher.process_frame(frames[3])
    assert retry.state == WatchState.PENDING
    assert retry.action == "calibration_cooldown"
    assert retry.calibration_attempted is False
    assert len(calls) == 1

    clock.value = 300.0
    retry = watcher.process_frame(frames[4])
    assert retry.calibration_attempted is True
    assert len(calls) == 2

    clock.value = 600.0
    final = watcher.process_frame(frames[5])
    assert final.state == WatchState.PENDING
    assert final.action == "awaiting_manual"
    assert final.calibration_attempted is False
    assert len(calls) == 2


def test_ready_cooldown_expired_black_or_frozen_does_not_retry(tmp_path):
    store = make_store(tmp_path, door=None)
    calls = []
    clock = Clock(0.0)
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=store,
        config=WatchConfig(
            auto_calibrate=True,
            calibration_cooldown_seconds=300.0,
            max_calibration_attempts=3,
        ),
        calibrate_fn=_pending_calibrator(calls),
        clock=clock,
    )
    frames = _large_variants(8)
    for frame in frames[:3]:
        watcher.process_frame(frame)
    assert len(calls) == 1
    assert watcher.status.calibration_attempts == 1
    clock.value = 300.0

    black = np.zeros((360, 640, 3), np.uint8)
    black_result = watcher.process_frame(black)
    assert black_result.state == WatchState.PENDING
    assert black_result.action == "waiting_for_frames"
    assert black_result.reason == "calibration_sample_unhealthy"
    assert black_result.calibration_attempted is False
    assert len(calls) == 1
    assert watcher.status.calibration_attempts == 1
    assert len(watcher._calibration_frames) == 3

    # A frozen duplicate of an existing sample is also not a new observation.
    frozen_result = watcher.process_frame(frames[0])
    assert frozen_result.action == "waiting_for_frames"
    assert frozen_result.reason == "calibration_sample_duplicate"
    assert frozen_result.calibration_attempted is False
    assert len(calls) == 1
    assert watcher.status.calibration_attempts == 1

    # A fresh healthy same-pose frame unlocks the expired retry.
    healthy_result = watcher.process_frame(frames[3])
    assert healthy_result.calibration_attempted is True
    assert healthy_result.state == WatchState.PENDING
    assert len(calls) == 2
    assert watcher.status.calibration_attempts == 2

    # After another cooldown, black must block again, and a changed pose must
    # discard the old same-pose buffer instead of retrying with it.
    clock.value = 600.0
    assert watcher.process_frame(black).calibration_attempted is False
    assert len(calls) == 2
    new_pose = shifted(BASE, -0.4, -0.3)
    new_frames = [variant(new_pose, seed=index) for index in range(20, 23)]
    first_new = watcher.process_frame(new_frames[0])
    assert first_new.action == "waiting_for_frames"
    assert first_new.calibration_attempted is False
    assert len(watcher._calibration_frames) == 1
    assert len(calls) == 2
    assert watcher.process_frame(new_frames[1]).calibration_attempted is False
    third_new = watcher.process_frame(new_frames[2])
    assert third_new.calibration_attempted is True
    assert third_new.state == WatchState.PENDING
    assert len(calls) == 3
    # The third call used only the fresh current-pose samples.
    for recorded, expected in zip(calls[2], new_frames):
        assert np.array_equal(recorded, expected)


def test_black_then_healthy_same_pose_can_succeed_after_failure(tmp_path):
    calls = []
    state = {"n": 0}

    def calibrator(frames):
        calls.append([frame.image.copy() for frame in frames])
        state["n"] += 1
        if state["n"] == 1:
            return CalibrationRunResult(status="pending", reason="low_confidence")
        return CalibrationRunResult(
            status="accepted",
            reason="ok",
            confidence=0.9,
            consensus_count=len(frames),
            bed_roi=[0.1, 0.2, 0.5, 0.8],
            door_roi=None,
            representative_index=0,
            reference={"path": "refs/fake.jpg", "sha256": "c" * 64, "lighting": "day"},
            version=7,
            saved=True,
        )

    store = make_store(tmp_path, door=None)
    clock = Clock(0.0)
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=store,
        config=WatchConfig(
            auto_calibrate=True, calibration_cooldown_seconds=300.0
        ),
        calibrate_fn=calibrator,
        clock=clock,
    )
    frames = _large_variants(5)
    for frame in frames[:3]:
        watcher.process_frame(frame)
    assert len(calls) == 1
    clock.value = 300.0
    black = np.zeros((360, 640, 3), np.uint8)
    blocked = watcher.process_frame(black)
    assert blocked.calibration_attempted is False
    assert blocked.state == WatchState.PENDING
    assert len(calls) == 1
    assert store.current_version == 1

    success = watcher.process_frame(frames[3])
    assert success.state == WatchState.VALID
    assert success.action == "recalibrated"
    assert success.saved_version == 7
    assert success.persisted is True
    assert len(calls) == 2
    assert watcher.references[0].image.shape == BASE.shape
    assert watcher.references[0].sha256 == "c" * 64


def test_capture_interruption_invalidates_old_samples(tmp_path):
    store = make_store(tmp_path, door=None)
    calls = []
    clock = Clock(0.0)
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=store,
        config=WatchConfig(
            auto_calibrate=True, calibration_cooldown_seconds=300.0
        ),
        calibrate_fn=_pending_calibrator(calls),
        clock=clock,
    )
    old_frames = _large_variants(3)
    for frame in old_frames:
        watcher.process_frame(frame)
    assert len(calls) == 1
    clock.value = 300.0
    watcher.note_capture_interruption("stream_read_failed")
    assert len(watcher._calibration_frames) == 0

    new_frames = [variant(shifted(BASE, 0.4, 0.3), seed=index) for index in (40, 41, 42)]
    for index, frame in enumerate(new_frames):
        result = watcher.process_frame(frame)
        if index < 2:
            assert result.action == "waiting_for_frames"
            assert result.calibration_attempted is False
            assert len(calls) == 1
    assert result.calibration_attempted is True
    assert len(calls) == 2
    assert len(calls[1]) == 3
    for recorded, expected in zip(calls[1], new_frames):
        assert np.array_equal(recorded, expected)


def test_success_installs_new_reference_clears_samples_and_keeps_cooldown(tmp_path):
    accepted_holder = {}

    def calibrator(frames):
        calls.append([frame.image.copy() for frame in frames])
        accepted_holder["frames"] = [frame.image.copy() for frame in frames]
        return CalibrationRunResult(
            status="accepted",
            reason="ok",
            confidence=0.9,
            consensus_count=len(frames),
            bed_roi=[0.1, 0.2, 0.5, 0.8],
            door_roi=None,
            representative_index=2,
            reference={"path": "refs/fake.jpg", "sha256": "a" * 64, "lighting": "day"},
            version=7,
            saved=True,
            observations=[],
        )

    calls = []
    clock = Clock(0.0)
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=None,
        config=WatchConfig(auto_calibrate=True, calibration_cooldown_seconds=300.0),
        calibrate_fn=calibrator,
        clock=clock,
    )
    frames = _large_variants(6)
    for frame in frames[:3]:
        result = watcher.process_frame(frame)
    assert result.state == WatchState.VALID
    assert result.action == "recalibrated"
    assert result.saved_version == 7
    assert result.persisted is True
    assert result.bed_roi == pytest.approx([0.1, 0.2, 0.5, 0.8])
    assert len(calls) == 1
    assert len(watcher._calibration_frames) == 0
    # H5: the watcher's in-memory reference is the same representative frame
    # (original frame index 2), not a compacted-success index.
    assert watcher.references and np.array_equal(
        watcher.references[0].image, accepted_holder["frames"][2]
    )
    assert watcher.references[0].path == "refs/fake.jpg"
    assert watcher.status.calibration_attempts == 0

    # A new large move at the same clock must not buy another calibration.  The
    # reference now is the new representative frame; move away from it again.
    new_pose = shifted(accepted_holder["frames"][2], -0.4, -0.3)
    for index in range(4):
        result = watcher.process_frame(variant(new_pose, seed=20 + index))
    assert result.state == WatchState.INVALID
    assert result.action == "calibration_cooldown"
    assert len(calls) == 1

    clock.value = 300.0
    result = watcher.process_frame(variant(new_pose, seed=30))
    assert result.calibration_attempted is True
    assert len(calls) == 2


def test_auto_calibration_maps_representative_frame_for_memory_reference(tmp_path):
    calls = []
    accepted_frames = {}

    def calibrator(frames):
        calls.append(len(frames))
        accepted_frames["list"] = [frame.image.copy() for frame in frames]
        return CalibrationRunResult(
            status="accepted",
            reason="ok",
            confidence=0.9,
            consensus_count=len(frames),
            bed_roi=[0.1, 0.2, 0.5, 0.8],
            door_roi=None,
            representative_index=2,
            reference={"path": "refs/fake.jpg", "sha256": "b" * 64, "lighting": "night"},
            version=7,
            saved=True,
        )

    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=None,
        config=WatchConfig(auto_calibrate=True, calibration_cooldown_seconds=300.0),
        calibrate_fn=calibrator,
        clock=Clock(0.0),
    )
    for frame in _large_variants(3):
        result = watcher.process_frame(frame)
    assert result.state == WatchState.VALID
    assert result.saved_version == 7
    assert len(calls) == 1
    assert np.array_equal(watcher.references[0].image, accepted_frames["list"][2])
    assert watcher.references[0].sha256 == "b" * 64


def test_auto_calibration_failure_becomes_pending_without_crashing(tmp_path):
    class MissingKeyCalibrator:
        def __call__(self, frames):
            raise MissingApiKeyError("API key environment variable is not set")

    store = make_store(tmp_path)
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=store,
        config=WatchConfig(auto_calibrate=True, calibration_cooldown_seconds=300.0),
        calibrate_fn=MissingKeyCalibrator(),
        clock=Clock(0.0),
    )
    for frame in _large_variants(3):
        result = watcher.process_frame(frame)
    assert result.state == WatchState.PENDING
    assert result.action == "pending"
    assert result.reason == "missing_api_key"
    assert "API key" in (result.error or "")
    assert store.current_version == 1

    def broken(frames):
        raise RuntimeError("boom: should not leak details")

    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=store,
        config=WatchConfig(auto_calibrate=True, calibration_cooldown_seconds=300.0),
        calibrate_fn=broken,
        clock=Clock(0.0),
    )
    for frame in _large_variants(3):
        result = watcher.process_frame(frame)
    assert result.state == WatchState.PENDING
    assert result.reason == "calibration_error"
    assert result.error == "RuntimeError"


def test_auto_calibration_disabled_does_not_call_calibrator():
    calls = []

    def calibrator(frames):
        calls.append(len(frames))
        return CalibrationRunResult(status="pending", reason="low_confidence")

    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=None,
        config=WatchConfig(auto_calibrate=False),
        calibrate_fn=calibrator,
    )
    result = watcher.process_frame(shifted(BASE, 0.4, 0.3))
    assert result.state == WatchState.INVALID
    assert result.action == "invalid"
    assert result.calibration_attempted is False
    assert calls == []


def test_persistent_auto_calibration_requires_a_store():
    with pytest.raises(ValueError):
        CameraWatcher(
            references=[ReferenceFrame(BASE)],
            store=None,
            config=WatchConfig(auto_calibrate=True),
        )


def test_watch_config_rejects_nonfinite_and_inconsistent_settings():
    bad_configs = [
        WatchConfig(calibration_cooldown_seconds=float("nan")),
        WatchConfig(calibration_cooldown_seconds=float("inf")),
        WatchConfig(min_calibration_frames=0),
        WatchConfig(frame_buffer_size=2, min_calibration_frames=3),
        WatchConfig(
            frame_buffer_size=5,
            min_calibration_frames=3,
            calibration=CalibrationConfig(min_consensus=4),
        ),
        WatchConfig(suspect_confirmations=0),
    ]
    for config in bad_configs:
        with pytest.raises(ValueError):
            config.validate()


def test_dry_run_with_auto_calibrate_never_calls_api_or_writes(tmp_path):
    calls = []

    def calibrator(frames):
        calls.append(1)
        raise AssertionError("dry-run must not calibrate")

    store, reference = make_store_with_reference(tmp_path)
    before = (tmp_path / "camera.json").read_bytes()
    watcher = CameraWatcher(
        references=[canonical_reference(store, reference)],
        store=store,
        config=WatchConfig(auto_calibrate=True, dry_run=True),
        calibrate_fn=calibrator,
    )
    result = watcher.process_frame(shifted(BASE, 0.4, 0.3))
    assert result.state == WatchState.INVALID
    assert result.action == "would_recalibrate"
    assert "dry_run" in result.reason
    assert result.calibration_attempted is False
    assert calls == []
    assert (tmp_path / "camera.json").read_bytes() == before
    assert len(list((tmp_path / "refs").glob("ref_*"))) == 1


class FakeChatClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.config = types.SimpleNamespace(model="mock-vision")

    def chat(self, prompt, image_bytes):
        self.calls += 1
        return self.responses.pop(0)


def test_auto_calibration_full_flow_saves_current_pose_reference(tmp_path):
    store = make_store(tmp_path, bed=BED, door=None)
    client = FakeChatClient([GOOD_JSON, GOOD_JSON, GOOD_JSON])
    watcher = CameraWatcher(
        references=[ReferenceFrame(BASE)],
        store=store,
        client=client,
        config=WatchConfig(
            auto_calibrate=True,
            suspect_confirmations=3,
            calibration_cooldown_seconds=300.0,
            max_calibration_attempts=2,
            calibration=CalibrationConfig(min_consensus=2, min_confidence=0.7),
        ),
        clock=Clock(0.0),
    )
    large_frames = _large_variants(3)
    assert watcher.process_frame(large_frames[0]).state == WatchState.INVALID
    assert watcher.process_frame(large_frames[1]).state == WatchState.INVALID
    result = watcher.process_frame(large_frames[2])
    assert result.state == WatchState.VALID
    assert result.action == "recalibrated"
    assert result.calibration_attempted is True
    assert result.saved_version == 2
    assert result.persisted is True
    assert result.roi_valid is True
    assert client.calls == 3
    assert store.current_version == 2
    assert store.current["bed_roi"] == pytest.approx([0.25, 0.5, 0.75, 0.75])
    assert store.current["door_roi"] is None
    assert store.current["operator"] == "auto"
    reference = store.current["reference"]
    assert reference is not None
    reference_path = tmp_path / reference["path"]
    assert reference_path.is_file()
    saved = cv2.imdecode(
        np.frombuffer(reference_path.read_bytes(), np.uint8), cv2.IMREAD_COLOR
    )
    # The saved reference is a current-pose (large-shift) frame, not the old
    # canonical BASE frame and not a black frame.
    assert saved.shape == BASE.shape
    assert float(np.mean(np.abs(saved.astype(int) - BASE.astype(int)))) > 20.0
    assert any(
        float(np.mean(np.abs(saved.astype(int) - frame.astype(int)))) < 12.0
        for frame in large_frames
    )
    assert watcher.references[0].sha256 == reference["sha256"]


# ---------------------------------------------------------------- CLI/source safety
def test_redact_source_hides_rtsp_credentials_and_query():
    redacted = redact_source(
        "rtsp://admin:hunter2@192.168.1.200:554/stream?token=topsecret"
    )
    assert "hunter2" not in redacted
    assert "topsecret" not in redacted
    assert "admin" not in redacted
    assert redacted == "rtsp://192.168.1.200:554"
    assert redact_source("rtsp://user:pass@camera.local") == "rtsp://camera.local"
    assert redact_source("C:/videos/clip.mp4") == "clip.mp4"
    assert redact_source("clip.mp4") == "clip.mp4"
    assert redact_source("") == "<source>"


class FakeCapture:
    def __init__(
        self, frames, *, fail_open=False, write_marker=None, release_marker=None
    ):
        self.frames = list(frames)
        self.fail_open = fail_open
        self.released = False
        self.write_marker = write_marker
        self.release_marker = release_marker

    def isOpened(self):
        return not self.fail_open

    def read(self):
        if self.write_marker:
            import os

            os.write(2, self.write_marker)
        if not self.frames:
            return False, None
        return True, self.frames.pop(0)

    def release(self):
        if self.release_marker:
            import os

            os.write(2, self.release_marker)
        self.released = True


def write_clean_image(tmp_path, image, name="ref.jpg"):
    path = tmp_path / name
    ok, encoded = cv2.imencode(".jpg", image)
    assert ok
    path.write_bytes(encoded.tobytes())
    return path


def test_cli_once_dry_run_reads_one_frame_without_writing(tmp_path, monkeypatch, capsys):
    store = make_store(tmp_path)
    before = (tmp_path / "camera.json").read_bytes()
    reference = write_clean_image(tmp_path, BASE)
    capture = FakeCapture([shifted(BASE, 20 / 640.0, 10 / 360.0), BASE])
    monkeypatch.setattr(camera_watch_module, "open_capture", lambda source: capture)
    exit_code = camera_watch_module.main(
        [
            "--source", "rtsp://user:pass@camera.local/live",
            "--store", str(tmp_path / "camera.json"),
            "--reference", str(reference),
            "--once", "--dry-run", "--interval", "0",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    lines = [json.loads(line) for line in captured.out.strip().splitlines()]
    assert len(lines) == 1
    assert lines[0]["state"] == "VALID"
    assert lines[0]["persisted"] is False
    assert "pass" not in lines[0]["source"]
    assert lines[0]["source"] == "rtsp://camera.local"
    assert capture.released is True
    assert (tmp_path / "camera.json").read_bytes() == before
    assert store.current_version == 1
    assert not (tmp_path / "refs").exists()


def test_cli_auto_calibrate_dry_run_does_not_construct_or_call_api(
    tmp_path, monkeypatch, capsys
):
    make_store(tmp_path)
    reference = write_clean_image(tmp_path, BASE)
    capture = FakeCapture([shifted(BASE, 0.4, 0.3)])

    class ExplodingClient:
        def __init__(self, config):
            raise AssertionError("dry-run must not construct the API client")

    monkeypatch.setattr(camera_watch_module, "open_capture", lambda source: capture)
    monkeypatch.setattr(camera_watch_module, "VisionApiClient", ExplodingClient)
    exit_code = camera_watch_module.main(
        [
            "--source", "fake.mp4",
            "--store", str(tmp_path / "camera.json"),
            "--reference", str(reference),
            "--once", "--dry-run", "--interval", "0",
            "--auto-calibrate",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    summary = json.loads(captured.out.strip().splitlines()[-1])
    assert summary["state"] == "INVALID"
    assert summary["action"] == "would_recalibrate"
    assert summary["calibration_attempted"] is False
    assert summary["source"] == "fake.mp4"


def test_cli_auto_calibrate_requires_store_without_dry_run(tmp_path, monkeypatch, capsys):
    reference = write_clean_image(tmp_path, BASE)
    monkeypatch.setattr(
        camera_watch_module,
        "open_capture",
        lambda source: FakeCapture([BASE]),
    )
    exit_code = camera_watch_module.main(
        [
            "--source", "fake.mp4",
            "--reference", str(reference),
            "--auto-calibrate",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["reason"] == "invalid_input"


def test_cli_once_single_frame_waits_instead_of_calling_api(tmp_path, monkeypatch, capsys):
    store, reference = make_store_with_reference(tmp_path)
    capture = FakeCapture([shifted(BASE, 0.4, 0.3)])
    calls = []

    class NeverChatClient:
        def __init__(self, config):
            self.config = config

        def chat(self, prompt, image_bytes):
            calls.append(1)
            raise AssertionError("one frame is not enough for calibration")

    monkeypatch.setattr(camera_watch_module, "VisionApiClient", NeverChatClient)
    monkeypatch.setattr(camera_watch_module, "open_capture", lambda source: capture)
    exit_code = camera_watch_module.main(
        [
            "--source", "fake.mp4",
            "--store", str(tmp_path / "camera.json"),
            "--once", "--auto-calibrate", "--interval", "0",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    summary = json.loads(captured.out.strip().splitlines()[-1])
    assert summary["state"] == "INVALID"
    assert summary["action"] == "waiting_for_frames"
    assert summary["calibration_attempted"] is False
    assert calls == []
    assert store.current_version == 1


def test_cli_rejects_source_that_cannot_be_opened(tmp_path, monkeypatch, capsys):
    make_store(tmp_path)
    reference = write_clean_image(tmp_path, BASE)
    monkeypatch.setattr(
        camera_watch_module,
        "open_capture",
        lambda source: FakeCapture([], fail_open=True),
    )
    exit_code = camera_watch_module.main(
        [
            "--source", "missing.mp4",
            "--store", str(tmp_path / "camera.json"),
            "--reference", str(reference),
            "--once", "--dry-run", "--interval", "0",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["reason"] == "source_unavailable"


def test_cli_network_disconnect_is_an_error_not_normal_eof(tmp_path, monkeypatch, capsys):
    reference = write_clean_image(tmp_path, BASE)
    monkeypatch.setattr(
        camera_watch_module, "open_capture", lambda source: FakeCapture([])
    )
    exit_code = camera_watch_module.main(
        [
            "--source", "rtsp://user:secret@camera.local/live",
            "--reference", str(reference),
            "--dry-run", "--interval", "0", "--reconnect-attempts", "0",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["reason"] == "source_disconnected"
    assert "secret" not in captured.out


def test_cli_local_file_eof_after_frames_is_normal_and_empty_file_is_error(
    tmp_path, monkeypatch, capsys
):
    reference = write_clean_image(tmp_path, BASE)
    monkeypatch.setattr(
        camera_watch_module, "open_capture", lambda source: FakeCapture([BASE])
    )
    exit_code = camera_watch_module.main(
        [
            "--source", "clip.mp4",
            "--reference", str(reference),
            "--dry-run", "--interval", "0",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert json.loads(captured.out.strip().splitlines()[-1])["source"] == "clip.mp4"

    monkeypatch.setattr(
        camera_watch_module, "open_capture", lambda source: FakeCapture([])
    )
    exit_code = camera_watch_module.main(
        [
            "--source", "clip.mp4",
            "--reference", str(reference),
            "--dry-run", "--interval", "0",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["reason"] == "source_empty"


def test_cli_argument_errors_do_not_echo_credentials(capsys):
    with pytest.raises(SystemExit) as error:
        camera_watch_module.main(
            [
                "--source", "rtsp://admin:super-secret@camera.local/live",
                "--unknown-option", "rtsp://admin:another-secret@camera.local/live",
            ]
        )
    captured = capsys.readouterr()
    assert error.value.code == 1
    assert "super-secret" not in captured.err
    assert "another-secret" not in captured.err
    assert captured.out == ""
    assert "invalid arguments" in captured.err


def test_cli_native_stderr_is_silenced_for_open_and_read(tmp_path, monkeypatch, capfd):
    reference = write_clean_image(tmp_path, BASE)
    marker = b"rtsp://admin:super-secret@camera.local/live native warning"

    class LoudCapture(FakeCapture):
        def __init__(self):
            super().__init__(
                [BASE],
                write_marker=marker,
                release_marker=marker,
            )
            import os

            os.write(2, marker)

    monkeypatch.setattr(
        camera_watch_module, "open_capture", lambda source: LoudCapture()
    )
    exit_code = camera_watch_module.main(
        [
            "--source", "rtsp://user:secret@camera.local/live",
            "--reference", str(reference),
            "--once", "--dry-run", "--interval", "0",
        ]
    )
    captured = capfd.readouterr()
    assert exit_code == 0
    assert "native warning" not in captured.out
    assert "native warning" not in captured.err
    assert "super-secret" not in captured.out
    assert "super-secret" not in captured.err
    assert "user:secret" not in captured.out
    assert "user:secret" not in captured.err


def test_cli_network_reconnect_release_and_reopen_are_silenced(
    tmp_path, monkeypatch, capfd
):
    reference = write_clean_image(tmp_path, BASE)
    marker = b"rtsp://admin:super-secret@camera.local/live reconnect-native-log\n"
    first = FakeCapture([], write_marker=marker, release_marker=marker)
    second = FakeCapture([BASE], write_marker=marker, release_marker=marker)
    captures = iter([first, second])
    monkeypatch.setattr(
        camera_watch_module, "open_capture", lambda source: next(captures)
    )
    exit_code = camera_watch_module.main(
        [
            "--source", "rtsp://user:secret@camera.local/live",
            "--reference", str(reference),
            "--once", "--dry-run", "--interval", "0",
            "--reconnect-attempts", "1",
        ]
    )
    captured = capfd.readouterr()
    assert exit_code == 0
    assert first.released is True and second.released is True
    for leaked in (marker.decode(), "super-secret", "user:secret"):
        assert leaked not in captured.out
        assert leaked not in captured.err


def test_cli_keyboard_interrupt_releases_capture_under_isolation(
    tmp_path, monkeypatch, capfd
):
    reference = write_clean_image(tmp_path, BASE)
    marker = b"rtsp://admin:super-secret@camera.local/live interrupt-native-log\n"

    class InterruptingCapture(FakeCapture):
        pass

    capture = InterruptingCapture(
        [BASE], write_marker=marker, release_marker=marker
    )
    monkeypatch.setattr(camera_watch_module, "open_capture", lambda source: capture)

    def interrupt(_seconds):
        raise KeyboardInterrupt()

    monkeypatch.setattr(time, "sleep", interrupt)
    exit_code = camera_watch_module.main(
        [
            "--source", "clip.mp4",
            "--reference", str(reference),
            "--dry-run", "--interval", "0.5",
        ]
    )
    captured = capfd.readouterr()
    assert exit_code == 0
    assert capture.released is True
    for leaked in (marker.decode(), "super-secret"):
        assert leaked not in captured.out
        assert leaked not in captured.err


def test_cli_open_failure_releases_capture_under_isolation(
    tmp_path, monkeypatch, capfd
):
    reference = write_clean_image(tmp_path, BASE)
    marker = b"rtsp://admin:super-secret@camera.local/live failed-open-native-log\n"
    capture = FakeCapture([], fail_open=True, release_marker=marker)
    monkeypatch.setattr(camera_watch_module, "open_capture", lambda source: capture)
    exit_code = camera_watch_module.main(
        [
            "--source", "fake.mp4",
            "--reference", str(reference),
            "--once", "--dry-run", "--interval", "0",
        ]
    )
    captured = capfd.readouterr()
    assert exit_code == 1
    assert capture.released is True
    assert "super-secret" not in captured.out
    assert "super-secret" not in captured.err
    assert "failed-open-native-log" not in captured.out
    assert "failed-open-native-log" not in captured.err


def test_cli_explicit_old_reference_is_detection_only(tmp_path, monkeypatch, capsys):
    store, reference = make_store_with_reference(tmp_path)
    before = (tmp_path / "camera.json").read_bytes()
    old_image = shifted(BASE, 0.1, 0.0)
    old_path = write_clean_image(tmp_path, old_image, name="old.jpg")
    monkeypatch.setattr(
        camera_watch_module, "open_capture", lambda source: FakeCapture([old_image])
    )
    exit_code = camera_watch_module.main(
        [
            "--source", "fake.mp4",
            "--store", str(tmp_path / "camera.json"),
            "--reference", str(old_path),
            "--once", "--dry-run", "--interval", "0",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    summary = json.loads(captured.out.strip().splitlines()[-1])
    assert summary["action"] == "detect_only"
    assert summary["reason"] == "canonical_reference_mismatch"
    assert summary["bed_roi"] is None
    assert summary["persisted"] is False
    assert (tmp_path / "camera.json").read_bytes() == before
    assert store.current_version == 1


def test_cli_reads_a_short_local_synthetic_video_end_to_end(tmp_path, capsys):
    reference = write_clean_image(tmp_path, BASE)
    video_path = tmp_path / "clip.mp4"
    writer = cv2.VideoWriter(
        str(video_path),
        cv2.VideoWriter_fourcc(*"mp4v"),
        5.0,
        (BASE.shape[1], BASE.shape[0]),
    )
    if not writer.isOpened():
        pytest.skip("mp4v VideoWriter is not available in this environment")
    try:
        writer.write(BASE)
        writer.write(variant(BASE, seed=3))
    finally:
        writer.release()
    if not video_path.is_file() or video_path.stat().st_size == 0:
        pytest.skip("video backend did not produce a file")
    exit_code = camera_watch_module.main(
        [
            "--source", str(video_path),
            "--reference", str(reference),
            "--once", "--dry-run", "--interval", "0",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    summary = json.loads(captured.out.strip().splitlines()[-1])
    assert summary["source"] == "clip.mp4"
    assert summary["state"] in {"VALID", "SUSPECT", "INVALID", "PENDING"}
    assert summary["calibration_attempted"] is False


def test_cli_store_reference_sha_mismatch_is_rejected(tmp_path, monkeypatch, capsys):
    store, reference = make_store_with_reference(tmp_path)
    reference_path = tmp_path / reference["path"]
    # External corruption of the canonical file must not be silently used.
    reference_path.write_bytes(reference_path.read_bytes() + b"tampered")
    monkeypatch.setattr(
        camera_watch_module, "open_capture", lambda source: FakeCapture([BASE])
    )
    exit_code = camera_watch_module.main(
        [
            "--source", "fake.mp4",
            "--store", str(tmp_path / "camera.json"),
            "--once", "--dry-run", "--interval", "0",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "SHA-256" in json.loads(captured.out.strip())["error"]
