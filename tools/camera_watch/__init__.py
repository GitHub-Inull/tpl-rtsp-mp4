"""Camera failure detection and automatic re-calibration prototype.

Only the local prototype lives here; nothing in this package is imported by the
NAS runtime under ``app/``.
"""

from .models import (
    DEFAULT_ROI_LIMITS,
    CalibrationVersion,
    MotionAssessment,
    MotionThresholds,
    NormalizedRoi,
    RoiLimits,
    RoiValidationError,
    WatchState,
    iso_utc,
    roi_area,
    roi_iou,
    utc_now,
    validate_calibration_rois,
    validate_homography,
    validate_roi,
    warp_roi,
)

__all__ = [
    "DEFAULT_ROI_LIMITS",
    "CalibrationVersion",
    "MotionAssessment",
    "MotionThresholds",
    "NormalizedRoi",
    "RoiLimits",
    "RoiValidationError",
    "WatchState",
    "iso_utc",
    "roi_area",
    "roi_iou",
    "utc_now",
    "validate_calibration_rois",
    "validate_homography",
    "validate_roi",
    "warp_roi",
]
