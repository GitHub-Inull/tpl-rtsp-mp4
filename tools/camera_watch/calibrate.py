"""Grid-overlay calibration, response parsing and multi-frame consensus.

The model is asked to return a small JSON object describing bed/door ROIs
either as grid cells (``["C2", "C3"]``) or normalised boxes
(``[x0, y0, x1, y1]``).  Parsing is intentionally strict and never uses
``eval``; raw model text is never persisted or logged.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

import cv2
import numpy as np

from .api_client import (
    ApiConfigError,
    MissingApiKeyError,
    VisionApiClient,
    VisionApiConfig,
    VisionApiError,
)
from .models import (
    DEFAULT_ROI_LIMITS,
    RoiLimits,
    RoiValidationError,
    iso_utc,
    utc_now,
    validate_calibration_rois,
    validate_roi,
)
from .roi_store import (
    ReferenceFrameError,
    RoiStore,
    RoiStoreError,
)
from .settings import (
    CalibrationConfig,
    CalibrationError,
    CalibrationInputError,
    CalibrationParseError,
    SettingsError,
    load_settings,
)

MAX_RESPONSE_TEXT_CHARS = 1_048_576
MAX_JSON_CANDIDATES = 256
MAX_JSON_INTEGER_DIGITS = 16
MAX_JSON_NUMBER_CHARS = 32
MAX_INPUT_IMAGE_BYTES = 32 * 1024 * 1024
MAX_INPUT_IMAGE_PIXELS = 40_000_000
MIN_GRID_CELL_PX = 16
LABEL_PATTERN = re.compile(r"^([A-Za-z])([1-9][0-9]*)$")


class _DuplicateJsonKey(ValueError):
    pass


class _JsonLimitError(ValueError):
    pass


def _json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKey()
        result[key] = value
    return result


def _json_int(text: str) -> int:
    digits = text.lstrip("+-")
    if len(digits) > MAX_JSON_INTEGER_DIGITS:
        raise _JsonLimitError()
    value = int(text)
    if abs(value) > 1_000_000_000:
        raise _JsonLimitError()
    return value


def _json_float(text: str) -> float:
    if len(text) > MAX_JSON_NUMBER_CHARS:
        raise _JsonLimitError()
    value = float(text)
    if not math.isfinite(value):
        raise _JsonLimitError()
    return value


# --------------------------------------------------------------------------- grid
@dataclass(frozen=True)
class GridSpec:
    rows: int = 4
    cols: int = 4

    @classmethod
    def from_value(cls, value: "int | str | GridSpec") -> "GridSpec":
        if isinstance(value, cls):
            return value
        if isinstance(value, bool):
            raise CalibrationInputError("grid size must be an integer or 'NxM'")
        if isinstance(value, int):
            rows = cols = value
        elif isinstance(value, str):
            match = re.fullmatch(r"\s*(\d+)\s*(?:[xX×]\s*(\d+))?\s*", value)
            if not match:
                raise CalibrationInputError("grid must look like 4 or 4x4")
            rows = int(match.group(1))
            cols = int(match.group(2)) if match.group(2) else rows
        else:
            raise CalibrationInputError("grid size must be an integer or 'NxM'")
        if not (2 <= rows <= 8 and 2 <= cols <= 8):
            raise CalibrationInputError("grid rows/columns must be between 2 and 8")
        return cls(rows=rows, cols=cols)

    def label(self, row: int, col: int) -> str:
        if not (0 <= row < self.rows and 0 <= col < self.cols):
            raise CalibrationInputError("grid cell is outside the grid")
        return f"{chr(ord('A') + row)}{col + 1}"

    def labels(self) -> list[str]:
        return [
            self.label(row, col)
            for row in range(self.rows)
            for col in range(self.cols)
        ]

    def cell_to_roi(self, label: str) -> list[float]:
        if not isinstance(label, str):
            raise CalibrationParseError("grid cell label must be a string")
        match = LABEL_PATTERN.fullmatch(label.strip())
        if not match:
            raise CalibrationParseError("invalid grid cell label")
        row = ord(match.group(1).upper()) - ord("A")
        col = int(match.group(2)) - 1
        if not (0 <= row < self.rows and 0 <= col < self.cols):
            raise CalibrationParseError("grid cell label is outside the grid")
        return [
            col / self.cols,
            row / self.rows,
            (col + 1) / self.cols,
            (row + 1) / self.rows,
        ]

    def cells_to_roi(self, labels: Sequence[str]) -> list[float]:
        if isinstance(labels, (str, bytes)) or not isinstance(labels, Sequence):
            raise CalibrationParseError("grid cells must be a list of labels")
        if not labels:
            raise CalibrationParseError("at least one grid cell is required")
        boxes = [self.cell_to_roi(label) for label in labels]
        return [
            min(box[0] for box in boxes),
            min(box[1] for box in boxes),
            max(box[2] for box in boxes),
            max(box[3] for box in boxes),
        ]


def grid_spec(value: "int | str | GridSpec" = 4) -> GridSpec:
    return GridSpec.from_value(value)


def cell_to_roi(label: str, grid: "int | str | GridSpec" = 4) -> list[float]:
    return GridSpec.from_value(grid).cell_to_roi(label)


def cells_to_roi(
    labels: Sequence[str], grid: "int | str | GridSpec" = 4
) -> list[float]:
    return GridSpec.from_value(grid).cells_to_roi(labels)


# ------------------------------------------------------------------------- visuals
def _require_image(image: Any, *, what: str = "image") -> np.ndarray:
    if not isinstance(image, np.ndarray) or image.size == 0:
        raise CalibrationInputError(f"{what} must be a non-empty numpy array")
    if image.ndim not in (2, 3) or image.shape[0] < 2 or image.shape[1] < 2:
        raise CalibrationInputError(f"{what} has an unsupported shape")
    return image


def render_grid(image: np.ndarray, grid: "int | str | GridSpec" = 4) -> np.ndarray:
    """Return a copy of the image with grid lines and A1.. labels drawn."""

    _require_image(image)
    spec = GridSpec.from_value(grid)
    height, width = image.shape[:2]
    if (
        width < spec.cols * MIN_GRID_CELL_PX
        or height < spec.rows * MIN_GRID_CELL_PX
    ):
        raise CalibrationInputError(
            "image is too small for the requested grid (minimum "
            f"{MIN_GRID_CELL_PX}px per cell)"
        )
    if image.ndim == 2:
        canvas = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    else:
        canvas = image.copy()
    height, width = canvas.shape[:2]
    thickness = max(1, int(round(min(height, width) / 400)))
    font_scale = max(0.35, min(1.2, min(height, width) / 1200))
    line_color = (0, 255, 0)
    for col in range(spec.cols + 1):
        x = min(width - 1, int(round(col * width / spec.cols)))
        cv2.line(canvas, (x, 0), (x, height - 1), line_color, thickness)
    for row in range(spec.rows + 1):
        y = min(height - 1, int(round(row * height / spec.rows)))
        cv2.line(canvas, (0, y), (width - 1, y), line_color, thickness)
    font = cv2.FONT_HERSHEY_SIMPLEX
    for row in range(spec.rows):
        for col in range(spec.cols):
            label = spec.label(row, col)
            x = int(round(col * width / spec.cols)) + 4
            y = int(round(row * height / spec.rows)) + 4
            (text_w, text_h), baseline = cv2.getTextSize(
                label, font, font_scale, max(1, thickness)
            )
            if y + text_h + baseline + 2 >= height:
                y = max(0, height - text_h - baseline - 4)
            if x + text_w + 2 >= width:
                x = max(0, width - text_w - 4)
            origin = (x, y + text_h + 2)
            cv2.putText(
                canvas,
                label,
                origin,
                font,
                font_scale,
                (0, 0, 0),
                max(1, thickness + 2),
                cv2.LINE_AA,
            )
            cv2.putText(
                canvas,
                label,
                origin,
                font,
                font_scale,
                (255, 255, 255),
                max(1, thickness),
                cv2.LINE_AA,
            )
            del baseline
    return canvas


def encode_jpeg(image: np.ndarray, *, quality: int = 90) -> bytes:
    _require_image(image)
    ok, encoded = cv2.imencode(
        ".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
    )
    if not ok:
        raise CalibrationInputError("image could not be encoded as JPEG")
    return encoded.tobytes()


def encode_grid_jpeg(
    image: np.ndarray, grid: "int | str | GridSpec" = 4, *, quality: int = 90
) -> bytes:
    return encode_jpeg(render_grid(image, grid), quality=quality)


def load_image_file(path: str | Path) -> np.ndarray:
    """Read an image using ``imdecode`` so Unicode paths work on Windows."""

    try:
        file_path = Path(path)
        file_size = file_path.stat().st_size
    except OSError as exc:
        raise CalibrationInputError(f"image file could not be read: {Path(path).name}") from exc
    if file_size <= 0:
        raise CalibrationInputError(f"image file is empty: {Path(path).name}")
    if file_size > MAX_INPUT_IMAGE_BYTES:
        raise CalibrationInputError(
            f"image file exceeds {MAX_INPUT_IMAGE_BYTES} bytes: {Path(path).name}"
        )
    try:
        payload = file_path.read_bytes()
    except OSError as exc:
        raise CalibrationInputError(f"image file could not be read: {Path(path).name}") from exc
    array = np.frombuffer(payload, dtype=np.uint8)
    image = cv2.imdecode(array, cv2.IMREAD_COLOR)
    if image is None or image.size == 0:
        raise CalibrationInputError(f"image file is not decodable: {Path(path).name}")
    if image.shape[0] * image.shape[1] > MAX_INPUT_IMAGE_PIXELS:
        raise CalibrationInputError(
            f"image exceeds {MAX_INPUT_IMAGE_PIXELS} pixels: {Path(path).name}"
        )
    return image


# -------------------------------------------------------------------------- prompt
def build_calibration_prompt(grid: "int | str | GridSpec" = 4) -> str:
    spec = GridSpec.from_value(grid)
    first = spec.label(0, 0)
    last = spec.label(spec.rows - 1, spec.cols - 1)
    rows = chr(ord("A") + spec.rows - 1)
    return (
        "You identify regions in a fixed camera image for a bed-occupancy "
        "monitoring system. The image has a green grid overlay. Rows are "
        f"labelled A-{rows} from top to bottom and columns 1-{spec.cols} from "
        f"left to right, so cells run from {first} to {last}.\n\n"
        "Return ONLY one JSON object (no markdown, no prose) with exactly these "
        "fields:\n"
        '{"bed": <region>, "door": <region or null>, "confidence": <0..1>, '
        '"notes": "<optional short note>"}\n\n'
        "A <region> is either a non-empty list of grid cell labels such as "
        '["C2", "C3"] or a normalised bounding box [x0, y0, x1, y1] with '
        "0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1. The bed region is required. "
        "The door region may be null if no door is visible. Choose the smallest "
        "set of cells or box that covers the bed or door; use confidence to "
        "express how certain you are. Do not include any other text."
    )


# --------------------------------------------------------------------------- parse
@dataclass
class CalibrationObservation:
    bed_roi: list[float]
    door_roi: list[float] | None
    confidence: float
    notes: str = ""
    # Index of this observation in the *original* frame list supplied by the
    # caller.  Consensus/representative indices must survive partial API or
    # parsing failures (H5); they are never compacted to "success order".
    source_index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "bed_roi": list(self.bed_roi),
            "door_roi": list(self.door_roi) if self.door_roi is not None else None,
            "confidence": round(float(self.confidence), 6),
        }
        if self.source_index is not None:
            payload["source_index"] = self.source_index
        return payload


def extract_json_object(text: Any) -> dict[str, Any]:
    """Find the first decodable JSON object in ``text`` (code fences allowed).

    Duplicate keys, oversized integers/non-finite numbers and excessive
    nesting are rejected.  The scan is bounded to prevent quadratic work on a
    response made only of ``{`` characters.
    """

    if not isinstance(text, str):
        raise CalibrationParseError("API response text must be a string")
    if not text.strip():
        raise CalibrationParseError("API response text is empty")
    if len(text) > MAX_RESPONSE_TEXT_CHARS:
        raise CalibrationParseError("API response text exceeds the size limit")
    decoder = json.JSONDecoder(
        object_pairs_hook=_json_pairs,
        parse_int=_json_int,
        parse_float=_json_float,
    )
    candidates = 0
    for match in re.finditer(r"\{", text):
        candidates += 1
        if candidates > MAX_JSON_CANDIDATES:
            break
        try:
            value, _end = decoder.raw_decode(text, match.start())
        except _DuplicateJsonKey as exc:
            raise CalibrationParseError("JSON response contains duplicate keys") from exc
        except _JsonLimitError as exc:
            raise CalibrationParseError("JSON response contains an oversized number") from exc
        except RecursionError as exc:
            raise CalibrationParseError("JSON response is nested too deeply") from exc
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise CalibrationParseError("no JSON object found in API response")


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _region_from_value(
    value: Any,
    *,
    kind: str,
    spec: GridSpec,
    limits: RoiLimits,
    required: bool,
) -> list[float] | None:
    if value is None:
        if required:
            raise CalibrationParseError(f"{kind} region is required")
        return None
    if not isinstance(value, list):
        raise CalibrationParseError(f"{kind} region must be a cell list or a box")
    if not value:
        if required:
            raise CalibrationParseError(f"{kind} region must not be empty")
        return None
    if all(isinstance(item, str) for item in value):
        roi = spec.cells_to_roi(value)
    elif len(value) == 4 and all(_is_number(item) for item in value):
        roi = [float(item) for item in value]
    else:
        raise CalibrationParseError(
            f"{kind} region must be labels or exactly four numbers"
        )
    try:
        return validate_roi(roi, kind, limits).to_list()
    except RoiValidationError as exc:
        raise CalibrationParseError(f"{kind} region is invalid: {exc}") from exc


def parse_calibration_response(
    text: Any,
    grid: "int | str | GridSpec" = 4,
    *,
    limits: RoiLimits | None = None,
) -> CalibrationObservation:
    """Parse and validate the model's JSON (cells or boxes, code fences ok)."""

    spec = GridSpec.from_value(grid)
    limits = limits or DEFAULT_ROI_LIMITS
    payload = extract_json_object(text)
    if "bed" not in payload:
        raise CalibrationParseError("bed field is required")
    confidence = payload.get("confidence")
    if not _is_number(confidence) or not (0.0 <= float(confidence) <= 1.0):
        raise CalibrationParseError("confidence must be a number within [0, 1]")
    notes = payload.get("notes", "")
    if notes is None:
        notes = ""
    if not isinstance(notes, str):
        raise CalibrationParseError("notes must be a string")
    bed = _region_from_value(
        payload.get("bed"), kind="bed", spec=spec, limits=limits, required=True
    )
    door = _region_from_value(
        payload.get("door"), kind="door", spec=spec, limits=limits, required=False
    )
    assert bed is not None
    try:
        validate_calibration_rois(bed, door, limits)
    except RoiValidationError as exc:
        raise CalibrationParseError(f"ROI pair is invalid: {exc}") from exc
    return CalibrationObservation(
        bed_roi=list(bed),
        door_roi=list(door) if door is not None else None,
        confidence=float(confidence),
        notes=notes[:500],
    )


# ------------------------------------------------------------------------ consensus
@dataclass
class ConsensusResult:
    ok: bool
    reason: str
    consensus_count: int = 0
    confidence: float | None = None
    lowest_confidence: float | None = None
    bed_roi: list[float] | None = None
    door_roi: list[float] | None = None
    representative_index: int | None = None
    indices: list[int] = field(default_factory=list)


def _door_agrees(left: list[float] | None, right: list[float] | None, min_iou: float) -> bool:
    from .models import roi_iou

    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    return roi_iou(left, right) >= min_iou


def find_consensus(
    observations: Sequence[CalibrationObservation],
    *,
    min_consensus: int = 2,
    min_iou: float = 0.5,
    min_confidence: float = 0.7,
) -> ConsensusResult:
    """Find a pairwise-consistent set of frames and apply confidence gates."""

    from .models import roi_iou

    observations = list(observations)
    if isinstance(min_consensus, bool) or not isinstance(min_consensus, int) or min_consensus < 1:
        raise CalibrationInputError("min_consensus must be a positive integer")
    if not (0.0 < min_iou <= 1.0):
        raise CalibrationInputError("min_iou must be within (0, 1]")
    if not (0.0 <= min_confidence <= 1.0):
        raise CalibrationInputError("min_confidence must be within [0, 1]")
    count = len(observations)
    if count < min_consensus:
        return ConsensusResult(ok=False, reason="insufficient_frames")

    original_indices = [
        observation.source_index
        if observation.source_index is not None
        else position
        for position, observation in enumerate(observations)
    ]

    def agrees(left: int, right: int) -> bool:
        a = observations[left]
        b = observations[right]
        if roi_iou(a.bed_roi, b.bed_roi) < min_iou:
            return False
        return _door_agrees(a.door_roi, b.door_roi, min_iou)

    best_geometric: tuple[tuple[int, float, float], tuple[int, ...], float, float] | None = None
    for size in range(count, min_consensus - 1, -1):
        acceptable: list[
            tuple[tuple[int, float, float], tuple[int, ...], float, float]
        ] = []
        for combo in itertools.combinations(range(count), size):
            if not all(agrees(a, b) for a, b in itertools.combinations(combo, 2)):
                continue
            confidences = [observations[index].confidence for index in combo]
            mean = sum(confidences) / len(confidences)
            lowest = min(confidences)
            key = (size, mean, lowest)
            candidate = (key, combo, mean, lowest)
            if best_geometric is None or key > best_geometric[0]:
                best_geometric = candidate
            if mean >= min_confidence and lowest >= min_confidence:
                acceptable.append(candidate)
        if acceptable:
            best = max(acceptable, key=lambda item: (item[0], tuple(-i for i in item[1])))
            _, combo, mean, lowest = best
            representative = max(
                combo, key=lambda index: (observations[index].confidence, -index)
            )
            chosen = observations[representative]
            return ConsensusResult(
                ok=True,
                reason="ok",
                consensus_count=len(combo),
                confidence=mean,
                lowest_confidence=lowest,
                bed_roi=list(chosen.bed_roi),
                door_roi=list(chosen.door_roi) if chosen.door_roi is not None else None,
                representative_index=original_indices[representative],
                indices=[original_indices[index] for index in combo],
            )
    if best_geometric is not None:
        _, combo, mean, lowest = best_geometric
        representative = max(
            combo, key=lambda index: (observations[index].confidence, -index)
        )
        chosen = observations[representative]
        return ConsensusResult(
            ok=False,
            reason="low_confidence",
            consensus_count=len(combo),
            confidence=mean,
            lowest_confidence=lowest,
            bed_roi=list(chosen.bed_roi),
            door_roi=list(chosen.door_roi) if chosen.door_roi is not None else None,
            representative_index=original_indices[representative],
            indices=[original_indices[index] for index in combo],
        )
    return ConsensusResult(ok=False, reason="no_consensus")


# ------------------------------------------------------------------ run results
@dataclass
class FrameCalibrationResult:
    index: int
    lighting: str = "unknown"
    ok: bool = False
    bed_roi: list[float] | None = None
    door_roi: list[float] | None = None
    confidence: float | None = None
    error_type: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "lighting": self.lighting,
            "ok": self.ok,
            "bed_roi": self.bed_roi,
            "door_roi": self.door_roi,
            "confidence": (
                round(self.confidence, 6) if self.confidence is not None else None
            ),
            "error_type": self.error_type,
            "error": self.error,
        }


