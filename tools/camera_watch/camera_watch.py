"""Camera displacement detection, state machine and automatic re-calibration.

Design rules (post-audit H1-H7):

* A canonical reference image and its ROIs live together in the versioned
  config.  Small movements are always measured against that canonical pair;
  the saved ROI/reference are never rebased frame-by-frame.  Current-frame
  ROIs are projections of the canonical rectangle corners, so repeated frames
  cannot accumulate axis-aligned bounding-box inflation.
* Motion is estimated from a spatially spread, background-masked inlier set.
  The homography and the similarity affine fit share the same inliers, agree
  with each other at the centre/corners/ROI corners, and must be
  orientation-preserving with no pole inside the frame.  Otherwise the frame
  is unreliable and never drives a warp.
* Re-calibration samples are collected only after invalidation, from the same
  stable current pose, and only while they pass black/blur/duplicate quality
  gates.  Only a fresh healthy same-pose observation may trigger a call,
  including after a cooldown; unhealthy observations never call the API or
  consume an attempt.  Too few usable frames means wait.
* Detection-only fallbacks (mismatched or non-canonical references) report
  ``roi_valid=false`` with null ROIs, stay uncertain and never reset to VALID.
* Successful calibration installs a new canonical reference, clears the
  sample buffer and keeps the cooldown, preventing a success storm.
* The local prototype remains single-writer.  The config store re-reads the
  on-disk snapshot under its instance lock for every write; concurrent
  processes are a documented limitation (see README).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import inspect
import json
import math
import os
import sys
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import cv2
import numpy as np

from .api_client import (
    MissingApiKeyError,
    VisionApiClient,
    VisionApiConfig,
    VisionApiError,
)
from .calibrate import (
    CalibrationConfig,
    CalibrationError,
    CalibrationFrame,
    CalibrationRunResult,
    calibrate_and_save,
    load_image_file,
)
from .models import (
    MotionAssessment,
    MotionThresholds,
    NormalizedRoi,
    RoiValidationError,
    WatchState,
    WatchStatus,
    validate_calibration_rois,
    validate_homography,
    warp_roi,
)
from .roi_store import (
    ConfigCorruptError,
    RoiStore,
    RoiStoreError,
)
from .settings import (
    SettingsError,
    WatchConfig,
    load_settings,
    validate_source_syntax,
)

SSIM_MAX_SIDE = 384
FEATURE_MAX_WIDTH = 640
SQRT2 = math.sqrt(2.0)


# ----------------------------------------------------------------------- helpers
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
    name = Path(text).name
    return name or "<source>"


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _as_gray(image: np.ndarray) -> np.ndarray:
    if image.ndim == 2:
        return image
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)


def _resize_for_ssim(gray: np.ndarray) -> np.ndarray:
    height, width = gray.shape[:2]
    scale = SSIM_MAX_SIDE / max(height, width)
    if scale >= 1.0:
        return gray
    return cv2.resize(
        gray,
        (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
        interpolation=cv2.INTER_AREA,
    )


def structural_similarity(
    reference: np.ndarray, current: np.ndarray, *, max_side: int = SSIM_MAX_SIDE
) -> float:
    """Lightweight global SSIM (no scikit-image dependency)."""

    if not isinstance(reference, np.ndarray) or not isinstance(current, np.ndarray):
        raise ValueError("SSIM inputs must be numpy images")
    if reference.size == 0 or current.size == 0:
        raise ValueError("SSIM inputs must not be empty")
    gray_a = _as_gray(reference)
    gray_b = _as_gray(current)
    if gray_a.shape[:2] != gray_b.shape[:2]:
        gray_b = cv2.resize(
            gray_b, (gray_a.shape[1], gray_a.shape[0]), interpolation=cv2.INTER_AREA
        )
    scale = max_side / max(gray_a.shape[:2])
    if scale < 1.0:
        size = (
            max(1, int(round(gray_a.shape[1] * scale))),
            max(1, int(round(gray_a.shape[0] * scale))),
        )
        gray_a = cv2.resize(gray_a, size, interpolation=cv2.INTER_AREA)
        gray_b = cv2.resize(gray_b, size, interpolation=cv2.INTER_AREA)
    x = gray_a.astype(np.float32)
    y = gray_b.astype(np.float32)
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    kernel = (11, 11)

    def blur(value: np.ndarray) -> np.ndarray:
        return cv2.GaussianBlur(value, kernel, 1.5, borderType=cv2.BORDER_REPLICATE)

    mu_x = blur(x)
    mu_y = blur(y)
    sigma_x = blur(x * x) - mu_x * mu_x
    sigma_y = blur(y * y) - mu_y * mu_y
    sigma_xy = blur(x * y) - mu_x * mu_y
    numerator = (2.0 * mu_x * mu_y + c1) * (2.0 * sigma_xy + c2)
    denominator = (mu_x * mu_x + mu_y * mu_y + c1) * (sigma_x + sigma_y + c2)
    ssim_map = numerator / np.maximum(denominator, 1e-12)
    return float(np.mean(ssim_map))


def frame_quality(
    image: np.ndarray,
    *,
    min_mean: float = 8.0,
    max_mean: float = 247.0,
    min_std: float = 8.0,
    min_sharpness: float = 5.0,
) -> tuple[bool, str]:
    """Cheap calibration-sample quality gate (black/frozen text is elsewhere).

    Returns ``(usable, reason)``.  It rejects nearly black/over-exposed,
    near-uniform and severely blurred frames; duplicate/frozen frames are
    rejected separately by :func:`structural_similarity`.
    """

    if not isinstance(image, np.ndarray) or image.size == 0:
        return False, "empty_frame"
    try:
        gray = _as_gray(image)
    except cv2.error:
        return False, "unsupported_frame"
    if gray.ndim != 2 or gray.shape[0] < 2 or gray.shape[1] < 2:
        return False, "unsupported_frame"
    sample = _resize_for_ssim(gray)
    mean = float(np.mean(sample))
    if mean < min_mean:
        return False, "too_dark"
    if mean > max_mean:
        return False, "too_bright"
    if float(np.std(sample)) < min_std:
        return False, "low_texture"
    laplacian = cv2.Laplacian(sample.astype(np.float32), cv2.CV_32F)
    if float(np.var(laplacian)) < min_sharpness:
        return False, "blurry"
    return True, "ok"


def _is_network_source(source: Any) -> bool:
    text = str(source)
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return False
    return "://" in text and bool(parsed.scheme)


class _AspectMismatch(Exception):
    pass


def _analysis_pair(
    reference: np.ndarray,
    current: np.ndarray,
    thresholds: MotionThresholds,
) -> tuple[np.ndarray, np.ndarray, int, int]:
    """Resize both frames to one common analysis space.

    Different resolutions with the same aspect ratio are mapped to the same
    grid, so a resolution change alone never looks like a zoom.  Cropping or
    aspect-ratio changes are not supported and raise ``_AspectMismatch``.
    """

    if not isinstance(reference, np.ndarray) or not isinstance(current, np.ndarray):
        raise ValueError("assessment inputs must be numpy images")
    if reference.size == 0 or current.size == 0:
        raise ValueError("assessment inputs must not be empty")
    if reference.ndim not in (2, 3) or current.ndim not in (2, 3):
        raise ValueError("assessment inputs must be images")
    h_ref, w_ref = reference.shape[:2]
    h_cur, w_cur = current.shape[:2]
    if min(h_ref, w_ref, h_cur, w_cur) < 2:
        raise ValueError("assessment inputs must be at least 2x2")
    aspect_ref = w_ref / float(h_ref)
    aspect_cur = w_cur / float(h_cur)
    if abs(aspect_ref - aspect_cur) / aspect_ref > thresholds.aspect_ratio_tolerance:
        raise _AspectMismatch()
    scale = min(1.0, FEATURE_MAX_WIDTH / float(max(w_ref, h_ref)))
    width = max(8, int(round(w_ref * scale)))
    height = max(8, int(round(h_ref * scale)))
    gray_ref = cv2.resize(
        _as_gray(reference), (width, height), interpolation=cv2.INTER_AREA
    )
    gray_cur = cv2.resize(
        _as_gray(current), (width, height), interpolation=cv2.INTER_AREA
    )
    return gray_ref, gray_cur, width, height


def _feature_mask(
    shape: tuple[int, int],
    exclude_rois: Sequence[Any] | None,
    margin: float,
) -> np.ndarray | None:
    if not exclude_rois:
        return None
    height, width = shape
    mask = np.full((height, width), 255, dtype=np.uint8)
    for value in exclude_rois:
        try:
            roi = NormalizedRoi.from_any(value)
        except RoiValidationError:
            continue
        x0 = max(0, int(math.floor((roi.x0 - margin) * width)))
        y0 = max(0, int(math.floor((roi.y0 - margin) * height)))
        x1 = min(width, int(math.ceil((roi.x1 + margin) * width)))
        y1 = min(height, int(math.ceil((roi.y1 + margin) * height)))
        if x1 > x0 and y1 > y0:
            mask[y0:y1, x0:x1] = 0
    if cv2.countNonZero(mask) < max(64, int(height * width * 0.02)):
        # The bed/door exclusion leaves too little background.  Do not fall
        # back to unmasked (foreground) matching: return an empty mask so the
        # assessment refuses to claim reliable camera motion.
        return np.zeros_like(mask)
    return mask


def _unreliable_assessment(
    *,
    ssim: float,
    reason: str,
    thresholds: MotionThresholds,
    force_suspect: bool = False,
    **values: Any,
) -> MotionAssessment:
    if force_suspect:
        classification = "suspect"
    else:
        classification = (
            "inconclusive"
            if ssim >= thresholds.ssim_unreliable_threshold
            else "suspect"
        )
    return MotionAssessment(
        reliable=False,
        classification=classification,
        ssim=ssim,
        reason=reason,
        **values,
    )


def _similarity_parameters(affine: np.ndarray) -> tuple[float, float]:
    """Return (positive scale, rotation degrees) for a partial affine."""

    a = float(affine[0, 0])
    b = float(affine[1, 0])
    return math.hypot(a, b), math.degrees(math.atan2(b, a))


def _affine_consistent_with_homography(
    homography_px: np.ndarray,
    affine: np.ndarray,
    probes_px: Sequence[tuple[float, float]],
    *,
    tolerance_px: float,
) -> bool:
    for x, y in probes_px:
        point = np.array([x, y, 1.0], dtype=np.float64)
        projected = homography_px @ point
        if abs(float(projected[2])) < 1e-9:
            return False
        hx = float(projected[0] / projected[2])
        hy = float(projected[1] / projected[2])
        ax = float(affine[0, 0] * x + affine[0, 1] * y + affine[0, 2])
        ay = float(affine[1, 0] * x + affine[1, 1] * y + affine[1, 2])
        if not (math.isfinite(hx) and math.isfinite(hy) and math.isfinite(ax) and math.isfinite(ay)):
            return False
        if math.hypot(hx - ax, hy - ay) > tolerance_px:
            return False
    return True


def assess_motion(
    reference: np.ndarray,
    current: np.ndarray,
    thresholds: MotionThresholds | None = None,
    *,
    exclude_rois: Sequence[Any] | None = None,
    background_mask_margin: float = 0.01,
) -> MotionAssessment:
    """Estimate background camera motion between reference and current frames.

    The returned homography maps normalised reference coordinates to
    normalised current coordinates (same aspect ratio).  Translation is the
    pixel displacement of the image centre divided by the pixel diagonal of
    the common analysis space.  The H and similarity affine are fitted to a
    shared inlier set and must agree at the centre, corners and (optionally)
    the four corners of the masked ROIs.
    """

    thresholds = thresholds or MotionThresholds()
    if (
        isinstance(background_mask_margin, bool)
        or not isinstance(background_mask_margin, (int, float))
        or not math.isfinite(float(background_mask_margin))
        or not (0.0 <= float(background_mask_margin) <= 0.5)
    ):
        raise ValueError("background_mask_margin must be within [0, 0.5]")
    try:
        ssim = structural_similarity(reference, current)
    except (ValueError, cv2.error):
        ssim = 0.0
    try:
        gray_ref, gray_cur, width, height = _analysis_pair(
            reference, current, thresholds
        )
    except _AspectMismatch:
        return _unreliable_assessment(
            ssim=ssim,
            reason="aspect_ratio_mismatch",
            thresholds=thresholds,
            force_suspect=True,
        )
    except ValueError:
        return _unreliable_assessment(
            ssim=ssim,
            reason="invalid_frame",
            thresholds=thresholds,
            force_suspect=True,
        )
    try:
        ssim = structural_similarity(gray_ref, gray_cur)
    except (ValueError, cv2.error):
        ssim = 0.0
    diagonal = math.hypot(float(width), float(height))
    try:
        mask = _feature_mask(
            (height, width), exclude_rois, float(background_mask_margin)
        )
        orb = cv2.ORB_create(nfeatures=int(thresholds.max_features))
        keypoints_ref, descriptors_ref = orb.detectAndCompute(gray_ref, mask)
        keypoints_cur, descriptors_cur = orb.detectAndCompute(gray_cur, mask)
        if (
            descriptors_ref is None
            or descriptors_cur is None
            or len(keypoints_ref) < 2
            or len(keypoints_cur) < 2
        ):
            return _unreliable_assessment(
                ssim=ssim,
                reason="insufficient_features",
                thresholds=thresholds,
            )
        matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=False)
        knn = matcher.knnMatch(descriptors_ref, descriptors_cur, k=2)
        candidates = []
        for pair in knn:
            if len(pair) < 2:
                continue
            first, second = pair[0], pair[1]
            if first.distance < thresholds.ratio_test * second.distance:
                candidates.append(first)
        # Keep only one best match per query/train keypoint: repeated textures
        # otherwise produce many-to-one votes that look artificially strong.
        candidates.sort(key=lambda match: match.distance)
        used_queries: set[int] = set()
        used_trains: set[int] = set()
        good = []
        for match in candidates:
            if match.queryIdx in used_queries or match.trainIdx in used_trains:
                continue
            used_queries.add(match.queryIdx)
            used_trains.add(match.trainIdx)
            good.append(match)
        if len(good) < thresholds.min_good_matches:
            return _unreliable_assessment(
                ssim=ssim,
                reason="insufficient_matches",
                thresholds=thresholds,
                matches=len(good),
            )
        src = np.float32([keypoints_ref[match.queryIdx].pt for match in good])
        dst = np.float32([keypoints_cur[match.trainIdx].pt for match in good])
        ransac_px = max(0.5, float(thresholds.ransac_threshold) * max(width, height))

        homography_px, mask_h = cv2.findHomography(src, dst, cv2.RANSAC, ransac_px)
        if homography_px is None or mask_h is None:
            return _unreliable_assessment(
                ssim=ssim,
                reason="homography_failed",
                thresholds=thresholds,
                matches=len(good),
            )
        h_mask = np.asarray(mask_h).reshape(-1).astype(bool)
        h_inliers = int(h_mask.sum())
        if h_inliers < thresholds.min_inliers:
            return _unreliable_assessment(
                ssim=ssim,
                reason="too_few_homography_inliers",
                thresholds=thresholds,
                matches=len(good),
                h_inliers=h_inliers,
                inliers=h_inliers,
                inlier_ratio=h_inliers / float(len(good)),
            )
        # Fit the similarity affine only to the homography's inliers, then use
        # the affine mask to derive the shared ("common") inlier set.
        affine_px, affine_mask_sub = cv2.estimateAffinePartial2D(
            src[h_mask],
            dst[h_mask],
            method=cv2.RANSAC,
            ransacReprojThreshold=ransac_px,
            maxIters=2000,
            confidence=0.99,
        )
        if affine_px is None or affine_mask_sub is None:
            return _unreliable_assessment(
                ssim=ssim,
                reason="similarity_failed",
                thresholds=thresholds,
                matches=len(good),
                h_inliers=h_inliers,
                inliers=h_inliers,
                inlier_ratio=h_inliers / float(len(good)),
            )
        common_mask = np.zeros(len(good), dtype=bool)
        common_mask[h_mask] = (
            np.asarray(affine_mask_sub).reshape(-1).astype(bool)
        )
        common_count = int(common_mask.sum())
        common_ratio = common_count / float(len(good))
        affine_inlier_ratio = (
            common_count / float(h_inliers) if h_inliers else 0.0
        )
        if (
            common_count < thresholds.min_inliers
            or common_ratio < thresholds.min_inlier_ratio
        ):
            return _unreliable_assessment(
                ssim=ssim,
                reason="too_few_common_inliers",
                thresholds=thresholds,
                matches=len(good),
                h_inliers=h_inliers,
                affine_inliers=common_count,
                affine_inlier_ratio=affine_inlier_ratio,
                inliers=common_count,
                inlier_ratio=common_ratio,
            )
        src_common = src[common_mask]
        dst_common = dst[common_mask]
        try:
            homography_final, _ = cv2.findHomography(
                src_common, dst_common, 0
            )
            affine_final, _ = cv2.estimateAffinePartial2D(
                src_common,
                dst_common,
                method=cv2.RANSAC,
                ransacReprojThreshold=ransac_px,
                maxIters=2000,
                confidence=0.99,
            )
        except cv2.error:
            homography_final, affine_final = None, None
        if (
            homography_final is None
            or affine_final is None
            or not np.all(np.isfinite(homography_final))
            or not np.all(np.isfinite(affine_final))
        ):
            return _unreliable_assessment(
                ssim=ssim,
                reason="transform_fit_failed",
                thresholds=thresholds,
                matches=len(good),
                h_inliers=h_inliers,
                affine_inliers=common_count,
                affine_inlier_ratio=affine_inlier_ratio,
                inliers=common_count,
                inlier_ratio=common_ratio,
            )

        # Normalised homography (same aspect ratio in both analysis grids).
        scale_matrix = np.diag([float(width), float(height), 1.0])
        homography_norm = (
            np.linalg.inv(scale_matrix) @ homography_final @ scale_matrix
        )
        try:
            homography_norm = validate_homography(homography_norm)
        except RoiValidationError:
            return _unreliable_assessment(
                ssim=ssim,
                reason="degenerate_homography",
                thresholds=thresholds,
                matches=len(good),
                h_inliers=h_inliers,
                affine_inliers=common_count,
                affine_inlier_ratio=affine_inlier_ratio,
                inliers=common_count,
                inlier_ratio=common_ratio,
            )

        scale, rotation = _similarity_parameters(affine_final)
        if not (math.isfinite(scale) and math.isfinite(rotation)):
            return _unreliable_assessment(
                ssim=ssim,
                reason="implausible_transform",
                thresholds=thresholds,
                matches=len(good),
                h_inliers=h_inliers,
                affine_inliers=common_count,
                affine_inlier_ratio=affine_inlier_ratio,
                inliers=common_count,
                inlier_ratio=common_ratio,
            )
        centre = np.array([width / 2.0, height / 2.0, 1.0], dtype=np.float64)
        mapped = affine_final @ centre
        dx_px = float(mapped[0]) - width / 2.0
        dy_px = float(mapped[1]) - height / 2.0
        translation = math.hypot(dx_px, dy_px) / diagonal
        if (
            not math.isfinite(translation)
            or not (0.2 <= scale <= 5.0)
            or abs(rotation) > 60.0
            or translation > 1.0
        ):
            return _unreliable_assessment(
                ssim=ssim,
                reason="implausible_transform",
                thresholds=thresholds,
                matches=len(good),
                h_inliers=h_inliers,
                affine_inliers=common_count,
                affine_inlier_ratio=affine_inlier_ratio,
                inliers=common_count,
                inlier_ratio=common_ratio,
            )

        # Spatial support must be spread over the background.  The required
        # span is reduced by the estimated translation because a large shift
        # leaves only the overlapping sub-frame available for matches.  A
        # localized moving foreground block still cannot reach this relaxed
        # span (the audit's 260x180 block in a 640x360 frame has x-span 0.41,
        # while a small estimated shift requires ~0.47).
        xs = src_common[:, 0]
        ys = src_common[:, 1]
        x_span = float(np.max(xs) - np.min(xs)) / float(width)
        y_span = float(np.max(ys) - np.min(ys)) / float(height)
        dx_fraction = abs(dx_px) / float(width)
        dy_fraction = abs(dy_px) / float(height)
        required_x = thresholds.min_inlier_x_span * max(0.2, 1.0 - dx_fraction)
        required_y = thresholds.min_inlier_y_span * max(0.2, 1.0 - dy_fraction)
        grid_rows = max(1, int(thresholds.occupied_grid_rows))
        grid_cols = max(1, int(thresholds.occupied_grid_cols))
        cells = {
            (
                min(grid_rows - 1, int(float(y) / height * grid_rows)),
                min(grid_cols - 1, int(float(x) / width * grid_cols)),
            )
            for x, y in zip(xs, ys)
        }
        # A large shift shrinks the overlap and, with a bed/door mask, can leave
        # only a corner of the background visible.  Relax the cell count with
        # the same overlap factor instead of rejecting a real large move.
        required_cells = max(
            2,
            int(thresholds.min_occupied_cells)
            - int(math.floor(3.0 * (dx_fraction + dy_fraction))),
        )
        if (
            x_span < required_x
            or y_span < required_y
            or len(cells) < required_cells
        ):
            return _unreliable_assessment(
                ssim=ssim,
                reason="insufficient_spatial_support",
                thresholds=thresholds,
                matches=len(good),
                h_inliers=h_inliers,
                affine_inliers=common_count,
                affine_inlier_ratio=affine_inlier_ratio,
                inliers=common_count,
                inlier_ratio=common_ratio,
            )

        probes = [
            (0.0, 0.0),
            (float(width - 1), 0.0),
            (0.0, float(height - 1)),
            (float(width - 1), float(height - 1)),
            (width / 2.0, height / 2.0),
        ]
        if exclude_rois:
            for value in exclude_rois:
                try:
                    roi = NormalizedRoi.from_any(value)
                except RoiValidationError:
                    continue
                probes.extend(
                    [
                        (roi.x0 * width, roi.y0 * height),
                        (roi.x1 * width, roi.y0 * height),
                        (roi.x0 * width, roi.y1 * height),
                        (roi.x1 * width, roi.y1 * height),
                    ]
                )
        consistency_tolerance = (
            thresholds.homography_affine_tolerance * diagonal
        )
        if not _affine_consistent_with_homography(
            homography_final,
            affine_final,
            probes,
            tolerance_px=consistency_tolerance,
        ):
            return _unreliable_assessment(
                ssim=ssim,
                reason="homography_affine_mismatch",
                thresholds=thresholds,
                matches=len(good),
                h_inliers=h_inliers,
                affine_inliers=common_count,
                affine_inlier_ratio=affine_inlier_ratio,
                inliers=common_count,
                inlier_ratio=common_ratio,
            )

        if (
            translation > thresholds.large_translation
            or scale < thresholds.large_min_scale
            or scale > thresholds.large_max_scale
            or abs(rotation) > thresholds.large_rotation_deg
        ):
            classification = "large"
            reason = "large_motion"
        elif (
            translation <= thresholds.small_max_translation
            and thresholds.small_min_scale <= scale <= thresholds.small_max_scale
            and abs(rotation) <= thresholds.small_max_rotation_deg
            and common_ratio >= thresholds.small_min_inlier_ratio
        ):
            classification = "small"
            reason = "small_motion"
        else:
            classification = "suspect"
            reason = "intermediate_motion"
        return MotionAssessment(
            reliable=True,
            classification=classification,
            translation=float(translation),
            scale=float(scale),
            rotation_deg=float(rotation),
            inliers=common_count,
            matches=len(good),
            inlier_ratio=float(common_ratio),
            h_inliers=h_inliers,
            affine_inliers=common_count,
            affine_inlier_ratio=float(affine_inlier_ratio),
            ssim=float(ssim),
            reason=reason,
            homography=homography_norm.tolist(),
            reference_index=-1,
        )
    except cv2.error:
        return _unreliable_assessment(
            ssim=ssim,
            reason="opencv_error",
            thresholds=thresholds,
        )


# ------------------------------------------------------------------------ models
@dataclass
class ReferenceFrame:
    image: np.ndarray
    path: str | None = None
    sha256: str | None = None
    lighting: str = "unknown"


@dataclass
class WatchResult:
    state: WatchState
    action: str
    reason: str
    assessment: MotionAssessment | None = None
    reference_attempts: list[MotionAssessment] = field(default_factory=list)
    reference_index: int = -1
    uncertain: bool = False
    # True only when bed_roi/door_roi are verified for this frame (a canonical
    # projection, recovery, or a newly accepted calibration).  Detection-only
    # fallbacks output no usable ROI and keep this false.
    roi_valid: bool = False
    bed_roi: list[float] | None = None
    door_roi: list[float] | None = None
    calibration_attempted: bool = False
    calibration: CalibrationRunResult | None = None
    saved_version: int | None = None
    persisted: bool = False
    error: str | None = None

    def to_dict(
        self,
        *,
        include_homography: bool = False,
        include_reference_attempts: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "state": self.state.value,
            "action": self.action,
            "reason": self.reason,
            "uncertain": self.uncertain,
            "roi_valid": self.roi_valid,
            "reference_index": self.reference_index,
            "bed_roi": self.bed_roi,
            "door_roi": self.door_roi,
            "calibration_attempted": self.calibration_attempted,
            "saved_version": self.saved_version,
            "persisted": self.persisted,
            "error": self.error,
        }
        if self.assessment is not None:
            payload["assessment"] = self.assessment.to_dict(
                include_homography=include_homography
            )
        if include_reference_attempts:
            payload["reference_attempts"] = [
                item.to_dict(include_homography=include_homography)
                for item in self.reference_attempts
            ]
        if self.calibration is not None:
            payload["calibration"] = self.calibration.to_dict(
                include_observations=False
            )
        return payload


# ----------------------------------------------------------------------- watcher
class CameraWatcher:
    """Canonical-reference watcher, state machine and auto-recalibration."""

    def __init__(
        self,
        *,
        references: Sequence[Any],
        store: RoiStore | None = None,
        client: VisionApiClient | None = None,
        config: WatchConfig | None = None,
        calibrate_fn: Callable[[list[CalibrationFrame]], CalibrationRunResult] | None = None,
        clock: Callable[[], float] | None = None,
        canonical_aligned: bool = True,
    ) -> None:
        self.config = config or WatchConfig()
        self.config.validate()
        self.store = store
        self.client = client
        self.dry_run = bool(self.config.dry_run)
        self._clock = clock or time.monotonic
        self._calibrate_fn = calibrate_fn
        self.references = self._normalize_references(references)
        if not self.references:
            raise ValueError("at least one reference frame is required")
        if (
            self.config.auto_calibrate
            and not self.dry_run
            and store is None
            and calibrate_fn is None
        ):
            raise ValueError(
                "auto_calibrate requires --store when no calibrate_fn is supplied"
            )
        self.state = WatchState.VALID
        self._suspect_streak = 0
        self._attempts = 0
        self._last_attempt: float | None = None
        self._pending_reason = ""
        self._last_reason = ""
        self._last_action = ""
        self._last_frame: np.ndarray | None = None
        self._calibration_frames: deque[CalibrationFrame] = deque(
            maxlen=self.config.frame_buffer_size
        )
        self._calibration_seed_at: float | None = None
        self._last_calibration_frames: list[CalibrationFrame] = []
        self._current_bed_roi: list[float] | None = None
        self._current_door_roi: list[float] | None = None
        self._roi_limits = (
            store.limits if store is not None else self.config.calibration.limits
        )
        if self.store is not None:
            current = self.store.current
            if current is not None:
                self._current_bed_roi = list(current["bed_roi"])
                self._current_door_roi = (
                    list(current["door_roi"])
                    if current.get("door_roi") is not None
                    else None
                )
        self._calibrate_align(store, canonical_aligned)
        self._reference_quality = [
            frame_quality(
                item.image,
                min_mean=self.config.min_frame_mean,
                max_mean=self.config.max_frame_mean,
                min_std=self.config.min_frame_std,
                min_sharpness=self.config.min_frame_sharpness,
            )
            for item in self.references
        ]

    def _calibrate_align(
        self, store: RoiStore | None, canonical_aligned: bool
    ) -> None:
        self._canonical_aligned = bool(canonical_aligned)
        self._canonical_index = 0
        stored = None
        if store is not None:
            current = store.current
            if current is not None:
                stored = current.get("reference")
        if not isinstance(stored, Mapping):
            return
        stored_sha = str(stored.get("sha256", "")).lower()
        if not stored_sha:
            return
        matches = [
            index
            for index, reference in enumerate(self.references)
            if reference.sha256 and reference.sha256.lower() == stored_sha
        ]
        if matches:
            self._canonical_index = matches[0]
        else:
            # A canonical reference exists in the store but none of the
            # provided references is that frame.  Detection is still allowed,
            # but ROI warping and automatic calibration are refused.
            self._canonical_aligned = False
            self._canonical_index = 0

    @staticmethod
    def _normalize_references(references: Sequence[Any]) -> list[ReferenceFrame]:
        result: list[ReferenceFrame] = []
        for item in references:
            if isinstance(item, ReferenceFrame):
                if not isinstance(item.image, np.ndarray) or item.image.size == 0:
                    raise ValueError("reference frame image must be non-empty")
                result.append(item)
            elif isinstance(item, np.ndarray) and item.size > 0:
                result.append(ReferenceFrame(image=item))
            else:
                raise ValueError(
                    "references must be ReferenceFrame objects or numpy images"
                )
        return result

    # ------------------------------------------------------------------ status
    @property
    def status(self) -> WatchStatus:
        return WatchStatus(
            state=self.state,
            suspect_streak=self._suspect_streak,
            calibration_attempts=self._attempts,
            last_reason=self._last_reason,
            last_action=self._last_action,
        )

    @property
    def bed_roi(self) -> list[float] | None:
        """Canonical (saved) bed ROI; per-frame projections are in results."""

        return list(self._current_bed_roi) if self._current_bed_roi else None

    @property
    def door_roi(self) -> list[float] | None:
        return list(self._current_door_roi) if self._current_door_roi else None

    @property
    def canonical_aligned(self) -> bool:
        return self._canonical_aligned

    @property
    def canonical_reference_index(self) -> int:
        return self._canonical_index

    @property
    def canonical_reference_usable(self) -> bool:
        if not self.references:
            return False
        return bool(self._reference_quality[self._canonical_index][0])

    def _set_state(self, state: WatchState, result: WatchResult) -> None:
        self.state = state
        result.state = state

    def _finish(self, result: WatchResult) -> WatchResult:
        self._last_reason = result.reason
        self._last_action = result.action
        return result

    def _exclude_rois(self) -> list[list[float]] | None:
        rois: list[list[float]] = []
        if self._canonical_aligned:
            if self._current_bed_roi is not None:
                rois.append(self._current_bed_roi)
            if self._current_door_roi is not None:
                rois.append(self._current_door_roi)
        return rois or None

    def _frame_quality(self, frame: np.ndarray) -> tuple[bool, str]:
        return frame_quality(
            frame,
            min_mean=self.config.min_frame_mean,
            max_mean=self.config.max_frame_mean,
            min_std=self.config.min_frame_std,
            min_sharpness=self.config.min_frame_sharpness,
        )

    # --------------------------------------------------------------- selection
    def _select_reference(
        self, frame: np.ndarray
    ) -> tuple[MotionAssessment, list[MotionAssessment], bool]:
        attempts: list[MotionAssessment] = []
        exclude = self._exclude_rois()
        for index, reference in enumerate(self.references):
            usable, _reason = self._reference_quality[index]
            if not usable:
                continue
            parameters = inspect.signature(assess_motion).parameters
            if "background_mask_margin" in parameters or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            ):
                assessment = assess_motion(
                    reference.image,
                    frame,
                    self.config.thresholds,
                    exclude_rois=exclude,
                    background_mask_margin=self.config.background_mask_margin,
                )
            else:
                # Compatibility with older monkeypatched assessments.
                assessment = assess_motion(
                    reference.image,
                    frame,
                    self.config.thresholds,
                    exclude_rois=exclude,
                )
            assessment.reference_index = index
            attempts.append(assessment)
        if not attempts:
            assessment = MotionAssessment(
                reliable=False,
                classification="suspect",
                reason="reference_unusable",
                reference_index=self._canonical_index,
            )
            return assessment, attempts, True
        reliable = [item for item in attempts if item.reliable]
        # The canonical reference is the anchor for the saved ROI coordinate
        # system.  If it has reliable geometry, use it even when an extra
        # (possibly unregistered) lighting reference appears to match better:
        # otherwise an old-pose reference could mask a real large shift.
        canonical = next(
            (
                item
                for item in reliable
                if item.reference_index == self._canonical_index
            ),
            None,
        )
        if canonical is not None:
            return canonical, attempts, False
        if reliable:
            selected = min(
                reliable,
                key=lambda item: (
                    item.translation
                    + abs(item.scale - 1.0)
                    + abs(item.rotation_deg) / 90.0,
                    item.reference_index,
                ),
            )
            return selected, attempts, False
        selected = max(
            attempts, key=lambda item: (item.ssim, -item.reference_index)
        )
        return selected, attempts, True

    # ------------------------------------------------------- calibration samples
    def _clear_calibration_frames(self) -> None:
        self._calibration_frames.clear()
        self._last_calibration_frames = []
        self._calibration_seed_at = None

    def note_capture_interruption(self, reason: str = "capture_interrupted") -> None:
        """Invalidate the calibration sample buffer after a stream interruption.

        The CLI calls this when a network read fails (including before a
        reconnect).  Frames collected before the gap must never be combined
        with frames after it; a new same-pose sample set is required.
        """

        del reason
        self._clear_calibration_frames()

    def _collect_calibration_frame(self, frame: np.ndarray) -> str:
        """Observe one calibration frame and return its sampling outcome.

        ``unhealthy``  - quality gate failed; the buffer is unchanged.
        ``duplicate``  - healthy but a frozen/duplicate of an existing sample.
        ``collected``  - healthy, same current pose, appended as a new sample
                         (a pose change resets the buffer to this frame first).
        """

        usable, _reason = self._frame_quality(frame)
        if not usable:
            return "unhealthy"
        now = self._clock()
        if (
            self._calibration_frames
            and self._calibration_seed_at is not None
            and now - self._calibration_seed_at
            > self.config.calibration_sample_max_age_seconds
        ):
            self._clear_calibration_frames()
        seed = self._calibration_frames[0] if self._calibration_frames else None
        if seed is not None:
            pose = assess_motion(
                seed.image,
                frame,
                self.config.thresholds,
                exclude_rois=None,
            )
            if not pose.reliable or pose.classification != "small":
                self._clear_calibration_frames()
            else:
                for existing in self._calibration_frames:
                    try:
                        similarity = structural_similarity(existing.image, frame)
                    except (ValueError, cv2.error):
                        similarity = 0.0
                    if similarity >= self.config.duplicate_ssim_threshold:
                        return "duplicate"
        if not self._calibration_frames:
            self._calibration_seed_at = now
        self._calibration_frames.append(
            CalibrationFrame(image=frame.copy(), lighting="unknown")
        )
        return "collected"

    def _calibration_ready(self) -> bool:
        return len(self._calibration_frames) >= self.config.min_calibration_frames

    def _cooldown_remaining(self) -> float:
        if self._last_attempt is None:
            return 0.0
        return max(
            0.0,
            self.config.calibration_cooldown_seconds
            - (self._clock() - self._last_attempt),
        )

    def _attempt_calibration(self, result: WatchResult) -> WatchResult:
        if self._attempts >= self.config.max_calibration_attempts:
            self._set_state(WatchState.PENDING, result)
            result.action = "awaiting_manual"
            result.reason = self._pending_reason or "max_attempts_reached"
            return self._finish(result)
        frames = list(self._calibration_frames)
        self._last_calibration_frames = frames
        self._attempts += 1
        self._last_attempt = self._clock()
        result.calibration_attempted = True
        calibrate_fn = self._calibrate_fn or self._default_calibrate
        try:
            calibration = calibrate_fn(frames)
        except MissingApiKeyError as exc:
            return self._pending_from_error(result, "missing_api_key", str(exc))
        except (VisionApiError, CalibrationError, RoiStoreError) as exc:
            return self._pending_from_error(result, "calibration_error", str(exc))
        except Exception as exc:  # noqa: BLE001 - a calibrator must not kill the loop
            return self._pending_from_error(
                result, "calibration_error", self._safe_error(exc)
            )
        result.calibration = calibration
        if calibration.accepted and calibration.saved:
            return self._apply_calibration(calibration, result)
        if calibration.accepted:  # accepted logically but not persisted
            return self._pending_from_error(result, "calibration_not_saved", "")
        reason = calibration.reason or calibration.status or "calibration_pending"
        message = reason if calibration.status == "error" else ""
        return self._pending_from_error(result, reason, message)

    def _default_calibrate(
        self, frames: list[CalibrationFrame]
    ) -> CalibrationRunResult:
        if self.client is None:
            raise CalibrationError("no API client configured")
        return calibrate_and_save(
            frames,
            self.client,
            store=self.store,
            config=self.config.calibration,
            operator="auto",
            source="grid-api",
            dry_run=self.dry_run,
        )

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        if isinstance(exc, (VisionApiError, CalibrationError, RoiStoreError)):
            return str(exc)
        return type(exc).__name__

    def _pending_from_error(
        self, result: WatchResult, reason: str, message: str
    ) -> WatchResult:
        self._set_state(WatchState.PENDING, result)
        self._pending_reason = reason
        result.action = "pending"
        result.reason = reason
        if message:
            result.error = message
        return self._finish(result)

    def _apply_calibration(
        self, calibration: CalibrationRunResult, result: WatchResult
    ) -> WatchResult:
        try:
            bed, door = validate_calibration_rois(
                calibration.bed_roi, calibration.door_roi, self._roi_limits
            )
        except (RoiValidationError, TypeError, KeyError):
            return self._pending_from_error(result, "invalid_calibration_roi", "")
        frames = self._last_calibration_frames
        representative: CalibrationFrame | None = None
        if (
            calibration.representative_index is not None
            and 0 <= calibration.representative_index < len(frames)
        ):
            representative = frames[calibration.representative_index]
        if representative is None and self._last_frame is not None:
            representative = CalibrationFrame(image=self._last_frame)
        reference = calibration.reference or {}
        if not isinstance(reference, Mapping):
            reference = {}
        self.references = []
        if representative is not None:
            self.references = [
                ReferenceFrame(
                    image=representative.image.copy(),
                    path=reference.get("path"),
                    sha256=reference.get("sha256"),
                    lighting=representative.lighting,
                )
            ]
        self._canonical_index = 0
        self._canonical_aligned = True
        self._reference_quality = [
            self._frame_quality(item.image) for item in self.references
        ]
        self._current_bed_roi = bed.to_list()
        self._current_door_roi = door.to_list() if door is not None else None
        self._suspect_streak = 0
        self._attempts = 0
        # Keep _last_attempt: the success path must still respect the cooldown
        # before another automatic calibration can be bought.
        self._pending_reason = ""
        self._clear_calibration_frames()
        self._set_state(WatchState.VALID, result)
        result.action = "recalibrated"
        result.reason = "calibration_accepted"
        result.saved_version = calibration.version
        result.persisted = bool(calibration.saved)
        result.bed_roi = self._current_bed_roi
        result.door_roi = self._current_door_roi
        result.roi_valid = True
        return self._finish(result)

    def _waiting_actions(
        self, result: WatchResult, *, cooldown: float
    ) -> WatchResult:
        if not self._calibration_ready():
            result.action = "waiting_for_frames"
            result.reason = "insufficient_calibration_frames"
            return self._finish(result)
        if cooldown > 0:
            result.action = "calibration_cooldown"
            result.reason = "calibration_cooldown"
            return self._finish(result)
        return self._attempt_calibration(result)

    def _maybe_auto_calibrate(
        self, result: WatchResult, frame: np.ndarray
    ) -> WatchResult:
        """Collect the current frame and, when legal, buy one calibration."""

        if not self.config.auto_calibrate or self.dry_run:
            return self._finish(result)
        if not self._canonical_aligned:
            result.action = "detect_only"
            result.reason = "canonical_reference_mismatch"
            return self._finish(result)
        if self._calibrate_fn is None and self.client is None:
            self._pending_reason = "api_unavailable"
            self._set_state(WatchState.PENDING, result)
            result.action = "pending"
            result.reason = "api_unavailable"
            return self._finish(result)
        outcome = self._collect_calibration_frame(frame)
        if outcome != "collected":
            # A black/frozen/duplicate frame is not a fresh observation.  It
            # must not trigger a retry (even after the cooldown expired) or
            # consume an attempt; the existing buffer stays untouched.
            result.action = "waiting_for_frames"
            result.reason = (
                "calibration_sample_unhealthy"
                if outcome == "unhealthy"
                else "calibration_sample_duplicate"
            )
            return self._finish(result)
        if self._attempts >= self.config.max_calibration_attempts:
            self._set_state(WatchState.PENDING, result)
            result.action = "awaiting_manual"
            result.reason = self._pending_reason or "max_attempts_reached"
            return self._finish(result)
        return self._waiting_actions(result, cooldown=self._cooldown_remaining())

    def _after_invalid(
        self, result: WatchResult, frame: np.ndarray
    ) -> WatchResult:
        if not self.config.auto_calibrate:
            return self._finish(result)
        if self.dry_run:
            result.action = "would_recalibrate"
            result.reason = f"{result.reason}_dry_run"
            return self._finish(result)
        return self._maybe_auto_calibrate(result, frame)

    def _enter_invalid(
        self, reason: str, result: WatchResult, frame: np.ndarray
    ) -> WatchResult:
        self._set_state(WatchState.INVALID, result)
        self._suspect_streak = 0
        result.action = "invalid"
        result.reason = reason or "invalid_calibration"
        self._clear_calibration_frames()
        return self._after_invalid(result, frame)

    # ------------------------------------------------------------------ warping
    def _project_rois(
        self, assessment: MotionAssessment
    ) -> tuple[list[float] | None, list[float] | None]:
        """Project the canonical rectangle corners through a small motion."""

        if assessment.homography is None:
            raise RoiValidationError("missing homography")
        new_bed: list[float] | None = None
        new_door: list[float] | None = None
        if self._current_bed_roi is not None:
            # Always start from the stable canonical rectangle; never from a
            # previously projected axis-aligned bbox.
            new_bed = warp_roi(
                self._current_bed_roi,
                assessment.homography,
                kind="bed",
                limits=self._roi_limits,
            )
            if self._current_door_roi is not None:
                new_door = warp_roi(
                    self._current_door_roi,
                    assessment.homography,
                    kind="door",
                    limits=self._roi_limits,
                )
            if new_door is not None:
                validate_calibration_rois(new_bed, new_door, self._roi_limits)
        return new_bed, new_door

    def _try_recover_canonical_pose(
        self, result: WatchResult, assessment: MotionAssessment
    ) -> WatchResult | None:
        """Return to VALID when an invalid/pending camera is back at canonical.

        Only enabled with automatic recalibration: this avoids buying an API
        calibration for a merely transient excursion, while preserving the
        previously documented sticky ``INVALID`` behaviour when automatic
        recalibration is off.
        """

        if not (self.config.auto_calibrate and not self.dry_run):
            return None
        if not self._canonical_aligned:
            return None
        if (
            assessment.reference_index != self._canonical_index
            or not assessment.reliable
            or assessment.classification != "small"
        ):
            return None
        try:
            new_bed, new_door = self._project_rois(assessment)
        except RoiValidationError:
            return None
        self._suspect_streak = 0
        self._attempts = 0
        self._pending_reason = ""
        self._clear_calibration_frames()
        self._set_state(WatchState.VALID, result)
        result.action = "recovered"
        result.reason = "canonical_pose_restored"
        result.bed_roi = new_bed if new_bed is not None else self.bed_roi
        result.door_roi = new_door if new_door is not None else self.door_roi
        result.roi_valid = new_bed is not None
        return self._finish(result)

    def _handle_unverified_reference(
        self, result: WatchResult, assessment: MotionAssessment
    ) -> WatchResult:
        """Detection-only handling when the canonical geometry is not usable.

        No current ROI may be claimed.  Extra references may tell us a move
        happened (or was too uncertain to tell), but they cannot re-anchor the
        saved ROI coordinate system, and a detection fallback must never reset
        a suspect/invalid state back to VALID.
        """

        result.bed_roi = None
        result.door_roi = None
        result.roi_valid = False
        result.uncertain = True
        reason = (
            "canonical_reference_mismatch"
            if not self._canonical_aligned
            else "noncanonical_reference_selected"
        )
        classification = assessment.classification
        if classification == "large":
            self._suspect_streak = 0
            self._set_state(WatchState.INVALID, result)
            result.action = "detect_only"
            result.reason = reason
            return self._finish(result)
        if classification in {"small", "suspect"}:
            self._suspect_streak += 1
            if self._suspect_streak >= self.config.suspect_confirmations:
                self._set_state(WatchState.INVALID, result)
            else:
                self._set_state(WatchState.SUSPECT, result)
            result.action = "detect_only"
            result.reason = reason
            return self._finish(result)
        # Inconclusive is not evidence of movement, but it is also not a
        # verified canonical projection.  Stay conservatively SUSPECT (never
        # keep/return VALID), reset the movement streak and expose no ROI.
        self._suspect_streak = 0
        self._set_state(WatchState.SUSPECT, result)
        result.action = "hold"
        result.reason = reason
        return self._finish(result)

    def _handle_small(
        self, result: WatchResult, assessment: MotionAssessment, frame: np.ndarray
    ) -> WatchResult:
        if (
            not self._canonical_aligned
            or assessment.reference_index != self._canonical_index
        ):
            return self._handle_unverified_reference(result, assessment)
        try:
            new_bed, new_door = self._project_rois(assessment)
        except RoiValidationError:
            result.action = "suspect"
            result.reason = "roi_warp_invalid"
            self._suspect_streak += 1
            if self._suspect_streak >= self.config.suspect_confirmations:
                return self._enter_invalid("roi_warp_invalid", result, frame)
            self._set_state(WatchState.SUSPECT, result)
            return self._finish(result)

        self._suspect_streak = 0
        self._set_state(WatchState.VALID, result)
        if new_bed is not None:
            result.bed_roi = new_bed
            result.door_roi = new_door
            result.roi_valid = True
            result.action = "warp"
            result.reason = "small_motion"
        else:
            result.roi_valid = False
            result.action = "none"
            result.reason = "small_motion_without_roi"
        # No config/reference writes: canonical geometry and reference remain
        # fixed for the whole run, so a restart cannot reapply an old offset.
        result.persisted = False
        result.saved_version = None
        return self._finish(result)

    # ----------------------------------------------------------------- process
    def process_frame(self, frame: np.ndarray) -> WatchResult:
        if not isinstance(frame, np.ndarray) or frame.size == 0:
            raise ValueError("frame must be a non-empty numpy image")
        self._last_frame = frame.copy()
        selected, attempts, uncertain = self._select_reference(frame)
        result = WatchResult(
            state=self.state,
            action="none",
            reason="",
            assessment=selected,
            reference_attempts=attempts,
            reference_index=selected.reference_index,
            uncertain=uncertain,
            bed_roi=self.bed_roi,
            door_roi=self.door_roi,
        )
        anchor_ok = (
            self._canonical_aligned
            and selected.reference_index == self._canonical_index
        )
        if not anchor_ok:
            # Extra/mismatched references may support detection, but never
            # output ROIs in their unknown coordinate system.
            result.bed_roi = None
            result.door_roi = None
            result.uncertain = True
        result.roi_valid = False

        if not self.canonical_reference_usable:
            if self.state in (WatchState.VALID, WatchState.SUSPECT):
                self._set_state(WatchState.INVALID, result)
                self._suspect_streak = 0
                result.action = "invalid"
                result.reason = "reference_unusable"
                self._clear_calibration_frames()
                return self._after_invalid(result, frame)
            if self.state in (WatchState.INVALID, WatchState.PENDING):
                result.reason = self._last_reason or "reference_unusable"
                if self.config.auto_calibrate and not self.dry_run:
                    return self._maybe_auto_calibrate(result, frame)
                result.action = "awaiting_manual"
                result.reason = (
                    "dry_run" if self.dry_run else (self._pending_reason or result.reason)
                )
                return self._finish(result)
            result.action = "awaiting_manual"
            result.reason = self._pending_reason or "reference_unusable"
            return self._finish(result)

        if (
            self.state in (WatchState.INVALID, WatchState.PENDING)
            and self.config.auto_calibrate
            and not self.dry_run
        ):
            recovered = self._try_recover_canonical_pose(result, selected)
            if recovered is not None:
                return recovered

        if self.state == WatchState.PENDING:
            if self.config.auto_calibrate and not self.dry_run:
                return self._maybe_auto_calibrate(result, frame)
            if self.config.auto_calibrate and self.dry_run:
                result.action = "awaiting_manual"
                result.reason = "dry_run"
            else:
                result.action = "awaiting_manual"
                result.reason = self._pending_reason or "pending"
            return self._finish(result)

        if self.state == WatchState.INVALID:
            result.action = "none"
            result.reason = self._last_reason or "invalid"
            if self.config.auto_calibrate and not self.dry_run:
                return self._maybe_auto_calibrate(result, frame)
            return self._finish(result)

        if not anchor_ok:
            return self._handle_unverified_reference(result, selected)

        classification = selected.classification
        if classification == "large":
            return self._enter_invalid(
                selected.reason or "large_motion", result, frame
            )
        if classification == "small":
            return self._handle_small(result, selected, frame)
        if classification == "suspect":
            self._suspect_streak += 1
            if self._suspect_streak >= self.config.suspect_confirmations:
                return self._enter_invalid(
                    selected.reason or "suspicious_motion", result, frame
                )
            self._set_state(WatchState.SUSPECT, result)
            result.action = "suspect"
            result.reason = selected.reason or "suspicious_motion"
            return self._finish(result)
        # Inconclusive: no reliable evidence of a camera move and no reliable
        # evidence of stability.  It breaks the consecutive suspect streak,
        # but unverified geometry must never keep or restore VALID (H3c); stay
        # SUSPECT with no usable ROI.
        self._suspect_streak = 0
        self._set_state(WatchState.SUSPECT, result)
        result.bed_roi = None
        result.door_roi = None
        result.roi_valid = False
        result.uncertain = True
        result.action = "hold"
        result.reason = selected.reason or "inconclusive_geometry"
        return self._finish(result)


# ----------------------------------------------------------------------------- CLI
def open_capture(source: str) -> cv2.VideoCapture:
    return cv2.VideoCapture(source)


@contextlib.contextmanager
def _silenced_native_stderr(*, strict: bool = False):
    """Temporarily point OS-level stderr at the null device.

    OpenCV/FFmpeg write backend diagnostics directly to file descriptor 2,
    bypassing Python logging.  Those messages can contain RTSP URLs with
    credentials, so camera-source I/O is performed while fd 2 is silent.
    """

    try:
        sys.stderr.flush()
        saved_fd = os.dup(2)
        null_fd = os.open(os.devnull, os.O_WRONLY)
    except OSError as exc:
        if strict:
            raise RuntimeError("native stderr isolation is unavailable") from exc
        yield
        return
    try:
        os.dup2(null_fd, 2)
        yield
    finally:
        try:
            sys.stderr.flush()
        except Exception:  # pragma: no cover - best effort restore
            pass
        try:
            os.dup2(saved_fd, 2)
        finally:
            os.close(saved_fd)
            os.close(null_fd)


class _ArgumentParser(argparse.ArgumentParser):
    """Never echo raw argv tokens: unknown arguments may contain credentials."""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: invalid arguments\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="python -m tools.camera_watch.camera_watch",
        description=(
            "Watch a video file or RTSP stream for camera displacement and "
            "optionally trigger re-calibration. Local prototype."
        ),
    )
    parser.add_argument("--source", help="video file path or RTSP URL")
    parser.add_argument("--store", help="calibration config JSON")
    parser.add_argument(
        "--reference",
        action="append",
        default=None,
        help="clean reference image (repeatable); defaults to the store reference",
    )
    parser.add_argument("--reference-dir", help="directory for new reference frames")
    parser.add_argument("--camera-id")
    parser.add_argument("--interval", type=float)
    parser.add_argument("--once", action="store_true", help="process one frame and exit")
    parser.add_argument(
        "--dry-run", action="store_true", help="no config writes and no API calls"
    )
    parser.add_argument("--auto-calibrate", action="store_true")
    parser.add_argument("--api-url", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--api-key-env", default=None)
    parser.add_argument(
        "--reasoning-effort",
        default=None,
        help="optional API reasoning_effort: none, low, medium, high",
    )
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--max-retries", type=int)
    parser.add_argument("--max-response-bytes", type=int)
    parser.add_argument(
        "--max-in-flight",
        type=int,
        help="maximum concurrent API transport workers (1-16)",
    )
    parser.add_argument("--grid")
    parser.add_argument("--min-confidence", type=float)
    parser.add_argument("--min-consensus", type=int)
    parser.add_argument("--min-iou", type=float)
    parser.add_argument("--max-frames", type=int)
    parser.add_argument("--suspect-confirmations", type=int)
    parser.add_argument("--cooldown", type=float)
    parser.add_argument("--max-attempts", type=int)
    parser.add_argument("--min-calibration-frames", type=int)
    parser.add_argument("--reconnect-attempts", type=int)
    parser.add_argument("--config", help="YAML settings file (CLI values override it)")
    return parser


def _error_summary(reason: str, message: str) -> dict[str, Any]:
    return {"status": "error", "reason": reason, "error": message}


def _load_references(
    reference_paths: Sequence[str] | None, store: RoiStore | None
) -> list[ReferenceFrame]:
    if reference_paths:
        references: list[ReferenceFrame] = []
        for image_path in reference_paths:
            image = load_image_file(image_path)
            try:
                digest = sha256_file(image_path)
            except OSError:
                digest = None
            references.append(
                ReferenceFrame(
                    image=image,
                    path=str(image_path),
                    sha256=digest,
                    lighting="unknown",
                )
            )
        return references
    if store is None:
        raise ValueError("either --reference or --store is required")
    current = store.current
    if current is None or not current.get("reference"):
        raise ValueError("store has no reference frame; pass --reference")
    stored = current["reference"]
    path = store.resolve_reference_path(stored["path"])
    image = load_image_file(path)
    try:
        digest = sha256_file(path)
    except OSError as exc:
        raise ValueError("reference frame could not be hashed") from exc
    expected = str(stored.get("sha256", "")).lower()
    if expected and digest.lower() != expected:
        raise ValueError("reference frame SHA-256 does not match the config")
    return [
        ReferenceFrame(
            image=image,
            path=stored["path"],
            sha256=expected or digest,
            lighting=str(stored.get("lighting", "unknown")),
        )
    ]


def _open_capture_safely(source: str) -> cv2.VideoCapture:
    strict = _is_network_source(source)
    with _silenced_native_stderr(strict=strict):
        return open_capture(source)


def _read_capture_safely(
    capture: cv2.VideoCapture, *, network: bool
) -> tuple[bool, np.ndarray | None]:
    with _silenced_native_stderr(strict=network):
        ok, frame = capture.read()
    return ok, frame


def _release_capture_safely(capture: cv2.VideoCapture, *, network: bool) -> None:
    """Release a capture inside the same native-stderr isolation boundary."""

    try:
        with _silenced_native_stderr(strict=network):
            capture.release()
    except Exception:  # pragma: no cover - best effort, never mask the loop
        pass


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        api_overrides: dict[str, Any] = {}
        for cli_name, field_name in (
            ("api_url", "url"),
            ("model", "model"),
            ("api_key_env", "api_key_env"),
            ("reasoning_effort", "reasoning_effort"),
            ("timeout", "timeout"),
            ("max_retries", "max_retries"),
            ("max_response_bytes", "max_response_bytes"),
            ("max_in_flight", "max_in_flight_requests"),
        ):
            value = getattr(args, cli_name)
            if value is not None:
                api_overrides[field_name] = value
        settings = load_settings(
            args.config,
            resolve_source=args.source is None,
            api_overrides=api_overrides,
            validate_api=False,
        )
        source = args.source if args.source is not None else settings.source
        if not source or not source.strip():
            _print_line(
                _error_summary("missing_source", "--source or config.source is required")
            )
            return 1
        try:
            source = validate_source_syntax(source)
        except SettingsError as exc:
            _print_line(_error_summary("invalid_input", str(exc)))
            return 1
        store_path = args.store if args.store is not None else settings.store
        if args.store is not None and not args.store.strip():
            _print_line(_error_summary("invalid_input", "--store must not be empty"))
            return 1
        reference_dir = (
            args.reference_dir
            if args.reference_dir is not None
            else settings.reference_dir
        )
        if args.reference_dir is not None and not args.reference_dir.strip():
            _print_line(
                _error_summary("invalid_input", "--reference-dir must not be empty")
            )
            return 1
        camera_id = args.camera_id if args.camera_id is not None else settings.camera_id
        if not camera_id.strip():
            _print_line(
                _error_summary("invalid_input", "--camera-id must not be empty")
            )
            return 1
        interval = args.interval if args.interval is not None else settings.interval
        once = bool(args.once or settings.once)
        dry_run = bool(args.dry_run or settings.dry_run)
        reconnect_attempts = (
            args.reconnect_attempts
            if args.reconnect_attempts is not None
            else settings.reconnect_attempts
        )
        reference_paths = (
            list(args.reference) if args.reference is not None else settings.references
        )
        if any(
            not isinstance(item, str) or not item.strip() for item in reference_paths
        ):
            _print_line(
                _error_summary("invalid_input", "--reference paths must not be empty")
            )
            return 1
        if interval < 0 or not math.isfinite(interval):
            _print_line(_error_summary("invalid_input", "--interval must be finite and >= 0"))
            return 1
        if not (0 <= reconnect_attempts <= 10):
            _print_line(
                _error_summary(
                    "invalid_input",
                    "--reconnect-attempts must be between 0 and 10",
                )
            )
            return 1
        if not reference_paths and not store_path:
            _print_line(_error_summary("invalid_input", "--store or --reference is required"))
            return 1
        auto_calibrate = bool(args.auto_calibrate or settings.watch.auto_calibrate)
        if auto_calibrate and not dry_run and not store_path:
            _print_line(
                _error_summary(
                    "invalid_input",
                    "--auto-calibrate requires --store (persistent calibration)",
                )
            )
            return 1

        calibration_overrides: dict[str, Any] = {}
        for cli_name, field_name in (
            ("grid", "grid"),
            ("min_confidence", "min_confidence"),
            ("min_consensus", "min_consensus"),
            ("min_iou", "min_iou"),
            ("max_frames", "max_frames"),
        ):
            value = getattr(args, cli_name)
            if value is not None:
                calibration_overrides[field_name] = value
        calibration = (
            replace(settings.calibration, **calibration_overrides)
            if calibration_overrides
            else settings.calibration
        )
        try:
            calibration.validate()
        except (CalibrationError, ValueError) as exc:
            raise SettingsError(str(exc)) from None

        watch_overrides: dict[str, Any] = {
            "calibration": calibration,
            "auto_calibrate": auto_calibrate,
            "dry_run": dry_run,
        }
        watch_cli_fields = (
            ("suspect_confirmations", "suspect_confirmations"),
            ("cooldown", "calibration_cooldown_seconds"),
            ("max_attempts", "max_calibration_attempts"),
        )
        for cli_name, field_name in watch_cli_fields:
            value = getattr(args, cli_name)
            if value is not None:
                watch_overrides[field_name] = value
        if args.min_calibration_frames is not None:
            watch_overrides["min_calibration_frames"] = args.min_calibration_frames
            if args.min_calibration_frames > settings.watch.frame_buffer_size:
                watch_overrides["frame_buffer_size"] = args.min_calibration_frames
        config = replace(settings.watch, **watch_overrides)
        try:
            config.validate()
        except (CalibrationError, ValueError) as exc:
            raise SettingsError(str(exc)) from None

        store = (
            RoiStore(
                store_path,
                camera_id=camera_id,
                reference_dir=reference_dir,
                limits=settings.calibration.limits,
            )
            if store_path
            else None
        )
        references = _load_references(reference_paths, store)
        client = None
        if auto_calibrate and not dry_run:
            # Final effective API validation happens only when the API is
            # actually used (merged defaults/env/YAML/CLI).
            client = VisionApiClient(settings.api)
        watcher = CameraWatcher(
            references=references, store=store, client=client, config=config
        )
        network = _is_network_source(source)
        capture = _open_capture_safely(source)
        if not capture.isOpened():
            _release_capture_safely(capture, network=network)
            _print_line(_error_summary("source_unavailable", "video source could not be opened"))
            return 1
        frames_read = 0
        reconnect_left = reconnect_attempts if network else 0
        try:
            while True:
                ok, frame = _read_capture_safely(capture, network=network)
                if not ok or frame is None:
                    if network:
                        # A stream gap invalidates the pre-gap calibration
                        # sample segment even if reconnection succeeds.
                        watcher.note_capture_interruption("stream_read_failed")
                    if network and reconnect_left > 0:
                        reconnect_left -= 1
                        _release_capture_safely(capture, network=network)
                        if interval > 0:
                            time.sleep(interval)
                        capture = _open_capture_safely(source)
                        if capture.isOpened():
                            continue
                    if network:
                        _print_line(
                            _error_summary(
                                "source_disconnected",
                                "stream read failed after bounded reconnects",
                            )
                        )
                        return 1
                    break
                frames_read += 1
                result = watcher.process_frame(frame)
                payload = result.to_dict(include_reference_attempts=False)
                payload["source"] = redact_source(source)
                _print_line(payload)
                if once:
                    break
                if interval > 0:
                    time.sleep(interval)
        finally:
            _release_capture_safely(capture, network=network)
        if frames_read == 0:
            _print_line(_error_summary("source_empty", "no frame could be read"))
            return 1
        return 0
    except KeyboardInterrupt:
        return 0
    except (ConfigCorruptError, RoiStoreError) as exc:
        _print_line(_error_summary("config_error", str(exc)))
        return 1
    except SettingsError as exc:
        _print_line(_error_summary("config_error", str(exc)))
        return 1
    except (CalibrationError, VisionApiError) as exc:
        _print_line(_error_summary("error", str(exc)))
        return 1
    except (ValueError, OSError) as exc:
        _print_line(_error_summary("invalid_input", str(exc)))
        return 1
    except cv2.error:
        _print_line(_error_summary("video_error", "OpenCV could not read the source"))
        return 1
    except Exception as exc:  # noqa: BLE001 - no traceback/no secrets in CLI
        _print_line(_error_summary("internal_error", type(exc).__name__))
        return 1


def _print_line(payload: Mapping[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())


__all__ = [
    "CameraWatcher",
    "ReferenceFrame",
    "WatchConfig",
    "WatchResult",
    "assess_motion",
    "frame_quality",
    "main",
    "open_capture",
    "redact_source",
    "sha256_file",
    "structural_similarity",
]
