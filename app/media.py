from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .db import Database
from .probe import ProbeError, probe_media
from .utils import ffconcat_text, iso_utc, now_ms

LOGGER = logging.getLogger(__name__)

# Defaults mirror app/config.py.  They are only used as a fallback when the
# Settings object does not expose the attribute yet (or when a helper is
# called without settings, e.g. resolve_range from an old caller).
DEFAULT_GAP_TOLERANCE_MS = 500
DEFAULT_CLIP_TIMEOUT_SECONDS = 1800
DEFAULT_HLS_WAIT_SECONDS = 45
DEFAULT_HLS_TRANSCODE_WAIT_SECONDS = 180

# Overlap trimming (stream copy) must finish inside the clip timeout; HLS has
# no clip timeout, so trimming gets its own bound.
TRIM_TIMEOUT_SECONDS = 300
THUMBNAIL_TIMEOUT_SECONDS = 120

# A generated clip may differ from the planned duration by roughly one video
# frame (MP4 edit lists / audio packet granularity).  Anything larger is a
# verification failure rather than a rounding artefact.
OUTPUT_END_TOLERANCE_MS = 250

# Stream-copy seeking: the concat demuxer adjusts the seek target by the
# container's start offset, so seeking exactly to a keyframe timestamp lands
# on the *previous* keyframe.  MP4 output hides pre-roll (it drops packets
# before the last keyframe and flags the keyframe itself), so a small pad is
# enough for fast exports.  HLS output keeps everything from the landing
# keyframe, so it needs a larger pad to land exactly on the intended
# keyframe; the pad is content from that keyframe, so the HLS timeline still
# starts on the keyframe.
COPY_SEEK_PAD_MS = 50
HLS_COPY_SEEK_PAD_MS = 200


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class MediaError(RuntimeError):
    """Base error for media generation.  Non-retryable by default."""

    def __init__(self, message: str = "", *, code: str | None = None):
        super().__init__(message)
        self.code = code


class RangeUnavailableError(MediaError):
    """The requested real-time range is not (yet) covered by recordings.

    This error is retryable: the worker should keep the event waiting/retrying
    (and exports/playback should report the missing intervals).  Attributes:

    * ``reason``: ``no_recordings``, ``start_uncovered``, ``end_uncovered``,
      ``gap``, ``incomplete_output`` or ``incomplete_source``;
    * ``missing``: list of ``(start_ms, end_ms)`` real-time intervals that are
      not covered inside the request;
    * ``requested_start_ms`` / ``requested_end_ms``.
    """

    def __init__(
        self,
        message: str = "",
        *,
        reason: str = "unavailable",
        missing: list[tuple[int, int]] | None = None,
        requested_start_ms: int | None = None,
        requested_end_ms: int | None = None,
    ):
        super().__init__(message or reason, code=reason)
        self.reason = reason
        self.missing: list[tuple[int, int]] = [(int(a), int(b)) for a, b in (missing or [])]
        self.requested_start_ms = requested_start_ms
        self.requested_end_ms = requested_end_ms


class IncompleteSourceError(RangeUnavailableError):
    """Source coverage or generated output is short of the requested range.

    Subclass of :class:`RangeUnavailableError` so the worker keeps waiting /
    retrying instead of marking the clip ready.  ``actual_start_ms`` /
    ``actual_end_ms`` report what was really produced (never the requested
    end when the output is short).
    """

    def __init__(
        self,
        message: str = "",
        *,
        reason: str = "incomplete_source",
        missing: list[tuple[int, int]] | None = None,
        requested_start_ms: int | None = None,
        requested_end_ms: int | None = None,
        actual_start_ms: int | None = None,
        actual_end_ms: int | None = None,
    ):
        super().__init__(
            message,
            reason=reason,
            missing=missing,
            requested_start_ms=requested_start_ms,
            requested_end_ms=requested_end_ms,
        )
        self.actual_start_ms = actual_start_ms
        self.actual_end_ms = actual_end_ms


class OutputVerificationError(MediaError):
    """FFmpeg produced an output that could not be verified."""


class ClipTimeoutError(MediaError):
    """FFmpeg exceeded the configured total clip timeout."""

    def __init__(self, message: str = "", *, timeout_seconds: int | None = None):
        super().__init__(message, code="timeout")
        self.timeout_seconds = timeout_seconds


class HlsBusyError(MediaError):
    pass


class HlsTimeoutError(MediaError):
    """HLS did not produce its first segment within the configured wait."""

    def __init__(self, message: str = "", *, timeout_seconds: int | None = None):
        super().__init__(message, code="hls_timeout")
        self.timeout_seconds = timeout_seconds


# ---------------------------------------------------------------------------
# Configuration helpers (tolerant of Settings fields added by backend)
# ---------------------------------------------------------------------------


def _env_int(name: str, default: int, minimum: int | None = None) -> int:
    raw = os.getenv(name)
    value = default
    if raw is not None and raw.strip() != "":
        try:
            value = int(float(raw.strip()))
        except ValueError:
            value = default
    if minimum is not None:
        value = max(minimum, value)
    return value


def _setting_int(
    settings: Settings | None,
    attr: str,
    env_name: str,
    default: int,
    minimum: int | None = None,
) -> int:
    value: Any = getattr(settings, attr, None) if settings is not None else None
    if value is None:
        return _env_int(env_name, default, minimum)
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = default
    if minimum is not None:
        result = max(minimum, result)
    return result


def gap_tolerance_ms(settings: Settings | None = None, tolerance_ms: int | None = None) -> int:
    """Resolve the gap tolerance (RANGE_GAP_TOLERANCE_MS, default 500 ms)."""
    if tolerance_ms is not None:
        return max(0, int(tolerance_ms))
    return _setting_int(
        settings,
        "range_gap_tolerance_ms",
        "RANGE_GAP_TOLERANCE_MS",
        DEFAULT_GAP_TOLERANCE_MS,
        0,
    )


def clip_timeout_seconds(settings: Settings) -> int:
    return _setting_int(
        settings,
        "clip_timeout_seconds",
        "CLIP_TIMEOUT_SECONDS",
        DEFAULT_CLIP_TIMEOUT_SECONDS,
        1,
    )


def hls_wait_seconds(settings: Settings, *, transcode: bool) -> int:
    if transcode:
        return _setting_int(
            settings,
            "hls_transcode_wait_seconds",
            "HLS_TRANSCODE_WAIT_SECONDS",
            DEFAULT_HLS_TRANSCODE_WAIT_SECONDS,
            1,
        )
    return _setting_int(
        settings,
        "hls_wait_seconds",
        "HLS_WAIT_SECONDS",
        DEFAULT_HLS_WAIT_SECONDS,
        1,
    )