@dataclass
class CalibrationRunResult:
    status: str  # "accepted", "pending" or "error"
    reason: str
    confidence: float | None = None
    lowest_confidence: float | None = None
    consensus_count: int = 0
    bed_roi: list[float] | None = None
    door_roi: list[float] | None = None
    observations: list[FrameCalibrationResult] = field(default_factory=list)
    representative_index: int | None = None
    reference: dict[str, Any] | None = None
    version: int | None = None
    saved: bool = False
    dry_run: bool = False
    model: str | None = None

    @property
    def accepted(self) -> bool:
        return self.status == "accepted"

    def to_dict(self, *, include_observations: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status,
            "reason": self.reason,
            "confidence": (
                round(self.confidence, 6) if self.confidence is not None else None
            ),
            "lowest_confidence": (
                round(self.lowest_confidence, 6)
                if self.lowest_confidence is not None
                else None
            ),
            "consensus_count": self.consensus_count,
            "bed_roi": self.bed_roi,
            "door_roi": self.door_roi,
            "representative_index": self.representative_index,
            "reference": self.reference,
            "version": self.version,
            "saved": self.saved,
            "dry_run": self.dry_run,
            "model": self.model,
            "frames_ok": sum(1 for item in self.observations if item.ok),
            "frames_total": len(self.observations),
        }
        if include_observations:
            payload["observations"] = [item.to_dict() for item in self.observations]
        return payload


