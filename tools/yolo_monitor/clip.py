"""In-memory clip sampling for ``POST /caption/clip``.

The uploaded video is only written to a short-lived private temp file so that
OpenCV can seek it; it is deleted immediately and never stored in the service
data directory or logged.
"""

from __future__ import annotations

import math
import os
import tempfile
from typing import Any

import cv2
import numpy as np

MAX_CLIP_FRAMES = 3


class ClipError(ValueError):
    """Invalid clip or unreadable video (message is safe to return)."""


class ClipTooLargeError(ClipError):
    pass


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def sample_timestamps_ms(
    duration_ms: float,
    start_ms: int | None = None,
    end_ms: int | None = None,
    *,
    max_frames: int = 3,
) -> list[int]:
    """Choose 1-3 evenly spaced timestamps inside the requested range."""

    if not _is_number(duration_ms) or float(duration_ms) <= 0:
        raise ClipError("clip duration is invalid")
    if isinstance(max_frames, bool) or not isinstance(max_frames, int) or not (1 <= max_frames <= MAX_CLIP_FRAMES):
        raise ClipError("clip frame count must be between 1 and 3")
    for name, value in (("start_ms", start_ms), ("end_ms", end_ms)):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise ClipError(f"{name} must be a non-negative integer")
    duration = float(duration_ms)
    start = 0 if start_ms is None else int(start_ms)
    end = duration if end_ms is None else int(end_ms)
    if end <= start:
        raise ClipError("end_ms must be greater than start_ms")
    if float(end) > duration + 100.0:
        raise ClipError("clip range exceeds the video duration")
    if float(end) > duration:
        end = int(math.floor(duration))
    if end <= start:
        raise ClipError("clip range is empty")
    span = float(end - start)
    if max_frames == 1 or span < 400.0:
        count = 1
    elif span < 1200.0:
        count = min(2, max_frames)
    else:
        count = min(3, max_frames)
    timestamps: list[int] = []
    for index in range(count):
        position = start + span * (index + 0.5) / count
        timestamp = int(round(position))
        timestamp = max(start, min(end - 1, timestamp))
        timestamps.append(timestamp)
    return timestamps


def extract_clip_jpeg_frames(
    video_bytes: bytes,
    start_ms: int | None = None,
    end_ms: int | None = None,
    *,
    max_frames: int = 3,
    max_bytes: int = 33_554_432,
) -> list[bytes]:
    """Decode 1-3 JPEG frames from a clip without retaining the clip."""

    if not isinstance(video_bytes, (bytes, bytearray)) or not video_bytes:
        raise ClipError("clip is empty")
    payload = bytes(video_bytes)
    if len(payload) > int(max_bytes):
        raise ClipTooLargeError("clip exceeds the size limit")
    if isinstance(max_frames, bool) or not isinstance(max_frames, int) or not (1 <= max_frames <= MAX_CLIP_FRAMES):
        raise ClipError("clip frame count must be between 1 and 3")
    temp_path: str | None = None
    capture = None
    try:
        fd, temp_path = tempfile.mkstemp(prefix="yolo_clip_", suffix=".bin")
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        capture = cv2.VideoCapture(temp_path)
        if capture is None or not capture.isOpened():
            raise ClipError("clip could not be decoded")
        fps = float(capture.get(cv2.CAP_PROP_FPS) or 0.0)
        frame_count = float(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
        if not math.isfinite(fps) or fps <= 0 or not math.isfinite(frame_count) or frame_count <= 0:
            raise ClipError("clip could not be decoded")
        duration_ms = frame_count / fps * 1000.0
        timestamps = sample_timestamps_ms(
            duration_ms, start_ms, end_ms, max_frames=max_frames
        )
        frames: list[bytes] = []
        for timestamp in timestamps:
            capture.set(cv2.CAP_PROP_POS_MSEC, float(timestamp))
            ok, frame = capture.read()
            if not ok or not isinstance(frame, np.ndarray) or frame.size == 0:
                continue
            encoded_ok, encoded = cv2.imencode(
                ".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85]
            )
            if encoded_ok:
                frames.append(encoded.tobytes())
        if not frames:
            raise ClipError("clip could not be decoded")
        return frames
    except ClipError:
        raise
    except Exception as exc:
        raise ClipError("clip could not be decoded") from None
    finally:
        if capture is not None:
            try:
                capture.release()
            except Exception:
                pass
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


__all__ = [
    "ClipError",
    "ClipTooLargeError",
    "extract_clip_jpeg_frames",
    "sample_timestamps_ms",
]