# ---------------------------------------------------------------------------
# Timeline planning
# ---------------------------------------------------------------------------


def _keyframes(segment: dict) -> list[int]:
    try:
        values = json.loads(segment.get("keyframes_ms") or "[]")
        if isinstance(values, list):
            return sorted({max(0, int(v)) for v in values})
    except Exception:
        pass
    return []


def _format_missing(missing: list[tuple[int, int]]) -> str:
    return ", ".join(
        f"{iso_utc(int(a))}..{iso_utc(int(b))} ({int(b) - int(a)} ms)" for a, b in missing
    )


def _classify_missing(missing: list[tuple[int, int]], start_ms: int, end_ms: int) -> str:
    # An internal gap is the most specific explanation; boundary gaps only
    # mean the recording starts late or ends early.
    for a, b in missing:
        if int(a) > start_ms and int(b) < end_ms:
            return "gap"
    if any(int(a) <= start_ms for a, _ in missing):
        return "start_uncovered"
    if any(int(b) >= end_ms for _, b in missing):
        return "end_uncovered"
    return "gap"


@dataclass
class TimelinePiece:
    """One recording file as it appears on the deduplicated real-time timeline.

    ``seg_start_ms``/``seg_end_ms`` are the segment's real-time bounds from the
    index.  ``play_end_ms`` is the real-time end this piece contributes after
    overlap trimming.  Content of the file is always played from its start
    (keyframe); overlaps are removed by trimming the tail of the earlier piece
    (``play_end_ms < seg_end_ms``), which requires a stream-copy of the piece
    into the work directory.  ``duration_ms`` is the duration written into the
    concat list (and the content length used for timeline mapping).
    """

    segment: dict
    path: Path
    seg_start_ms: int
    seg_end_ms: int
    play_end_ms: int
    trimmed: bool = False
    source_path: Path | None = None
    duration_ms: int = 0
    concat_start_ms: int = 0

    def __post_init__(self) -> None:
        if self.duration_ms <= 0:
            self.duration_ms = max(0, self.play_end_ms - self.seg_start_ms)

    @property
    def content_end_ms(self) -> int:
        return self.seg_start_ms + self.duration_ms

    @property
    def wants_trim(self) -> bool:
        return self.play_end_ms < self.seg_end_ms


@dataclass
class TimelinePlan:
    """Coverage plan for a requested real-time range.

    The plan is a list of non-overlapping (or, for overlaps within the
    tolerance, slightly overlapping) pieces in real-time order.  The concat
    timeline position ``concat_start_ms`` is *not* real time when gaps or small
    overlaps are tolerated; use :func:`_real_at` to map concat positions back
    to real time.
    """

    camera_id: str
    requested_start_ms: int
    requested_end_ms: int
    tolerance_ms: int
    pieces: list[TimelinePiece]
    missing: list[tuple[int, int]]

    @property
    def total_duration_ms(self) -> int:
        return sum(piece.duration_ms for piece in self.pieces)


@dataclass
class WindowSelection:
    """Sub-list of pieces and concat positions needed for one request."""

    pieces: list[TimelinePiece]
    p_start_ms: int
    p_end_ms: int
    effective_start_ms: int
    expected_end_ms: int

    @property
    def duration_ms(self) -> int:
        return max(1, self.p_end_ms - self.p_start_ms)


def _usable_segments(
    db: Database, camera_id: str, start_ms: int, end_ms: int
) -> list[tuple[int, int, str, dict]]:
    rows = db.segments_overlapping(camera_id, start_ms, end_ms)
    usable: list[tuple[int, int, str, dict]] = []
    for row in rows:
        try:
            status = str(row.get("status") or "available").lower()
            if status in {"missing", "corrupted"}:
                continue
            seg_start = int(row["start_ms"])
            seg_end = int(row["end_ms"])
            path_text = str(row["path"])
        except (KeyError, TypeError, ValueError):
            continue
        if seg_end <= seg_start:
            continue
        if not Path(path_text).is_file():
            # Indexer invalidation is asynchronous; never plan with a file that
            # is already gone, otherwise the pre-check would lie.
            continue
        usable.append((seg_start, seg_end, path_text, row))
    # Longest first for identical starts so duplicates collapse onto the
    # widest recording; path breaks ties deterministically.
    usable.sort(key=lambda item: (item[0], -item[1], item[2]))
    return usable


def _missing_intervals(
    ranges: list[tuple[int, int]], start_ms: int, end_ms: int
) -> list[tuple[int, int]]:
    """Complement of covered ``ranges`` inside ``[start_ms, end_ms]``."""
    if end_ms <= start_ms:
        return []
    ordered = sorted((max(start_ms, int(a)), min(end_ms, int(b))) for a, b in ranges)
    missing: list[tuple[int, int]] = []
    cursor = start_ms
    for a, b in ordered:
        if b <= cursor:
            continue
        if a > cursor:
            missing.append((cursor, min(a, end_ms)))
        cursor = max(cursor, b)
        if cursor >= end_ms:
            break
    if cursor < end_ms:
        missing.append((cursor, end_ms))
    return [(int(a), int(b)) for a, b in missing if b > a]


def _range_error(
    message: str,
    *,
    reason: str,
    missing: list[tuple[int, int]],
    start_ms: int,
    end_ms: int,
) -> RangeUnavailableError:
    if "missing" not in message:
        message = f"{message}; missing {_format_missing(missing)}"
    return RangeUnavailableError(
        message,
        reason=reason,
        missing=missing,
        requested_start_ms=start_ms,
        requested_end_ms=end_ms,
    )