@dataclass
class CalibrationFrame:
    image: np.ndarray
    lighting: str = "unknown"
    name: str = ""


def normalize_frames(
    images: Sequence["CalibrationFrame | np.ndarray | tuple[np.ndarray, str]"],
) -> list[CalibrationFrame]:
    frames: list[CalibrationFrame] = []
    for item in images:
        if isinstance(item, CalibrationFrame):
            _require_image(item.image, what="calibration frame")
            frames.append(item)
        elif isinstance(item, np.ndarray):
            _require_image(item, what="calibration frame")
            frames.append(CalibrationFrame(image=item))
        elif isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], str):
            _require_image(item[0], what="calibration frame")
            frames.append(CalibrationFrame(image=item[0], lighting=item[1]))
        else:
            raise CalibrationInputError("images must be numpy arrays or CalibrationFrame objects")
    if not frames:
        raise CalibrationInputError("at least one image is required")
    return frames


def _frame_thumb(image: np.ndarray) -> np.ndarray:
    """Small normalised grayscale thumbnail used for duplicate detection."""

    gray = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    return cv2.resize(gray, (128, 128), interpolation=cv2.INTER_AREA).astype(
        np.float32
    )


def _frames_near_duplicate(
    left: np.ndarray, right: np.ndarray, *, mean_abs_threshold: float
) -> bool:
    """True for a frozen/duplicate sample (not for a different exposure)."""

    try:
        left_thumb = _frame_thumb(left)
        right_thumb = _frame_thumb(right)
    except cv2.error:
        return False
    difference = float(np.mean(np.abs(left_thumb - right_thumb)))
    return difference <= max(0.0, mean_abs_threshold)


def _frame_error(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, VisionApiError):
        return "api_error", str(exc)
    if isinstance(exc, CalibrationError):
        return "parse_error", str(exc)
    return "processing_error", "frame could not be processed"


def calibrate_images(
    images: Sequence[Any],
    client: Any,
    config: CalibrationConfig | None = None,
    *,
    require_old_consistency: bool = False,
    old_bed_roi: Sequence[float] | None = None,
    old_door_roi: Sequence[float] | None = None,
    old_min_iou: float = 0.3,
) -> CalibrationRunResult:
    """Run grid calibration over up to ``max_frames`` frames with consensus.

    API/parse failures are captured per frame.  A missing API key is a
    configuration error and propagates to the caller so it is reported as an
    error rather than as a human-consensus pending state.
    """

    config = config or CalibrationConfig()
    config.validate()
    all_frames = normalize_frames(images)
    offset = max(0, len(all_frames) - config.max_frames)
    # Prefer the newest frames when more than max_frames are supplied.
    frames = all_frames[offset:]
    if client is None or not hasattr(client, "chat"):
        raise CalibrationInputError("an API client is required")
    spec = GridSpec.from_value(config.grid)
    prompt = build_calibration_prompt(spec)
    model = getattr(getattr(client, "config", None), "model", None)

    frame_results: list[FrameCalibrationResult] = []
    observations: list[CalibrationObservation] = []
    kept_images: list[np.ndarray] = []
    for local_index, frame in enumerate(frames):
        original_index = offset + local_index
        item = FrameCalibrationResult(index=original_index, lighting=frame.lighting)
        if config.deduplicate_frames and any(
            _frames_near_duplicate(
                previous,
                frame.image,
                mean_abs_threshold=config.duplicate_mean_abs_threshold,
            )
            for previous in kept_images
        ):
            item.error_type = "duplicate_frame"
            item.error = "near-duplicate frame skipped as a consensus sample"
            frame_results.append(item)
            continue
        kept_images.append(frame.image)
        try:
            jpeg = encode_grid_jpeg(frame.image, spec)
            text = client.chat(prompt, jpeg)
            observation = parse_calibration_response(
                text, spec, limits=config.limits
            )
        except MissingApiKeyError:
            raise
        except Exception as exc:  # noqa: BLE001 - API errors must not break the loop
            error_type, message = _frame_error(exc)
            item.error_type = error_type
            item.error = message
            frame_results.append(item)
            continue
        observation.source_index = original_index
        observations.append(observation)
        item.ok = True
        item.bed_roi = observation.bed_roi
        item.door_roi = observation.door_roi
        item.confidence = observation.confidence
        frame_results.append(item)

    consensus = find_consensus(
        observations,
        min_consensus=config.min_consensus,
        min_iou=config.min_iou,
        min_confidence=config.min_confidence,
    )
    result = CalibrationRunResult(
        status="pending",
        reason=consensus.reason,
        confidence=consensus.confidence,
        lowest_confidence=consensus.lowest_confidence,
        consensus_count=consensus.consensus_count,
        bed_roi=consensus.bed_roi,
        door_roi=consensus.door_roi,
        observations=frame_results,
        representative_index=consensus.representative_index,
        model=model,
    )
    if not observations:
        api_failures = any(item.error_type == "api_error" for item in frame_results)
        result.status = "pending"
        result.reason = "api_error" if api_failures else "invalid_response"
        return result
    if consensus.ok:
        result.status = "accepted"
        result.reason = "ok"
        # Optional guard for normal (non-recalibration) use: reject a completely
        # different bed when the camera was not believed to have moved.
        if require_old_consistency and old_bed_roi is not None:
            from .models import roi_iou

            if roi_iou(consensus.bed_roi, old_bed_roi) < old_min_iou:
                result.status = "pending"
                result.reason = "old_roi_mismatch"
                return result
    return result