def build_plan(
    db: Database,
    camera_id: str,
    start_ms: int,
    end_ms: int,
    tolerance_ms: int | None = None,
    *,
    exact: bool = False,
    allow_gaps: bool = False,
    settings: Settings | None = None,
) -> TimelinePlan:
    """Plan how recordings cover ``[start_ms, end_ms]``.

    Rules (audit P0-04 / contract 3.2):

    * segments fully covered by an earlier segment are dropped (dedupe);
    * overlaps larger than ``tolerance_ms`` are removed by trimming the tail of
      the earlier piece (``play_end_ms``), which requires a materialised copy;
    * overlaps up to ``tolerance_ms`` are tolerated (the concat timeline then
      repeats at most that much content, always inside the requested window);
    * gaps up to ``tolerance_ms`` are tolerated for HLS / fast export (the
      concat timeline compresses them; actual times are mapped back);
    * gaps larger than ``tolerance_ms`` raise :class:`RangeUnavailableError`
      with explicit ``missing`` intervals;
    * ``allow_gaps=True`` is an explicit playback-only opt-in: gaps beyond the
      tolerance are allowed as long as at least some recording content covers
      the requested range (the concat timeline skips the missing spans and
      returns the missing intervals to the caller);
    * ``exact=True`` additionally requires gap-free coverage: any positive
      missing interval raises, so an exact clip can never contain content
      outside the requested real-time window.  Exact always wins over
      ``allow_gaps``.
    """
    start_ms = int(start_ms)
    end_ms = int(end_ms)
    if end_ms <= start_ms:
        raise MediaError("end must be after start")
    tolerance = gap_tolerance_ms(settings, tolerance_ms)

    pieces: list[TimelinePiece] = []
    cursor: int | None = None
    for seg_start, seg_end, path_text, row in _usable_segments(db, camera_id, start_ms, end_ms):
        path = Path(path_text)
        if cursor is None or seg_start >= cursor:
            pieces.append(TimelinePiece(row, path, seg_start, seg_end, seg_end))
            cursor = seg_end
            continue
        if seg_end <= cursor:
            # Entirely covered by earlier content: dedupe.
            continue
        overlap_ms = cursor - seg_start
        if overlap_ms > tolerance:
            # Large overlap: make earlier pieces end where this one starts so
            # the timeline stays continuous without duplicated content.
            while pieces and pieces[-1].seg_start_ms >= seg_start:
                pieces.pop()
            for piece in pieces:
                if piece.play_end_ms > seg_start:
                    piece.play_end_ms = seg_start
                    piece.duration_ms = piece.play_end_ms - piece.seg_start_ms
            pieces = [piece for piece in pieces if piece.duration_ms > 0]
        # Overlap within tolerance is tolerated (bounded duplication).
        pieces.append(TimelinePiece(row, path, seg_start, seg_end, seg_end))
        cursor = seg_end

    coverage: list[tuple[int, int]] = []
    for piece in pieces:
        a = max(start_ms, piece.seg_start_ms)
        b = min(end_ms, piece.content_end_ms)
        if b > a:
            coverage.append((a, b))
    missing = _missing_intervals(coverage, start_ms, end_ms)

    if not pieces or not coverage:
        raise _range_error(
            "no recordings cover the requested range",
            reason="no_recordings",
            missing=[(start_ms, end_ms)],
            start_ms=start_ms,
            end_ms=end_ms,
        )

    too_large = [(a, b) for a, b in missing if (b - a) > tolerance]
    if too_large and not allow_gaps:
        raise _range_error(
            f"recording does not cover the requested range continuously "
            f"(gap tolerance {tolerance} ms)",
            reason=_classify_missing(too_large, start_ms, end_ms),
            missing=missing,
            start_ms=start_ms,
            end_ms=end_ms,
        )
    if exact and missing:
        raise _range_error(
            "exact clip requires gap-free coverage of the requested range",
            reason=_classify_missing(missing, start_ms, end_ms),
            missing=missing,
            start_ms=start_ms,
            end_ms=end_ms,
        )
    return TimelinePlan(
        camera_id=camera_id,
        requested_start_ms=start_ms,
        requested_end_ms=end_ms,
        tolerance_ms=tolerance,
        pieces=pieces,
        missing=missing,
    )


def _real_at(pieces: list[TimelinePiece], concat_pos_ms: int) -> int:
    """Map a concat-timeline position to real time.

    Tolerated gaps compress the timeline and tolerated small overlaps repeat
    content, so this is piecewise and deliberately not monotonic across an
    overlap; positions past the end clamp to the last piece's content end.
    """
    pos = int(concat_pos_ms)
    for piece in pieces:
        start = piece.concat_start_ms
        end = start + piece.duration_ms
        if start <= pos < end:
            return piece.seg_start_ms + (pos - start)
    if pieces and pos < pieces[0].concat_start_ms:
        return pieces[0].seg_start_ms
    if pieces:
        last = pieces[-1]
        return last.seg_start_ms + last.duration_ms
    return 0


def _choose_piece_keyframe(piece: TimelinePiece, start_ms: int) -> int:
    """Largest indexed keyframe at or before ``start_ms`` inside ``piece``."""
    target = int(start_ms) - piece.seg_start_ms
    if target <= 0:
        return piece.seg_start_ms
    chosen = 0
    for value in _keyframes(piece.segment):
        if value <= target:
            chosen = value
        else:
            break
    return piece.seg_start_ms + chosen


def select_window(
    plan: TimelinePlan, *, exact: bool = False, copy: bool = False
) -> WindowSelection:
    """Pick the piece slice and concat positions covering the planned request.

    ``copy=True`` starts at the keyframe at or before the requested start
    (stream copy can only start at keyframes); otherwise the stream is
    transcoded and starts exactly at the requested time when it is covered.

    The first piece is the *latest* piece covering the requested start and the
    last piece is the *first* piece covering the requested end.  That bounds
    all emitted content to the requested real-time window even when small
    overlaps are tolerated (duplicated content is inside the window).

    With ``plan.missing`` allowed by :func:`build_plan` (``allow_gaps=True``),
    the selected pieces are still concatenated in real-time order.  Requested
    gaps (including head/tail gaps) are skipped by the concat timeline; the
    generated media is shorter than the requested wall-clock span and clients
    can identify the omitted real-time intervals from ``plan.missing``.
    """
    start_ms = plan.requested_start_ms
    end_ms = plan.requested_end_ms
    pieces = plan.pieces

    k: int | None = None
    for index, piece in enumerate(pieces):
        if piece.seg_start_ms <= start_ms < piece.content_end_ms:
            k = index
    if k is None:
        # Requested start falls in a tolerated gap (or before the first piece):
        # start at the next piece that has content in the window.
        for index, piece in enumerate(pieces):
            if piece.content_end_ms > start_ms and piece.seg_start_ms < end_ms:
                k = index
                break
    if k is None:
        raise _range_error(
            "no recording content covers the requested range",
            reason="no_recordings",
            missing=plan.missing or [(start_ms, end_ms)],
            start_ms=start_ms,
            end_ms=end_ms,
        )

    m: int | None = None
    for index in range(k, len(pieces)):
        piece = pieces[index]
        if piece.seg_start_ms < end_ms <= piece.content_end_ms:
            m = index
            break
    if m is None:
        # Requested end falls in a tolerated tail gap: use the last piece with
        # content inside the window.
        for index in range(len(pieces) - 1, k - 1, -1):
            piece = pieces[index]
            if piece.seg_start_ms < end_ms and piece.content_end_ms > start_ms:
                m = index
                break
    if m is None or m < k:
        raise _range_error(
            "no recording content covers the requested range",
            reason="no_recordings",
            missing=plan.missing or [(start_ms, end_ms)],
            start_ms=start_ms,
            end_ms=end_ms,
        )

    selected = pieces[k : m + 1]
    concat_pos = 0
    for piece in selected:
        piece.concat_start_ms = concat_pos
        concat_pos += piece.duration_ms

    first = selected[0]
    if first.seg_start_ms <= start_ms < first.content_end_ms:
        if copy and not exact:
            effective_start = _choose_piece_keyframe(first, start_ms)
        else:
            effective_start = start_ms
        p_start = effective_start - first.seg_start_ms
    else:
        # Start lies in a tolerated head gap: content begins at the piece start.
        effective_start = first.seg_start_ms
        p_start = 0

    last = selected[-1]
    if last.seg_start_ms < end_ms <= last.content_end_ms:
        p_end = last.concat_start_ms + (end_ms - last.seg_start_ms)
        expected_end = end_ms
    else:
        p_end = last.concat_start_ms + last.duration_ms
        expected_end = last.seg_start_ms + last.duration_ms

    return WindowSelection(
        pieces=selected,
        p_start_ms=int(p_start),
        p_end_ms=int(p_end),
        effective_start_ms=int(effective_start),
        expected_end_ms=int(expected_end),
    )