def calibrate_and_save(
    images: Sequence[Any],
    client: Any,
    *,
    store: RoiStore | None,
    config: CalibrationConfig | None = None,
    operator: str = "manual",
    source: str = "grid-api",
    dry_run: bool = False,
    notes: str = "",
    require_old_consistency: bool = False,
    old_bed_roi: Sequence[float] | None = None,
    old_door_roi: Sequence[float] | None = None,
) -> CalibrationRunResult:
    """Run calibration and persist the clean reference frame + new version.

    Only an accepted result is written.  With ``dry_run`` the API is not
    called and neither the config nor any reference image is written; callers
    should validate API/store configuration separately.
    """

    config = config or CalibrationConfig()
    config.validate()
    frames = normalize_frames(images)
    if store is None and not dry_run:
        raise CalibrationInputError("a calibration store is required to save results")
    if dry_run:
        # A dry run validates the inputs/config only.  It deliberately skips
        # the API call and every write (contract: dry-run must not call the
        # API); use a real run to obtain a calibration.
        return CalibrationRunResult(
            status="pending",
            reason="dry_run",
            dry_run=True,
            saved=False,
            model=getattr(getattr(client, "config", None), "model", None),
        )
    result = calibrate_images(
        frames,
        client,
        config,
        require_old_consistency=require_old_consistency,
        old_bed_roi=old_bed_roi,
        old_door_roi=old_door_roi,
    )
    result.dry_run = False
    if not result.accepted:
        return result

    assert store is not None
    assert result.representative_index is not None
    representative = frames[result.representative_index]
    try:
        reference = store.save_reference_frame(
            representative.image, lighting=representative.lighting
        )
    except ReferenceFrameError:
        result.status = "error"
        result.reason = "reference_save_failed"
        result.saved = False
        return result
    entry_notes = f"consensus {result.consensus_count} frames"
    if notes:
        entry_notes = f"{notes}; {entry_notes}"
    try:
        entry = store.save_calibration(
            bed_roi=result.bed_roi,
            door_roi=result.door_roi,
            confidence=float(result.confidence or 0.0),
            operator=operator,
            source=source,
            reference=reference,
            homography=None,
            notes=entry_notes,
        )
    except RoiStoreError:
        result.status = "error"
        result.reason = "config_save_failed"
        result.saved = False
        # The clean frame was created by this call and is not referenced by any
        # config version.  Remove it when safe; if cleanup fails, expose the
        # orphan path instead of claiming the calibration was saved.
        try:
            removed = store.remove_unreferenced_reference(reference)
        except (RoiStoreError, OSError):
            removed = False
        result.reference = None if removed else reference
        return result
    result.saved = True
    result.version = int(entry["version"])
    result.reference = entry["reference"]
    return result


# ----------------------------------------------------------------------------- CLI
class _ArgumentParser(argparse.ArgumentParser):
    """Never echo raw argv tokens: unknown arguments may contain credentials."""

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: invalid arguments\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="python -m tools.camera_watch.calibrate",
        description=(
            "Grid-overlay calibration via a vision chat API. Local prototype; "
            "exit 0=accepted, 2=pending (needs review), 1=error."
        ),
    )
    parser.add_argument("--images", nargs="+", help="clean reference frames")
    parser.add_argument("--store", help="calibration config JSON (required unless --dry-run)")
    parser.add_argument("--reference-dir", help="directory for clean reference frames")
    parser.add_argument("--camera-id")
    parser.add_argument("--api-url", help="OpenAI-compatible chat-completions URL")
    parser.add_argument("--model", help="vision model name")
    parser.add_argument("--api-key-env", help="environment variable holding the API key")
    parser.add_argument(
        "--reasoning-effort",
        help="optional API reasoning_effort: none, low, medium, high",
    )
    parser.add_argument("--grid", help="grid size: 4 (4x4) or 5 (5x5)")
    parser.add_argument("--min-confidence", type=float)
    parser.add_argument("--min-consensus", type=int)
    parser.add_argument("--min-iou", type=float)
    parser.add_argument("--max-frames", type=int)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--max-retries", type=int)
    parser.add_argument("--max-response-bytes", type=int)
    parser.add_argument(
        "--max-in-flight",
        type=int,
        help="maximum concurrent API transport workers (1-16)",
    )
    parser.add_argument("--operator")
    parser.add_argument("--notes")
    parser.add_argument(
        "--lighting",
        nargs="+",
        help="optional lighting label per image (e.g. day night)",
    )
    parser.add_argument("--dry-run", action="store_true", help="do not write config or references")
    parser.add_argument("--config", help="YAML settings file (CLI values override it)")
    return parser