def resolve_range(
    db: Database,
    camera_id: str,
    start_ms: int,
    end_ms: int,
    tolerance_ms: int | None = None,
    *,
    exact: bool = False,
    allow_gaps: bool = False,
    settings: Settings | None = None,
) -> list[dict]:
    """Return the indexed segments that cover the requested range.

    Kept as the validation entry point for the web API and the worker (the
    return value is the list of usable segment rows; callers mostly use it for
    its exceptions).  ``tolerance_ms=None`` resolves to
    ``RANGE_GAP_TOLERANCE_MS`` (default 500 ms); callers with a Settings object
    should pass ``tolerance_ms=settings.range_gap_tolerance_ms``.

    Raises :class:`RangeUnavailableError` (with ``.reason`` and ``.missing``)
    when the range is not covered beyond the tolerance, or when ``exact`` is
    true and there is any gap at all.  ``allow_gaps`` is forwarded to
    :func:`build_plan` for playback callers that explicitly opt in.
    """
    plan = build_plan(
        db,
        camera_id,
        start_ms,
        end_ms,
        tolerance_ms,
        exact=exact,
        allow_gaps=allow_gaps,
        settings=settings,
    )
    return [piece.segment for piece in plan.pieces]


def choose_preroll(segments: list[dict], start_ms: int) -> int:
    """Legacy helper: keyframe at or before ``start_ms`` in the first segment."""
    first = segments[0]
    target = int(start_ms) - int(first["start_ms"])
    if target < 0:
        target = 0
    candidates = [k for k in _keyframes(first) if k <= target]
    if not candidates:
        return int(first["start_ms"])
    return int(first["start_ms"]) + max(candidates)


# ---------------------------------------------------------------------------
# FFmpeg helpers
# ---------------------------------------------------------------------------


def _seconds(ms: int) -> str:
    return f"{max(0, int(ms)) / 1000.0:.3f}"


def _write_concat_file(entries: list[tuple[Path | str, int]], target: Path) -> None:
    """Write an ffconcat script with a real duration for every entry."""
    target.write_text(ffconcat_text(entries), encoding="utf-8")


def _concat_entries(pieces: list[TimelinePiece]) -> list[tuple[Path, int]]:
    return [(piece.source_path or piece.path, int(piece.duration_ms)) for piece in pieces]


def _content_end_ms(info: dict) -> int:
    """End of real *video* content of a probed file, in milliseconds.

    Coverage validation is about video: a longer audio track (or a container
    duration that follows it) must never make a short video look complete, or
    an event would be marked ready with only part of its picture (audit
    P0-05).  Only when the video stream has no duration at all do we fall back
    to the container/audio timing.
    """
    video_duration = info.get("video_duration_ms")
    if video_duration:
        return int(info.get("video_start_time_ms") or 0) + int(video_duration)
    values = [int(info.get("duration_ms") or 0)]
    audio_duration = info.get("audio_duration_ms")
    if audio_duration:
        values.append(int(info.get("audio_start_time_ms") or 0) + int(audio_duration))
    return max(values)


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _tail_text(path: Path, limit: int = 4000) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return data[-limit:]


def _progress_fraction_from_line(line: str) -> float | None:
    if line.startswith("out_time_us="):
        try:
            return max(0.0, float(line.split("=", 1)[1]) / 1_000_000.0)
        except ValueError:
            return None
    if line.startswith("out_time_ms="):
        try:
            # In ffmpeg's progress output this value is in microseconds on
            # versions where out_time_us is absent.
            return max(0.0, float(line.split("=", 1)[1]) / 1_000_000.0)
        except ValueError:
            return None
    if line.startswith("out_time="):
        try:
            text = line.split("=", 1)[1].strip()
            hours, minutes, seconds = text.split(":")
            return max(0.0, int(hours) * 3600 + int(minutes) * 60 + float(seconds))
        except Exception:
            return None
    return None


def _materialize_trimmed_pieces(
    settings: Settings,
    plan: TimelinePlan,
    work_dir: Path,
    deadline: float,
    *,
    timeout_label: str,
) -> None:
    """Stream-copy pieces whose tails must be cut for a large overlap.

    The concat demuxer always plays a file to EOF (the ``duration`` directive
    only affects timeline mapping), so removing a large overlap requires the
    earlier file to be cut.  Tail cuts are frame-accurate with ``-c copy``; the
    probed length of the cut file becomes its concat duration so the timeline
    stays monotonic.
    """
    for index, piece in enumerate(plan.pieces):
        if not piece.wants_trim:
            continue
        target = work_dir / f"trim-{index:04d}.mp4"
        log_path = work_dir / f"trim-{index:04d}.log"
        duration_ms = max(1, piece.play_end_ms - piece.seg_start_ms)
        cmd = [
            settings.ffmpeg_bin,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(piece.path),
            "-t",
            _seconds(duration_ms),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-sn",
            "-dn",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(target),
        ]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ClipTimeoutError(
                f"{timeout_label} expired while trimming overlapping recordings",
                timeout_seconds=None,
            )
        with open(log_path, "ab") as log_handle:
            try:
                result = subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=log_handle,
                    timeout=remaining,
                )
            except subprocess.TimeoutExpired as exc:
                raise ClipTimeoutError(
                    f"{timeout_label} expired while trimming overlapping recordings",
                    timeout_seconds=None,
                ) from exc
            except OSError as exc:
                raise MediaError(f"could not run ffmpeg to trim {piece.path.name}: {exc}") from exc
        if result.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
            error = _tail_text(log_path) or f"ffmpeg exited with code {result.returncode}"
            raise MediaError(f"could not trim overlapping recording {piece.path.name}: {error}")
        try:
            info = probe_media(settings, target)
        except ProbeError as exc:
            raise MediaError(f"could not verify trimmed recording {piece.path.name}: {exc}") from exc
        actual_ms = int(info["duration_ms"])
        if actual_ms <= 0:
            raise MediaError(f"trimmed recording {piece.path.name} has no duration")
        piece.source_path = target
        piece.trimmed = True
        piece.duration_ms = actual_ms
        LOGGER.info(
            "trimmed overlapping recording %s: planned=%dms actual=%dms",
            piece.path.name,
            duration_ms,
            actual_ms,
        )