def _print_summary(payload: Mapping[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, sort_keys=False))


def _error_summary(reason: str, message: str) -> dict[str, Any]:
    return {"status": "error", "reason": reason, "error": message}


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
            resolve_source=False,
            api_overrides=api_overrides,
            validate_api=True,
            validate_lighting_pair=False,
        )
        dry_run = bool(args.dry_run or settings.dry_run)
        images = list(args.images) if args.images is not None else list(settings.images)
        if any(not isinstance(item, str) or not item.strip() for item in images):
            _print_summary(
                _error_summary("invalid_input", "--images paths must not be empty")
            )
            return 1
        if not images:
            _print_summary(
                _error_summary("missing_images", "--images or config.images is required")
            )
            return 1
        store_path = args.store if args.store is not None else settings.store
        if args.store is not None and not args.store.strip():
            _print_summary(
                _error_summary("invalid_input", "--store must not be empty")
            )
            return 1
        reference_dir = (
            args.reference_dir
            if args.reference_dir is not None
            else settings.reference_dir
        )
        if args.reference_dir is not None and not args.reference_dir.strip():
            _print_summary(
                _error_summary("invalid_input", "--reference-dir must not be empty")
            )
            return 1
        camera_id = args.camera_id if args.camera_id is not None else settings.camera_id
        operator = args.operator if args.operator is not None else settings.operator
        notes = args.notes if args.notes is not None else settings.notes
        if not camera_id.strip():
            _print_summary(
                _error_summary("invalid_input", "--camera-id must not be empty")
            )
            return 1
        if not operator.strip():
            _print_summary(
                _error_summary("invalid_input", "--operator must not be empty")
            )
            return 1
        if not dry_run and not store_path:
            _print_summary(_error_summary("missing_store", "--store is required unless --dry-run"))
            return 1
        lighting = (
            list(args.lighting) if args.lighting is not None else list(settings.lighting)
        )
        if any(not isinstance(label, str) or not label.strip() for label in lighting):
            _print_summary(
                _error_summary("invalid_input", "--lighting labels must not be empty")
            )
            return 1
        if lighting and len(lighting) != len(images):
            _print_summary(
                _error_summary(
                    "invalid_input", "--lighting must match --images in count"
                )
            )
            return 1
        frames: list[CalibrationFrame] = []
        for index, image_path in enumerate(images):
            image = load_image_file(image_path)
            frame_lighting = lighting[index] if lighting else "unknown"
            frames.append(
                CalibrationFrame(image=image, lighting=frame_lighting, name=image_path)
            )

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
        config = (
            replace(settings.calibration, **calibration_overrides)
            if calibration_overrides
            else settings.calibration
        )
        try:
            config.validate()
        except (CalibrationError, ValueError) as exc:
            raise SettingsError(str(exc)) from None

        # Effective API config was merged (defaults/env/YAML/CLI) and validated
        # by load_settings before reaching this point.
        # dry-run still constructs the client to validate URL/model/timeouts,
        # but never calls chat() (so no API key/network is used).
        client = VisionApiClient(settings.api)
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
        if dry_run and store is not None and store.exists():
            # Validate the existing config without writing to it.
            store.load()
        result = calibrate_and_save(
            frames,
            client,
            store=store,
            config=config,
            operator=operator,
            notes=notes,
            dry_run=dry_run,
        )
        payload = result.to_dict()
        payload["dry_run"] = bool(dry_run)
        payload["generated_at"] = iso_utc(utc_now())
        if store_path and not dry_run:
            payload["store"] = str(Path(store_path))
        _print_summary(payload)
        if result.status == "accepted":
            return 0
        if result.status == "pending":
            return 2
        return 1
    except MissingApiKeyError as exc:
        _print_summary(_error_summary("missing_api_key", str(exc)))
        return 1
    except SettingsError as exc:
        _print_summary(_error_summary("config_error", str(exc)))
        return 1
    except (CalibrationError, VisionApiError, RoiStoreError) as exc:
        _print_summary(_error_summary("error", str(exc)))
        return 1
    except OSError as exc:
        _print_summary(_error_summary("io_error", str(exc)))
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI must not emit tracebacks/secrets
        _print_summary(_error_summary("internal_error", type(exc).__name__))
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())


__all__ = [
    "CalibrationConfig",
    "CalibrationError",
    "CalibrationFrame",
    "CalibrationInputError",
    "CalibrationObservation",
    "CalibrationParseError",
    "CalibrationRunResult",
    "ConsensusResult",
    "FrameCalibrationResult",
    "GridSpec",
    "build_calibration_prompt",
    "calibrate_and_save",
    "calibrate_images",
    "cell_to_roi",
    "cells_to_roi",
    "encode_grid_jpeg",
    "encode_jpeg",
    "extract_json_object",
    "find_consensus",
    "grid_spec",
    "load_image_file",
    "main",
    "normalize_frames",
    "parse_calibration_response",
    "render_grid",
]