def _run_ffmpeg_with_progress(
    cmd: list[str],
    *,
    output_path: Path,
    log_path: Path,
    planned_duration_ms: int,
    deadline: float,
    timeout_seconds: int,
    progress_cb: Callable[[float], None] | None,
) -> None:
    """Run FFmpeg with a hard total timeout; kill it when the deadline passes."""
    timed_out = threading.Event()
    proc: subprocess.Popen | None = None
    log_handle = open(log_path, "ab")
    remove_output_on_failure = False
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=log_handle,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            raise MediaError(f"could not start ffmpeg: {exc}") from exc
        remove_output_on_failure = True
        remaining = max(0.1, deadline - time.monotonic())

        def _on_timeout() -> None:
            timed_out.set()
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(remaining, _on_timeout)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdout is not None
            last_update = 0.0
            for raw_line in proc.stdout:
                line = raw_line.strip()
                seconds = _progress_fraction_from_line(line)
                if seconds is not None and progress_cb:
                    fraction = min(1.0, max(0.0, seconds / max(0.001, planned_duration_ms / 1000.0)))
                    now = time.monotonic()
                    if now - last_update >= 0.5:
                        progress_cb(fraction)
                        last_update = now
            try:
                return_code = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                return_code = proc.wait()
        finally:
            timer.cancel()
    finally:
        log_handle.close()

    if timed_out.is_set():
        if remove_output_on_failure:
            _remove_quietly(output_path)
        raise ClipTimeoutError(
            f"clip generation exceeded the {timeout_seconds}s total timeout "
            f"(CLIP_TIMEOUT_SECONDS); requested {planned_duration_ms} ms",
            timeout_seconds=timeout_seconds,
        )
    if return_code != 0:
        if remove_output_on_failure:
            _remove_quietly(output_path)
        error = _tail_text(log_path)
        if return_code in (-9, 137):
            hint = (
                "ffmpeg was killed by SIGKILL (code -9): the system likely ran out of "
                "memory (OOM). Lower the exact export resolution (720p/1080p) or free "
                "NAS memory."
            )
            error = f"{error}\n{hint}" if error else hint
        if not error:
            error = f"ffmpeg exited with code {return_code}"
        raise MediaError(error)
    if not output_path.is_file() or output_path.stat().st_size == 0:
        if remove_output_on_failure:
            _remove_quietly(output_path)
        raise OutputVerificationError("ffmpeg did not produce an output file")


# ---------------------------------------------------------------------------
# Clip generation
# ---------------------------------------------------------------------------


def run_clip(
    settings: Settings,
    db: Database,
    *,
    camera_id: str,
    start_ms: int,
    end_ms: int,
    exact: bool,
    height: int,
    output_path: Path,
    log_path: Path,
    preset: str,
    crf: int,
    progress_cb: Callable[[float], None] | None = None,
    require_gap_free: bool | None = None,
    end_tolerance_ms: int | None = None,
) -> tuple[int, int]:
    """Create an MP4 clip and return the FFprobe-verified ``(actual_start_ms,
    actual_end_ms)``.

    * Source coverage is validated *before* FFmpeg runs: gaps beyond the
      tolerance raise :class:`RangeUnavailableError` with the missing
      intervals; ``require_gap_free`` clips additionally require gap-free
      coverage (defaults to ``exact``, so event clips can stream-copy without
      inheriting the playback gap tolerance).
    * The concat list carries real durations for every file.
    * After FFmpeg finishes, the output is probed.  If the output does not
      cover the planned range, :class:`IncompleteSourceError` (a
      :class:`RangeUnavailableError`) is raised and the partial output is
      removed -- the requested end is never returned for a short output.
    * The requested real-time window is mapped back through the concat
      timeline, so fast (stream-copy) clips return the keyframe preroll start
      and the real end they actually reach.
    * FFmpeg is killed when ``CLIP_TIMEOUT_SECONDS`` (default 1800 s) expires.

    ``exact=True`` transcodes to H.264/AAC and starts/ends at the requested
    timestamps; ``exact=False`` stream-copies from the preceding keyframe.
    ``end_tolerance_ms`` overrides the short-output tolerance (defaults to
    ``OUTPUT_END_TOLERANCE_MS``).
    """
    if end_ms <= start_ms:
        raise MediaError("end must be after start")
    start_ms = int(start_ms)
    end_ms = int(end_ms)
    timeout_seconds = clip_timeout_seconds(settings)
    deadline = time.monotonic() + timeout_seconds
    tolerance = gap_tolerance_ms(settings)
    strict_coverage = exact if require_gap_free is None else bool(require_gap_free)
    end_tolerance = (
        OUTPUT_END_TOLERANCE_MS
        if end_tolerance_ms is None
        else max(0, int(end_tolerance_ms))
    )

    plan = build_plan(
        db,
        camera_id,
        start_ms,
        end_ms,
        tolerance,
        exact=strict_coverage,
        settings=settings,
    )

    work_dir = settings.cache_dir / "clips" / uuid.uuid4().hex
    work_dir.mkdir(parents=True, exist_ok=True)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        if any(piece.wants_trim for piece in plan.pieces):
            _materialize_trimmed_pieces(
                settings,
                plan,
                work_dir,
                deadline,
                timeout_label=f"clip timeout ({timeout_seconds}s)",
            )
        selection = select_window(plan, exact=exact, copy=not exact)
        concat_path = work_dir / "concat.txt"
        _write_concat_file(_concat_entries(selection.pieces), concat_path)

        planned_duration_ms = selection.duration_ms
        cmd: list[str] = [
            settings.ffmpeg_bin,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
        ]
        if exact:
            # Input seek + output duration: decode-accurate start.
            cmd += ["-ss", _seconds(selection.p_start_ms), "-i", str(concat_path)]
            cmd += ["-t", _seconds(planned_duration_ms)]
        else:
            # Stream copy: seek the *input* to the keyframe plus a small pad
            # (see COPY_SEEK_PAD_MS).  Output-side -ss drops by DTS for
            # B-frame streams (HEVC) and skips a whole keyframe, and an exact
            # input keyframe seek lands one GOP early because of the concat
            # start offset.  With the pad, HLS-style outputs start on the
            # keyframe and MP4 hides the short pad as pre-roll.
            if selection.p_start_ms > 0:
                cmd += ["-ss", _seconds(selection.p_start_ms + COPY_SEEK_PAD_MS)]
            cmd += ["-i", str(concat_path)]
            cmd += ["-t", _seconds(planned_duration_ms)]
        cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]

        if exact:
            cmd += [
                "-c:v",
                "libx264",
                "-preset",
                preset,
                "-crf",
                str(crf),
                "-pix_fmt",
                "yuv420p",
            ]
            if height and height > 0:
                cmd += ["-vf", f"scale=-2:{int(height)}"]
            cmd += ["-c:a", "aac", "-b:a", "128k"]
        else:
            cmd += ["-c", "copy"]

        cmd += [
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            "-progress",
            "pipe:1",
            "-nostats",
            str(output_path),
        ]

        _run_ffmpeg_with_progress(
            cmd,
            output_path=output_path,
            log_path=log_path,
            planned_duration_ms=planned_duration_ms,
            deadline=deadline,
            timeout_seconds=timeout_seconds,
            progress_cb=progress_cb,
        )

        try:
            info = probe_media(settings, output_path)
        except ProbeError as exc:
            _remove_quietly(output_path)
            raise OutputVerificationError(f"generated clip could not be verified: {exc}") from exc

        content_ms = _content_end_ms(info)
        if content_ms <= 0:
            _remove_quietly(output_path)
            raise OutputVerificationError("generated clip has no measurable duration")

        actual_start_ms = int(_real_at(selection.pieces, selection.p_start_ms))
        actual_end_ms = int(_real_at(selection.pieces, selection.p_start_ms + content_ms))
        actual_end_ms = min(actual_end_ms, end_ms)

        # Transcodes are frame-accurate.  Stream copy can run past the cut
        # point by a reorder delay on B-frame streams (HEVC) plus the seek
        # pad; allow the gap tolerance for those while still rejecting really
        # mis-aligned outputs (for example a seek that landed a GOP early).
        overlong_tolerance_ms = (
            OUTPUT_END_TOLERANCE_MS
            if strict_coverage
            else max(OUTPUT_END_TOLERANCE_MS, tolerance)
        )
        if content_ms > planned_duration_ms + overlong_tolerance_ms:
            _remove_quietly(output_path)
            raise OutputVerificationError(
                f"generated clip covers {content_ms} ms but only {planned_duration_ms} ms "
                f"was planned; refusing to trust an over-long/un-aligned output"
            )

        if actual_end_ms < selection.expected_end_ms - end_tolerance:
            actual_end_ms = max(actual_start_ms, actual_end_ms)
            _remove_quietly(output_path)
            raise IncompleteSourceError(
                f"generated clip ends at {iso_utc(actual_end_ms)}, short of the expected "
                f"{iso_utc(selection.expected_end_ms)} (output incomplete)",
                reason="incomplete_output",
                missing=[(actual_end_ms, selection.expected_end_ms)],
                requested_start_ms=start_ms,
                requested_end_ms=end_ms,
                actual_start_ms=actual_start_ms,
                actual_end_ms=actual_end_ms,
            )

        LOGGER.info(
            "clip generated: requested=%s..%s actual=%s..%s planned=%dms content=%dms "
            "pieces=%d tolerated_missing=%s",
            iso_utc(start_ms),
            iso_utc(end_ms),
            iso_utc(actual_start_ms),
            iso_utc(actual_end_ms),
            planned_duration_ms,
            content_ms,
            len(selection.pieces),
            _format_missing(plan.missing) if plan.missing else "none",
        )
        return int(actual_start_ms), int(actual_end_ms)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Thumbnails
# ---------------------------------------------------------------------------


def _thumbnail_primary_command(
    settings: Settings, input_path: Path, offset_ms: int, output_path: Path, width: int
) -> list[str]:
    cmd = [
        settings.ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        _seconds(max(0, offset_ms)),
        "-i",
        str(input_path),
        "-frames:v",
        "1",
        "-vf",
        f"scale={int(width)}:-2",
        "-q:v",
        "3",
    ]
    if output_path.suffix.lower() == ".png":
        cmd += ["-f", "image2", "-c:v", "png"]
    cmd.append(str(output_path))
    return cmd


def _thumbnail_yuvj_command(
    settings: Settings, input_path: Path, offset_ms: int, output_path: Path, width: int
) -> list[str]:
    """Fallback for sources whose colour range breaks the MJPEG encoder.

    Explicitly converts to full-range ``yuvj420p`` and pins the encoder pixel
    format (audit P2: some MJPEG/colour-range cases failed with the plain
    command).
    """
    return [
        settings.ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        _seconds(max(0, offset_ms)),
        "-i",
        str(input_path),
        "-frames:v",
        "1",
        "-vf",
        f"scale={int(width)}:-2,format=yuvj420p",
        "-pix_fmt",
        "yuvj420p",
        "-q:v",
        "3",
        str(output_path),
    ]


def _run_thumbnail_command(cmd: list[str], output_path: Path, timeout: float = THUMBNAIL_TIMEOUT_SECONDS) -> bool:
    _remove_quietly(output_path)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False
    if result.returncode != 0:
        return False
    return output_path.is_file() and output_path.stat().st_size > 0


def extract_thumbnail(
    settings: Settings,
    input_path: Path,
    offset_ms: int,
    output_path: Path,
    width: int = 640,
) -> None:
    """Extract one frame as a thumbnail.

    Tries the plain MJPEG command first, then a full-range yuvj420p variant,
    then a PNG intermediate converted to JPEG.  Raises :class:`MediaError` if
    every variant fails; the worker keeps the thumbnail pending and retries.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    input_path = Path(input_path)
    output_path = Path(output_path)
    if not input_path.is_file():
        raise MediaError(f"thumbnail source does not exist: {input_path}")
    offset_ms = max(0, int(offset_ms))

    is_png = output_path.suffix.lower() == ".png"
    errors: list[str] = []

    variants: list[list[str]] = [_thumbnail_primary_command(settings, input_path, offset_ms, output_path, width)]
    if not is_png:
        variants.append(_thumbnail_yuvj_command(settings, input_path, offset_ms, output_path, width))

    for cmd in variants:
        if _run_thumbnail_command(cmd, output_path):
            return
        errors.append("primary" if len(errors) == 0 else "yuvj420p")

    # Last resort: decode to a PNG (avoids the MJPEG encoder entirely), then
    # convert that PNG to JPEG.  The final file is still a valid JPEG at the
    # requested path.
    tmp_png = output_path.with_name(f".{output_path.stem}.thumb-{uuid.uuid4().hex}.png")
    try:
        png_cmd = [
            settings.ffmpeg_bin,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            _seconds(offset_ms),
            "-i",
            str(input_path),
            "-frames:v",
            "1",
            "-vf",
            f"scale={int(width)}:-2",
            "-f",
            "image2",
            "-c:v",
            "png",
            str(tmp_png),
        ]
        if not _run_thumbnail_command(png_cmd, tmp_png):
            errors.append("png")
        elif is_png:
            os.replace(tmp_png, output_path)
            if output_path.is_file() and output_path.stat().st_size > 0:
                return
            errors.append("png-move")
        else:
            convert_cmd = [
                settings.ffmpeg_bin,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(tmp_png),
                "-frames:v",
                "1",
                "-q:v",
                "3",
                str(output_path),
            ]
            if not _run_thumbnail_command(convert_cmd, output_path):
                errors.append("png-to-jpeg")
            else:
                return
    finally:
        _remove_quietly(tmp_png)

    raise MediaError(
        "thumbnail extraction failed (tried: " + ", ".join(errors or ["primary"]) + ")"
    )


def extract_thumbnail_from_segment(
    settings: Settings,
    db: Database,
    camera_id: str,
    at_ms: int,
    output_path: Path,
    width: int = 640,
) -> None:
    at_ms = int(at_ms)
    rows = db.segments_overlapping(camera_id, at_ms, at_ms + 1)
    usable: list[tuple[int, int, dict]] = []
    for row in rows:
        try:
            status = str(row.get("status") or "available").lower()
            if status in {"missing", "corrupted"}:
                continue
            seg_start = int(row["start_ms"])
            seg_end = int(row["end_ms"])
            path = Path(str(row["path"]))
        except (KeyError, TypeError, ValueError):
            continue
        if seg_start <= at_ms < seg_end and seg_end > seg_start and path.is_file():
            usable.append((seg_start, seg_end, row))
    if not usable:
        raise RangeUnavailableError(
            "recording is not available for thumbnail",
            reason="no_recordings",
            missing=[(at_ms, at_ms + 1)],
            requested_start_ms=at_ms,
            requested_end_ms=at_ms + 1,
        )
    # Prefer the segment that starts latest (most specific overlapping file).
    usable.sort(key=lambda item: (item[0], -item[1], str(item[2].get("path"))))
    seg_start, seg_end, row = usable[-1]
    offset_ms = max(0, at_ms - seg_start)
    # Seeking to (or past) the last frame yields no output; stay one second
    # before the end when the segment is long enough.
    max_offset = max(0, (seg_end - seg_start) - 1000)
    offset_ms = min(offset_ms, max_offset)
    extract_thumbnail(settings, Path(str(row["path"])), offset_ms, output_path, width=width)


# ---------------------------------------------------------------------------
# HLS playback
# ---------------------------------------------------------------------------


@dataclass
class HlsSession:
    session_id: str
    directory: Path
    playlist_path: Path
    process: subprocess.Popen
    start_position_ms: int
    end_position_ms: int
    media_start_ms: int
    media_end_ms: int
    transcode: bool
    log_path: Path
    created_at: float
    last_access: float
    missing_intervals: list[tuple[int, int]] = field(default_factory=list)
    allow_gaps: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def has_gaps(self) -> bool:
        return bool(self.missing_intervals)

    def touch(self) -> None:
        with self._lock:
            self.last_access = time.monotonic()


class HlsManager:
    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        self._sessions: dict[str, HlsSession] = {}
        self._lock = threading.Lock()
        self._creating = 0

    def cleanup_startup(self) -> None:
        root = self.settings.hls_dir
        if not root.exists():
            return
        for child in root.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)

    def _cleanup_locked(self) -> None:
        now = time.monotonic()
        ttl = self.settings.hls_session_ttl_seconds
        for session_id, session in list(self._sessions.items()):
            if now - session.last_access <= ttl:
                continue
            if session.process.poll() is None:
                session.process.terminate()
                try:
                    session.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    session.process.kill()
            shutil.rmtree(session.directory, ignore_errors=True)
            self._sessions.pop(session_id, None)

    def cleanup(self) -> None:
        with self._lock:
            self._cleanup_locked()

    def create_session(
        self,
        *,
        camera_id: str,
        start_ms: int,
        end_ms: int,
        transcode: bool | None = None,
        allow_gaps: bool = False,
    ) -> HlsSession:
        """Start an HLS playback session.

        ``transcode=None`` uses the ``PLAYBACK_TRANSCODE`` default; ``True`` /
        ``False`` are explicit overrides, so a request can really disable
        transcoding when the environment default is on (audit P2).
        ``allow_gaps=True`` is an explicit per-request opt-in for HLS playback:
        large gaps are skipped and returned in ``missing_intervals``; requests
        that have no useful coverage at all are still rejected.
        """
        if end_ms <= start_ms:
            raise MediaError("end must be after start")
        use_transcode = bool(self.settings.playback_transcode) if transcode is None else bool(transcode)
        use_allow_gaps = bool(allow_gaps)

        with self._lock:
            self._cleanup_locked()
            if len(self._sessions) + self._creating >= self.settings.max_hls_sessions:
                raise HlsBusyError("too many HLS playback sessions; close an old player and retry")
            self._creating += 1

        session_id = uuid.uuid4().hex
        session_dir = self.settings.hls_dir / session_id
        concat_path = session_dir / "concat.txt"
        playlist_path = session_dir / "index.m3u8"
        log_path = session_dir / "ffmpeg.log"

        try:
            tolerance = gap_tolerance_ms(self.settings)
            plan = build_plan(
                self.db,
                camera_id,
                int(start_ms),
                int(end_ms),
                tolerance,
                exact=False,
                allow_gaps=use_allow_gaps,
                settings=self.settings,
            )
            if any(piece.wants_trim for piece in plan.pieces):
                session_dir.mkdir(parents=True, exist_ok=True)
                _materialize_trimmed_pieces(
                    self.settings,
                    plan,
                    session_dir,
                    time.monotonic() + TRIM_TIMEOUT_SECONDS,
                    timeout_label=f"overlap trim timeout ({TRIM_TIMEOUT_SECONDS}s)",
                )
            selection = select_window(plan, exact=False, copy=not use_transcode)

            tail_ms = max(2000, self.settings.hls_segment_seconds * 1000)
            play_duration_ms = selection.duration_ms
            duration_ms = play_duration_ms + tail_ms
            session_dir.mkdir(parents=True, exist_ok=True)
            _write_concat_file(_concat_entries(selection.pieces), concat_path)

            cmd: list[str] = [
                self.settings.ffmpeg_bin,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
            ]
            if use_transcode:
                # Input seek is decode-accurate; output timestamps start at 0
                # so the forced GOP grid aligns with segment boundaries.
                cmd += ["-ss", _seconds(selection.p_start_ms), "-i", str(concat_path)]
                cmd += ["-t", _seconds(duration_ms)]
            else:
                # Stream copy: input seek to the keyframe plus a larger pad so
                # the concat demuxer lands exactly on the intended keyframe
                # (HLS keeps any pre-roll, unlike MP4).  Output-side -ss would
                # skip a GOP for B-frame streams.
                if selection.p_start_ms > 0:
                    cmd += ["-ss", _seconds(selection.p_start_ms + HLS_COPY_SEEK_PAD_MS)]
                cmd += ["-i", str(concat_path)]
                cmd += ["-t", _seconds(duration_ms)]
            cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]

            if use_transcode:
                seg_seconds = max(1, int(self.settings.hls_segment_seconds))
                cmd += [
                    "-c:v",
                    "libx264",
                    "-preset",
                    self.settings.transcode_preset,
                    "-crf",
                    str(self.settings.transcode_crf),
                    "-pix_fmt",
                    "yuv420p",
                    "-vf",
                    f"scale=-2:{self.settings.transcode_height}",
                    # Force a keyframe on the segment grid so every HLS
                    # segment is close to HLS_SEGMENT_SECONDS (audit P2).
                    "-force_key_frames",
                    f"expr:gte(t,n_forced*{seg_seconds})",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                ]
            else:
                cmd += ["-c", "copy"]

            cmd += [
                "-start_number",
                "0",
                "-f",
                "hls",
                "-hls_time",
                str(self.settings.hls_segment_seconds),
                "-hls_segment_type",
                "fmp4",
                "-hls_playlist_type",
                "event",
                "-hls_list_size",
                "0",
                "-hls_flags",
                "independent_segments",
                "-hls_fmp4_init_filename",
                "init.mp4",
                "-hls_segment_filename",
                str(session_dir / "seg-%06d.m4s"),
                str(playlist_path),
            ]

            log_handle = open(log_path, "ab")
            try:
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=log_handle,
                        text=True,
                        cwd=str(session_dir),
                    )
                except OSError as exc:
                    raise MediaError(f"could not start ffmpeg for HLS: {exc}") from exc
            finally:
                log_handle.close()

            wait_seconds = hls_wait_seconds(self.settings, transcode=use_transcode)
            deadline = time.monotonic() + wait_seconds
            ready = False
            while time.monotonic() < deadline:
                # Check the output before the process status. For short clips
                # ffmpeg can finish and exit before the first poll, which must
                # not be mistaken for a failed generation.
                if playlist_path.is_file() and playlist_path.stat().st_size > 0:
                    try:
                        content = playlist_path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        content = ""
                    if "#EXTINF" in content:
                        ready = True
                        break
                if proc.poll() is not None:
                    break
                time.sleep(0.2)

            if not ready:
                exited = proc.poll() is not None
                if not exited:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                error = _tail_text(log_path)
                kind = "transcode" if use_transcode else "copy"
                if exited:
                    raise MediaError(
                        f"HLS generation ({kind}) failed: "
                        + (error or f"ffmpeg exited with code {proc.returncode}")
                    )
                raise HlsTimeoutError(
                    f"HLS generation ({kind}) did not produce segments within "
                    f"{wait_seconds}s (HLS_WAIT_SECONDS/HLS_TRANSCODE_WAIT_SECONDS)"
                    + (f": {error}" if error else ""),
                    timeout_seconds=wait_seconds,
                )

            now = time.monotonic()
            session = HlsSession(
                session_id=session_id,
                directory=session_dir,
                playlist_path=playlist_path,
                process=proc,
                # Player timeline positions are relative to the actual media
                # start; with tolerated gaps/overlaps end_position is the
                # mapped position of the requested real end, not end-start.
                start_position_ms=max(0, int(start_ms) - selection.effective_start_ms),
                end_position_ms=max(0, selection.p_end_ms - selection.p_start_ms),
                media_start_ms=selection.effective_start_ms,
                media_end_ms=selection.expected_end_ms,
                transcode=use_transcode,
                allow_gaps=use_allow_gaps,
                log_path=log_path,
                created_at=now,
                last_access=now,
                missing_intervals=list(plan.missing),
            )
            with self._lock:
                self._sessions[session_id] = session
            return session
        except Exception:
            shutil.rmtree(session_dir, ignore_errors=True)
            raise
        finally:
            with self._lock:
                self._creating = max(0, self._creating - 1)

    def get_session(self, session_id: str) -> HlsSession | None:
        with self._lock:
            self._cleanup_locked()
            session = self._sessions.get(session_id)
        if session:
            session.touch()
        return session

    def resolve_file(self, session_id: str, filename: str) -> Path | None:
        session = self.get_session(session_id)
        if not session:
            return None
        if not filename or Path(filename).name != filename:
            return None
        candidate = session.directory / filename
        try:
            candidate.resolve().relative_to(session.directory.resolve())
        except ValueError:
            return None
        return candidate if candidate.is_file() else None

    def delete_session(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if not session:
            return
        if session.process.poll() is None:
            session.process.terminate()
            try:
                session.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                session.process.kill()
        shutil.rmtree(session.directory, ignore_errors=True)

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            if session.process.poll() is None:
                session.process.terminate()
                try:
                    session.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    session.process.kill()
            shutil.rmtree(session.directory, ignore_errors=True)

    def info(self, session_id: str) -> dict | None:
        session = self.get_session(session_id)
        if not session:
            return None
        return {
            "session_id": session.session_id,
            "playlist_url": f"/hls/{session.session_id}/index.m3u8",
            "start_position_ms": session.start_position_ms,
            "end_position_ms": session.end_position_ms,
            "media_start_ms": session.media_start_ms,
            "media_end_ms": session.media_end_ms,
            "transcode": session.transcode,
            "allow_gaps": session.allow_gaps,
            "has_gaps": session.has_gaps,
            "missing_intervals": [[int(a), int(b)] for a, b in session.missing_intervals],
        }


def update_export_progress(db: Database, job_id: str, fraction: float) -> None:
    db.update_export_job(job_id, {"progress": round(min(1.0, max(0.0, fraction)), 4)})


def now_iso() -> str:
    return iso_utc(now_ms())
