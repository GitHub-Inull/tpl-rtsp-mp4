"""RTSP recorder.

The recorder is a long-running supervisor around a single FFmpeg child.  FFmpeg
copies the camera's video stream into 300-second MP4 segments (UTC date
directories + ``YYYYMMDDTHHMMSSZ.mp4`` names) and, depending on
``RECORD_AUDIO_MODE``, either copies compatible audio or transcodes only the
audio track to AAC.

Reliability properties (see docs/audit-fix-contract.md §2):

* ``RECORD_AUDIO_MODE=auto`` probes the RTSP audio codec on every (re)connect.
  AAC/MP3/AC-3 and friends are stream-copied; G.711 A-law/µ-law and other
  codecs MP4 cannot store are transcoded to AAC while video stays ``-c:v copy``.
  If the probe fails, the safe fallback is an AAC audio transcode (works with
  or without an audio stream).  If a stream copy is rejected by the MP4 muxer,
  ``auto`` upgrades to AAC on the next attempt instead of looping on 0-byte
  files.
* Failed attempts clean up 0-byte placeholder segments and reconnect with
  exponential backoff (2s → 30s cap), suppressing repeated log lines.  A
  stalled FFmpeg child (running but writing nothing for 60s) is restarted.
* On startup, an orphaned FFmpeg from a previous recorder process that was
  SIGKILLed is terminated -- but only when the previous recorder is provably
  gone *and* the process is provably this recorder's FFmpeg (ffmpeg image plus
  the current camera's recording output pattern).  Anything unproven is left
  alone and logged (contract §2.4).
* ``<data_dir>/status/recorder.json`` is atomically refreshed every 2 seconds
  with enough information for the web health endpoint and Docker healthcheck
  to distinguish "recorder alive", "FFmpeg writing", "reconnecting" and
  "camera/stream failed".
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from .config import Settings, ensure_directories
from .recorder_status import (
    DEFAULT_RECORDING_STALE_MS,
    STATUS_WRITE_INTERVAL_SECONDS,
    RecorderStatusWriter,
    read_status_file,
    recorder_status_path,
)
from .utils import now_ms, redact_rtsp_url

LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Audio policy
# ---------------------------------------------------------------------------

#: ``RECORD_AUDIO_MODE`` values.  ``auto`` is the default.
AUDIO_MODES = ("auto", "copy", "aac", "none")
DEFAULT_AUDIO_MODE = "auto"
DEFAULT_AUDIO_BITRATE = "64k"

#: Resolved per-attempt actions: what FFmpeg should do with the audio stream.
AUDIO_ACTIONS = ("copy", "aac", "none")

#: Audio codecs the MP4 muxer can stream-copy without re-encoding.  Everything
#: else (G.711 A-law/µ-law, PCM, G.722/G.726, Opus, ...) is transcoded to AAC
#: in ``auto`` mode.  Kept deliberately conservative: an unnecessary AAC
#: transcode costs a little CPU, a failed stream copy costs the recording.
MP4_COMPATIBLE_AUDIO_CODECS = frozenset({"aac", "mp3", "ac3", "eac3", "alac"})

_AUDIO_BITRATE_RE = re.compile(r"^\d{1,6}[kKmM]?$")

# ---------------------------------------------------------------------------
# Timing / reliability constants (module level so tests can tune them)
# ---------------------------------------------------------------------------

#: Reconnect backoff: first retry after 2s, doubling up to 30s.
RECONNECT_INITIAL_SECONDS = 2.0
RECONNECT_MAX_SECONDS = 30.0
#: An attempt that wrote media for at least this long counts as "healthy", so a
#: later disconnect restarts with the initial (short) delay and clears an
#: auto-mode audio fallback.
HEALTHY_RUN_SECONDS = 10.0
#: Grace period for the first bytes of a new FFmpeg attempt.
STARTUP_GRACE_SECONDS = 20.0
#: If FFmpeg runs but writes nothing for this long, restart it.
STALL_TIMEOUT_SECONDS = 60.0
#: How often the monitor loop scans for the current segment file.
SEGMENT_SCAN_INTERVAL_SECONDS = 1.0
#: How often the monitor loop checks the FFmpeg child / stop event.
POLL_INTERVAL_SECONDS = 0.25
#: Seconds to wait for FFmpeg to finalize the current segment on shutdown.
GRACEFUL_STOP_SECONDS = 15.0
#: Seconds to wait for FFmpeg to exit after SIGTERM during a stall restart.
STALL_STOP_SECONDS = 5.0

#: Bounded FFmpeg stderr history kept for failure classification.
STDERR_TAIL_LINES = 40
#: Distinct FFmpeg stderr lines logged per attempt before suppressing the rest.
MAX_STDERR_LOG_LINES = 20
MAX_ERROR_LENGTH = 400

#: ffmpeg's segment muxer uses the wall clock for strftime names; real-time
#: RTSP input advances the clock at 1x so names are unique per segment.
SEGMENT_NAME_RE = re.compile(r"^\d{8}T\d{6}Z\.mp4$")

# fMP4 (optional, RECORD_FMP4=1): fragments at keyframes so a segment remains
# readable up to the last complete fragment if FFmpeg is killed abruptly.
FMP4_MOVFLAGS = "movflags=+frag_keyframe+empty_moov+default_base_moof"


# ---------------------------------------------------------------------------
# Settings helpers (tolerant of Settings objects from older checkouts)
# ---------------------------------------------------------------------------


def _get_setting(settings: Any, name: str, default: Any) -> Any:
    value = getattr(settings, name, default)
    return default if value is None else value


def normalize_audio_mode(value: Any) -> str:
    """Normalize a configured audio mode; unknown/empty values mean ``auto``."""
    text = str(value or "").strip().lower()
    return text if text in AUDIO_MODES else DEFAULT_AUDIO_MODE


def configured_audio_mode(settings: Any) -> str:
    return normalize_audio_mode(_get_setting(settings, "record_audio_mode", DEFAULT_AUDIO_MODE))


def configured_audio_bitrate(settings: Any) -> str:
    raw = str(_get_setting(settings, "record_audio_bitrate", DEFAULT_AUDIO_BITRATE)).strip()
    return raw if _AUDIO_BITRATE_RE.match(raw) else DEFAULT_AUDIO_BITRATE


def configured_record_fmp4(settings: Any) -> bool:
    value = _get_setting(settings, "record_fmp4", False)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "y"}
    return bool(value)


def configured_stall_timeout(settings: Any) -> float:
    raw = _get_setting(settings, "record_stall_timeout_seconds", STALL_TIMEOUT_SECONDS)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = STALL_TIMEOUT_SECONDS
    return float(min(max(value, 2.0), 3600.0))


# ---------------------------------------------------------------------------
# Audio probing / decision
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AudioProbe:
    """Result of probing the RTSP source for an audio stream."""

    ok: bool
    codec: str | None = None
    error: str = ""

    @property
    def has_audio(self) -> bool:
        return self.ok and bool(self.codec)


def build_audio_probe_command(settings: Settings) -> list[str]:
    """Build the ``ffprobe`` command used to detect the RTSP audio codec."""
    return [
        settings.ffprobe_bin,
        "-hide_banner",
        "-v",
        "error",
        "-rtsp_transport",
        "tcp",
        "-timeout",
        str(settings.rtsp_timeout_us),
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=codec_name",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        "-i",
        settings.rtsp_url,
    ]


def probe_audio(settings: Settings, timeout: float | None = None) -> AudioProbe:
    """Probe the RTSP audio codec; never raises for network/ffprobe failures.

    * ``AudioProbe(True, None)``   – reachable source, no audio stream;
    * ``AudioProbe(True, codec)``  – reachable source with an audio stream;
    * ``AudioProbe(False, None, error)`` – probe failed (connection, timeout...).
    """
    if not settings.rtsp_url:
        return AudioProbe(False, None, "RTSP_URL is not configured")
    cmd = build_audio_probe_command(settings)
    if timeout is None:
        timeout = max(5.0, float(settings.rtsp_timeout_us) / 1_000_000 + 5.0)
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
        return AudioProbe(False, None, f"audio probe timed out after {timeout:.0f}s")
    except OSError as exc:
        return AudioProbe(False, None, f"audio probe could not start: {exc}")
    if result.returncode != 0:
        detail = _last_meaningful_line(result.stderr) or f"ffprobe exited with code {result.returncode}"
        return AudioProbe(False, None, _truncate(_redact(detail)))
    codec = ""
    for line in (result.stdout or "").splitlines():
        if line.strip():
            codec = line.strip().split()[0].lower()
            break
    return AudioProbe(True, codec or None, "")


def choose_audio_action(
    mode: str,
    probe: AudioProbe | None = None,
    *,
    force_action: str | None = None,
) -> str:
    """Resolve the FFmpeg audio action (``copy``/``aac``/``none``) for a mode.

    ``auto`` rules:
      * probe says no audio stream            -> ``none`` (video only);
      * probe says AAC/MP3/AC-3/E-AC-3/ALAC   -> ``copy``;
      * probe says anything else (G.711, ...) -> ``aac``;
      * probe failed / not supplied           -> ``aac`` (safe fallback: works
        with or without an audio stream and never fails because of an
        unsupported audio codec).

    ``force_action`` lets the recorder pin a fallback action after a stream
    copy was rejected by the muxer.
    """
    mode = normalize_audio_mode(mode)
    if mode == "none":
        return "none"
    if mode == "aac":
        return "aac"
    if mode == "copy":
        return "copy"
    if force_action in AUDIO_ACTIONS:
        return str(force_action)
    if probe is None or not probe.ok:
        return "aac"
    if not probe.codec:
        return "none"
    return "copy" if probe.codec.strip().lower() in MP4_COMPATIBLE_AUDIO_CODECS else "aac"


def default_audio_action(settings: Any) -> str:
    """Audio action for ``build_recorder_command`` when none is resolved yet.

    ``auto`` cannot probe inside a pure command builder, so it returns the safe
    ``aac`` fallback; ``run_recorder`` always probes and passes an explicit
    action.
    """
    return choose_audio_action(configured_audio_mode(settings), None)


def _normalize_audio_action(value: str) -> str:
    text = str(value or "").strip().lower()
    if text not in AUDIO_ACTIONS:
        raise ValueError(f"audio_action must be one of {AUDIO_ACTIONS}, got {value!r}")
    return text


# ---------------------------------------------------------------------------
# FFmpeg command
# ---------------------------------------------------------------------------


def build_recorder_command(settings: Settings, audio_action: str | None = None) -> list[str]:
    """Build the FFmpeg recording command.

    ``audio_action`` is the resolved action from :func:`choose_audio_action`
    (``copy``/``aac``/``none``).  When omitted, the action is derived from
    ``RECORD_AUDIO_MODE`` without probing (``auto`` -> safe ``aac``).
    """
    if not settings.rtsp_url:
        raise RuntimeError("RTSP_URL is required for the recorder")
    action = _normalize_audio_action(audio_action) if audio_action is not None else default_audio_action(settings)

    strftime = "%Y%m%dT%H%M%SZ"
    pattern = settings.record_camera_dir / "%Y%m%d" / f"{strftime}.mp4"

    cmd: list[str] = [
        settings.ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "warning",
        "-rtsp_transport",
        "tcp",
        "-timeout",
        str(settings.rtsp_timeout_us),
        "-i",
        settings.rtsp_url,
        "-map",
        "0:v:0",
    ]
    if action != "none":
        # "?" makes the audio stream optional: cameras without audio, or a
        # source that dropped its audio stream, still record video.
        cmd += ["-map", "0:a:0?"]
    cmd += ["-c:v", "copy"]
    if action == "copy":
        cmd += ["-c:a", "copy"]
    elif action == "aac":
        cmd += ["-c:a", "aac", "-b:a", configured_audio_bitrate(settings)]

    cmd += [
        "-f",
        "segment",
        "-segment_time",
        str(max(5, int(settings.segment_seconds))),
        "-reset_timestamps",
        "1",
        "-strftime",
        "1",
        "-strftime_mkdir",
        "1",
        "-segment_format",
        "mp4",
    ]
    if configured_record_fmp4(settings):
        cmd += ["-segment_format_options", FMP4_MOVFLAGS]
    if settings.segment_at_clocktime:
        cmd += ["-segment_atclocktime", "1"]
    cmd += ["-y", pattern.as_posix()]
    return cmd


# ---------------------------------------------------------------------------
# Failure classification / redaction
# ---------------------------------------------------------------------------

_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^/@\s:]+:)[^@\s]+@")
_SECRET_QUERY_RE = re.compile(
    r"(?i)((?:^|[\s?&])(?:token|password|passwd|pwd|secret|apikey|api_key|auth)=)[^&\s]+"
)

_AUDIO_INCOMPATIBLE_MARKERS = (
    "could not find tag for codec",
    "codec not currently supported in container",
    "codec not supported in container",
    "codec not currently supported in the container",
)

_AUTH_MARKERS = (
    "401 unauthorized",
    "403 forbidden",
    "server returned 401",
    "server returned 403",
    "unauthorized",
    "authentication failed",
)

_NOT_FOUND_MARKERS = (
    "404 not found",
    "server returned 404",
    "stream not found",
)

_NO_VIDEO_MARKERS = (
    "no video stream",
    "could not find codec parameters",
    "matches no streams",
    "decoding requested, but no streams with matching codec found",
    "stream map '0:v:0' matches no streams",
)

_BENIGN_STDERR_MARKERS = (
    "guessed channel layout",
    "discarding stream metadata",
    "too many bits",
    "deprecated pixel format",
    "non-monotonous dts",
    "non-monotonic dts",
    "timestamps are unset",
    "last message repeated",
)


@dataclass(frozen=True)
class FailureInfo:
    """Classified FFmpeg failure (already redacted, safe for status/logs)."""

    reason: str
    category: str = "ffmpeg"
    audio_incompatible: bool = False


def _redact(text: str) -> str:
    """Remove credentials from any text that may be logged or persisted."""
    if not text:
        return ""
    text = redact_rtsp_url(text)
    text = _CREDENTIALS_RE.sub(r"\1***@", text)
    text = _SECRET_QUERY_RE.sub(r"\1***", text)
    return text


def _truncate(text: str, limit: int = MAX_ERROR_LENGTH) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _last_meaningful_line(text: str) -> str:
    for raw in reversed((text or "").splitlines()):
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if any(marker in low for marker in _BENIGN_STDERR_MARKERS):
            continue
        return line
    return ""


def _contains_any(text: str, markers: Iterable[str]) -> bool:
    return any(marker in text for marker in markers)


def classify_ffmpeg_failure(
    stderr_text: str,
    returncode: int | None = None,
    *,
    stall_reason: str = "",
) -> FailureInfo:
    """Turn FFmpeg stderr + exit code into a short, redacted, actionable reason."""
    text = (stderr_text or "").lower()

    if _contains_any(text, _AUDIO_INCOMPATIBLE_MARKERS):
        match = re.search(r"could not find tag for codec ([a-z0-9_]+)", text)
        codec = match.group(1) if match else ""
        if codec:
            reason = (
                f"audio codec '{codec}' is not supported in the MP4 container; "
                "use RECORD_AUDIO_MODE=aac or auto"
            )
        else:
            reason = "audio codec is not supported in the MP4 container; use RECORD_AUDIO_MODE=aac or auto"
        return FailureInfo(reason, "audio", True)

    if _contains_any(text, _AUTH_MARKERS):
        return FailureInfo("RTSP authentication failed; check RTSP_URL credentials", "auth")

    if _contains_any(text, _NOT_FOUND_MARKERS):
        return FailureInfo("RTSP stream was not found (404); check the RTSP_URL path", "not_found")

    if "connection refused" in text:
        return FailureInfo("RTSP connection refused (camera offline or wrong host/port)", "network")
    if "no route to host" in text or "network is unreachable" in text:
        return FailureInfo("RTSP host unreachable (network route missing)", "network")
    if "failed to resolve hostname" in text or "name or service not known" in text or "temporary failure in name resolution" in text:
        return FailureInfo("RTSP hostname could not be resolved", "network")
    if "connection reset by peer" in text or "broken pipe" in text:
        return FailureInfo("RTSP connection closed by the camera", "network")
    if "timed out" in text or "timeout" in text:
        return FailureInfo("RTSP connection or I/O timed out", "network")
    if "end of file" in text:
        return FailureInfo("RTSP stream ended unexpectedly (camera closed the connection)", "network")
    if "server returned 5" in text:
        return FailureInfo("RTSP server returned a 5xx error", "network")

    if _contains_any(text, _NO_VIDEO_MARKERS):
        return FailureInfo("RTSP source has no usable video stream", "no_video")

    if "no space left on device" in text or "disk quota exceeded" in text:
        return FailureInfo("disk is full while writing the recording", "disk")
    if "read-only file system" in text:
        return FailureInfo("recording directory is read-only", "disk")
    if "permission denied" in text or "operation not permitted" in text:
        return FailureInfo("permission denied while writing the recording", "disk")

    if "invalid data found when processing input" in text:
        return FailureInfo("RTSP input data was invalid or unreadable", "input")
    if "could not write header" in text:
        return FailureInfo("FFmpeg could not write the MP4 header (codec or output path problem)", "muxer")
    if "immediate exit requested" in text:
        return FailureInfo("FFmpeg was asked to exit immediately", "ffmpeg")

    detail = _last_meaningful_line(stderr_text)
    if stall_reason:
        reason = stall_reason
        low = detail.lower()
        looks_like_error = any(
            token in low
            for token in ("error", "failed", "invalid", "could not", "unable", "refused", "denied", "no such", "timed out")
        )
        if detail and looks_like_error:
            reason = f"{reason}; ffmpeg: {_redact(detail)}"
        return FailureInfo(_truncate(_redact(reason)), "stall")

    if detail:
        reason = f"FFmpeg failed (exit code {returncode}): {_redact(detail)}"
    elif returncode is not None:
        reason = f"FFmpeg exited unexpectedly with code {returncode}"
    else:
        reason = "FFmpeg exited unexpectedly"
    return FailureInfo(_truncate(_redact(reason)), "ffmpeg")


def reconnect_delay(failure_streak: int) -> float:
    """Exponential reconnect backoff: 2s, 4s, 8s, 16s, 30s, 30s, ..."""
    streak = max(1, int(failure_streak))
    delay = RECONNECT_INITIAL_SECONDS * (2 ** min(streak - 1, 10))
    return float(min(RECONNECT_MAX_SECONDS, delay))


# ---------------------------------------------------------------------------
# Segment discovery
# ---------------------------------------------------------------------------


def ensure_segment_directories(settings: Settings, days: int = 3) -> None:
    """Create the date directories used by the next few UTC days.

    The segment muxer's strftime_mkdir option only creates the last directory
    component on some builds, so the parent date directory is managed here.
    """
    now = datetime.now(timezone.utc)
    for offset in range(max(1, days)):
        day = (now + timedelta(days=offset)).strftime("%Y%m%d")
        (settings.record_camera_dir / day).mkdir(parents=True, exist_ok=True)


def segment_start_ms_from_name(path: Path) -> int | None:
    """Parse the UTC start timestamp embedded in a recorder segment name."""
    if not SEGMENT_NAME_RE.match(path.name):
        return None
    try:
        parsed = datetime.strptime(path.stem, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return int(parsed.timestamp() * 1000)


def _segment_directories(settings: Settings, now: datetime | None = None) -> list[Path]:
    """UTC date directories that may contain the current recording.

    Yesterday is included so a recording that spans UTC midnight (or a restart
    just after midnight) still sees its files.
    """
    current = now or datetime.now(timezone.utc)
    days = {(current + timedelta(days=offset)).strftime("%Y%m%d") for offset in (-1, 0, 1)}
    root = settings.record_camera_dir
    directories: list[Path] = []
    for day in sorted(days):
        directory = root / day
        try:
            if directory.is_dir():
                directories.append(directory)
        except OSError:
            continue
    return directories


def _iter_segments(settings: Settings, now: datetime | None = None) -> Iterable[Path]:
    """Yield recorder-named segment files from the recent UTC date directories."""
    for directory in _segment_directories(settings, now):
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for path in entries:
            if SEGMENT_NAME_RE.match(path.name):
                yield path


def _recent_segment_stats(
    settings: Settings,
    *,
    since_ms: int,
    now: datetime | None = None,
) -> list[tuple[Path, int, int]]:
    """Return ``(path, mtime_ms, size)`` for segments modified at/after since_ms."""
    result: list[tuple[Path, int, int]] = []
    for path in _iter_segments(settings, now):
        try:
            stat = path.stat()
        except OSError:
            continue
        mtime_ms = int(stat.st_mtime * 1000)
        if mtime_ms >= since_ms:
            result.append((path, mtime_ms, stat.st_size))
    return result


def latest_segment_file(settings: Settings, now: datetime | None = None) -> Path | None:
    """Newest non-empty recorder segment in the recent UTC date directories."""
    best: Path | None = None
    best_key: tuple[int, str] | None = None
    for path in _iter_segments(settings, now):
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_size <= 0:
            continue
        key = (int(stat.st_mtime * 1000), path.name)
        if best_key is None or key > best_key:
            best_key = key
            best = path
    return best


def _cleanup_zero_byte_segments(settings: Settings, *, since_ms: int) -> int:
    """Delete 0-byte placeholder segments created by this attempt.

    FFmpeg leaves a 0-byte file behind when it cannot write the MP4 header
    (for example an unsupported audio codec).  Those files are useless and
    only clutter the archive/indexer, so they are removed.  Non-empty partial
    files are never deleted: they are evidence and may still be recoverable.
    """
    removed = 0
    for path in _iter_segments(settings):
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_size == 0 and int(stat.st_mtime * 1000) >= since_ms:
            try:
                path.unlink()
            except OSError as exc:
                LOGGER.debug("could not remove empty segment %s: %s", path, exc)
                continue
            removed += 1
            LOGGER.warning("removed empty recording file %s", path.name)
    return removed


# ---------------------------------------------------------------------------
# Process / stderr helpers
# ---------------------------------------------------------------------------


def _pump_stderr(stream: Any, tail: deque[str] | None = None) -> None:
    """Forward FFmpeg stderr to the log, redacted, with repeat suppression.

    Lines are collected in ``tail`` (bounded) for failure classification.
    Identical consecutive lines are counted instead of logged repeatedly, and
    only the first ``MAX_STDERR_LOG_LINES`` distinct lines are logged at
    warning level for one attempt, so a camera that repeatedly emits warnings
    cannot flood the log.
    """
    last_line = ""
    repeats = 0
    logged = 0
    suppressed = False
    try:
        for raw in stream:
            text = _redact(raw.rstrip())
            if not text:
                continue
            if tail is not None:
                tail.append(text)
            if text == last_line:
                repeats += 1
                continue
            if repeats:
                # Repeat summaries share the same per-attempt budget as the
                # normal lines; otherwise alternating repeats would bypass the
                # suppression limit and flood the log.
                if not suppressed and logged < MAX_STDERR_LOG_LINES:
                    LOGGER.warning("ffmpeg: previous message repeated %s more time(s)", repeats)
                repeats = 0
            last_line = text
            if logged < MAX_STDERR_LOG_LINES:
                LOGGER.warning("ffmpeg: %s", _truncate(text, 500))
                logged += 1
            elif not suppressed:
                LOGGER.warning("ffmpeg: further messages suppressed for this attempt")
                suppressed = True
    except Exception:  # pragma: no cover - stream teardown races
        pass
    finally:
        if repeats and not suppressed and logged < MAX_STDERR_LOG_LINES:
            LOGGER.warning("ffmpeg: previous message repeated %s more time(s)", repeats)


def _terminate_process(proc: subprocess.Popen, *, graceful_seconds: float) -> None:
    """Stop FFmpeg gracefully so it can finalize the current MP4, then SIGKILL.

    POSIX: ``SIGTERM`` makes FFmpeg finish the current segment (writing the
    ``moov`` atom) and exit.  Windows: the child is started in its own process
    group and receives ``CTRL_BREAK_EVENT``, which FFmpeg's console handler
    treats the same way (``TerminateProcess``, i.e. ``proc.terminate()``, would
    leave the in-progress segment without a ``moov`` atom).
    """
    if proc.poll() is not None:
        return
    signalled = False
    if os.name == "nt":
        send_signal = getattr(proc, "send_signal", None)
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        if send_signal is not None and ctrl_break is not None:
            try:
                send_signal(ctrl_break)
                signalled = True
            except (OSError, ValueError, AttributeError):
                signalled = False
    if not signalled:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=graceful_seconds)
        return
    except subprocess.TimeoutExpired:
        pass
    LOGGER.warning("ffmpeg pid %s did not stop within %.0fs, killing", proc.pid, graceful_seconds)
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        LOGGER.error("ffmpeg pid %s could not be reaped after kill", proc.pid)


# ---------------------------------------------------------------------------
# Startup orphan FFmpeg cleanup (contract §2.4)
# ---------------------------------------------------------------------------
#
# If the recorder process itself is SIGKILLed while the container/supervisor
# stays alive, the FFmpeg child can survive as an orphan and keep writing
# segments.  When the recorder starts again it reads the previous status file
# and terminates that orphan -- but only when it can prove (a) the previous
# recorder is gone and (b) the process is this recorder's FFmpeg.  Anything
# unproven is left alone and logged.

ORPHAN_TERMINATE_GRACE_SECONDS = 10.0


def _pid_is_alive(pid: int) -> bool:
    """Best-effort liveness check (False for zombies / missing processes)."""
    pid = int(pid or 0)
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            # Liveness is unknown, not "dead".  Treating a failed query as
            # death would let orphan cleanup proceed on an unproven premise
            # and terminate an FFmpeg that a still-running recorder owns.
            return True
        if result.returncode != 0:
            # tasklist exits non-zero on a query failure (with empty stdout);
            # that is not proof that the process is gone either.
            return True
        return f'"{pid}"' in (result.stdout or "")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # A zombie still answers kill(pid, 0) but is not running any more.
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        state = stat_text.rsplit(")", 1)[1].split()[0]
        if state == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def _process_image_and_cmdline(pid: int) -> tuple[str | None, str | None]:
    """Best-effort (image basename, raw command line) for a live process.

    Returns ``(None, None)`` when the information cannot be obtained; callers
    must treat that as "ownership not proven" and never kill on it.
    """
    pid = int(pid)
    if os.name == "nt":
        image: str | None = None
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            ).stdout
            for line in out.splitlines():
                parts = [part.strip().strip('"') for part in line.split('","')]
                if len(parts) >= 2 and parts[1] == str(pid):
                    image = parts[0]
                    break
        except (OSError, subprocess.TimeoutExpired):
            image = None
        shell = shutil.which("powershell") or shutil.which("pwsh")
        cmdline: str | None = None
        if shell:
            script = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"
            try:
                result = subprocess.run(
                    [shell, "-NoProfile", "-NonInteractive", "-Command", script],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                )
                cmdline = (result.stdout or "").strip() or None
            except (OSError, subprocess.TimeoutExpired):
                cmdline = None
        if image is None and cmdline:
            try:
                image = os.path.basename(cmdline.strip().strip('"').split()[0])
            except (IndexError, ValueError):
                image = None
        return image, cmdline

    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None, None
    parts = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
    if not parts:
        return None, None
    return os.path.basename(parts[0]), " ".join(parts)


def _recording_pattern(settings: Any) -> str:
    """The exact output-pattern argument the recorder passes to FFmpeg."""
    return (settings.record_camera_dir / "%Y%m%d" / "%Y%m%dT%H%M%SZ.mp4").as_posix()


def _ffmpeg_image_matches(image: str | None, ffmpeg_bin: str) -> bool:
    """Exact basename match between the candidate image and configured FFmpeg.

    A substring check would accept unrelated programs such as
    ``ffmpeg-helper.exe``; only the configured executable (or its Windows
    ``.exe`` form) proves that the candidate is our FFmpeg.
    """
    if not image:
        return False
    name = image.strip().strip('"').replace("\\", "/").rsplit("/", 1)[-1].lower()
    expected = os.path.basename(str(ffmpeg_bin or "")).strip().strip('"').lower()
    if not name or not expected:
        return False
    if name == expected:
        return True
    if os.name == "nt":
        return name == f"{expected}.exe" or f"{name}.exe" == expected
    return False


def _cmdline_has_exact_arg(cmdline: str, argument: str) -> bool:
    """True when ``argument`` is a whole argument of ``cmdline``.

    Bounded by start/end/whitespace/quotes so ``<pattern>.bak`` or
    ``prefix<pattern>`` is not accepted as the recorder's output pattern.
    """
    if not cmdline or not argument:
        return False
    return (
        re.search(
            rf'(?:^|[\s"\']){re.escape(argument)}(?:$|[\s"\'])',
            cmdline,
        )
        is not None
    )


def _orphan_ffmpeg_owned_by_recorder(settings: Any, pid: int) -> tuple[bool, str]:
    """Prove that ``pid`` is an FFmpeg started by this recorder (and camera)."""
    image, cmdline = _process_image_and_cmdline(pid)
    if image is None and cmdline is None:
        return False, "process image/command line unavailable"
    ffmpeg_bin = str(_get_setting(settings, "ffmpeg_bin", "ffmpeg") or "ffmpeg")
    if not _ffmpeg_image_matches(image, ffmpeg_bin):
        return False, f"process image {image!r} is not the configured ffmpeg"
    if not cmdline:
        return False, "command line unavailable"
    if not _cmdline_has_exact_arg(cmdline, _recording_pattern(settings)):
        return False, "command line does not contain the current recording output pattern"
    return True, "ffmpeg image and current recording pattern matched"


def _terminate_pid(pid: int, *, graceful_seconds: float = ORPHAN_TERMINATE_GRACE_SECONDS) -> bool:
    """Terminate an orphan process: graceful first (finalize MP4), then force."""
    pid = int(pid)
    if not _pid_is_alive(pid):
        return True
    if os.name == "nt":
        sent = False
        ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break is not None:
            try:
                os.kill(pid, ctrl_break)  # targets the ffmpeg process group if ours
                sent = True
            except OSError:
                sent = False
        deadline = time.monotonic() + (graceful_seconds if sent else 0.5)
        while time.monotonic() < deadline:
            if not _pid_is_alive(pid):
                return True
            time.sleep(0.1)
        try:
            subprocess.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return not _pid_is_alive(pid)
        deadline = time.monotonic() + graceful_seconds
        while time.monotonic() < deadline:
            if not _pid_is_alive(pid):
                return True
            time.sleep(0.1)
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not _pid_is_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_is_alive(pid)


def cleanup_orphan_ffmpeg(settings: Any) -> str:
    """Terminate a previous recorder's orphan FFmpeg when ownership is proven.

    Returns a short outcome string (useful for logs and tests):
    ``no_status``, ``no_ffmpeg_pid``, ``previous_recorder_alive``,
    ``unknown_recorder_pid``, ``ffmpeg_not_running``, ``not_proven:<why>``,
    ``terminated`` or ``failed``.

    Guardrails (contract §2.4):
      * never touch anything while the previous recorder process is alive;
      * without a usable previous ``recorder_pid`` the liveness cannot be
        established, so nothing is killed;
      * the candidate must be an ffmpeg whose command line contains this
        camera's exact recording output pattern (Linux: ``/proc/<pid>/cmdline``;
        Windows: image name + Win32_Process command line);
      * if ownership cannot be proven or the platform cannot be inspected, the
        process is left alone and the residual risk is logged.
    """
    try:
        payload = read_status_file(recorder_status_path(settings))
    except Exception:
        return "no_status"
    if not isinstance(payload, dict):
        return "no_status"
    try:
        old_recorder_pid = int(payload.get("recorder_pid") or 0)
        old_ffmpeg_pid = int(payload.get("ffmpeg_pid") or 0)
    except (TypeError, ValueError):
        return "no_ffmpeg_pid"
    if old_ffmpeg_pid <= 0:
        return "no_ffmpeg_pid"
    if old_recorder_pid <= 0:
        LOGGER.warning(
            "previous recorder_pid is missing from the status file; not touching ffmpeg pid %s "
            "(cannot prove the previous recorder is gone)",
            old_ffmpeg_pid,
        )
        return "unknown_recorder_pid"
    if old_recorder_pid != os.getpid() and _pid_is_alive(old_recorder_pid):
        LOGGER.warning(
            "previous recorder pid %s is still alive; not touching ffmpeg pid %s",
            old_recorder_pid,
            old_ffmpeg_pid,
        )
        return "previous_recorder_alive"
    if not _pid_is_alive(old_ffmpeg_pid):
        return "ffmpeg_not_running"
    owned, detail = _orphan_ffmpeg_owned_by_recorder(settings, old_ffmpeg_pid)
    if not owned:
        LOGGER.warning(
            "orphan ffmpeg candidate pid %s was not terminated: %s (residual risk: duplicate recording)",
            old_ffmpeg_pid,
            detail,
        )
        return f"not_proven: {detail}"
    LOGGER.warning(
        "previous recorder (pid %s) is gone; terminating orphan ffmpeg pid %s (%s)",
        old_recorder_pid,
        old_ffmpeg_pid,
        detail,
    )
    if _terminate_pid(old_ffmpeg_pid, graceful_seconds=ORPHAN_TERMINATE_GRACE_SECONDS):
        LOGGER.warning("orphan ffmpeg pid %s terminated; continuing startup", old_ffmpeg_pid)
        return "terminated"
    LOGGER.error(
        "could not terminate orphan ffmpeg pid %s; continuing startup (duplicate recording risk)",
        old_ffmpeg_pid,
    )
    return "failed"


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def run_recorder(settings: Settings, stop_event: threading.Event | None = None) -> None:
    """Run the recorder until ``stop_event`` is set or a signal arrives.

    ``stop_event`` is optional so tests (or the single-container supervisor)
    can request a graceful stop without sending a process signal.
    """
    ensure_directories(settings)
    if not settings.rtsp_url:
        raise RuntimeError("RTSP_URL is required for the recorder")

    stop = stop_event if stop_event is not None else threading.Event()

    if stop_event is None:
        def handle_signal(signum, frame):  # noqa: ARG001
            LOGGER.info("recorder received signal %s, stopping", signum)
            stop.set()

        try:
            signal.signal(signal.SIGTERM, handle_signal)
            signal.signal(signal.SIGINT, handle_signal)
            # On Windows a console CTRL_BREAK (used for a graceful stop, like
            # SIGTERM on POSIX) is delivered as SIGBREAK.
            sigbreak = getattr(signal, "SIGBREAK", None)
            if sigbreak is not None:
                signal.signal(sigbreak, handle_signal)
        except ValueError:
            # Not in the main thread (for example while running from tests).
            pass

    env = os.environ.copy()
    env["TZ"] = "UTC"

    ensure_segment_directories(settings)
    directory_stop = stop

    def directory_loop() -> None:
        while not directory_stop.is_set():
            try:
                ensure_segment_directories(settings)
            except Exception:
                LOGGER.exception("could not create date directories for recording")
            directory_stop.wait(300)

    threading.Thread(
        target=directory_loop,
        name="recording-date-directories",
        daemon=True,
    ).start()

    # -- startup orphan cleanup (contract §2.4) --------------------------
    # Read the previous status *before* this run overwrites it: if the last
    # recorder was SIGKILLed, its FFmpeg child may still be recording.
    try:
        orphan_outcome = cleanup_orphan_ffmpeg(settings)
    except Exception:
        LOGGER.exception("startup orphan ffmpeg check failed; continuing startup")
        orphan_outcome = "error"
    if orphan_outcome not in {"no_status", "no_ffmpeg_pid", "ffmpeg_not_running"}:
        LOGGER.info("startup orphan check: %s", orphan_outcome)

    # -- status file -----------------------------------------------------
    status = RecorderStatusWriter(
        recorder_status_path(settings),
        settings.camera_id,
        recording_stale_ms=DEFAULT_RECORDING_STALE_MS,
    )

    # Seed the status with the most recent existing segment so a restart does
    # not blank the UI until the first new bytes are written.
    initial: dict[str, Any] = {}
    try:
        latest = latest_segment_file(settings)
    except OSError:
        latest = None
    if latest is not None:
        try:
            stat = latest.stat()
            mtime_ms = int(stat.st_mtime * 1000)
            initial = {
                "last_segment_path": str(latest),
                "last_segment_started_at_ms": segment_start_ms_from_name(latest) or mtime_ms,
                "last_write_at_ms": mtime_ms,
                "last_segment_end_ms": mtime_ms,
                "current_segment_bytes": int(stat.st_size),
            }
        except OSError:
            initial = {}
    status.update(online=True, ffmpeg_pid=0, recording=False, **initial)

    ticker_stop = threading.Event()

    def status_ticker() -> None:
        while not ticker_stop.wait(STATUS_WRITE_INTERVAL_SECONDS):
            try:
                status.touch()
            except Exception:  # pragma: no cover - defensive
                LOGGER.exception("recorder status ticker failed")

    threading.Thread(target=status_ticker, name="recorder-status", daemon=True).start()

    # -- configuration summary (once) ------------------------------------
    mode = configured_audio_mode(settings)
    raw_mode = str(_get_setting(settings, "record_audio_mode", DEFAULT_AUDIO_MODE) or "").strip()
    if raw_mode and raw_mode.lower() not in AUDIO_MODES:
        LOGGER.warning("invalid RECORD_AUDIO_MODE=%r; using %r", raw_mode, DEFAULT_AUDIO_MODE)
    raw_bitrate = str(_get_setting(settings, "record_audio_bitrate", DEFAULT_AUDIO_BITRATE) or "").strip()
    if raw_bitrate and configured_audio_bitrate(settings) != raw_bitrate:
        LOGGER.warning("invalid RECORD_AUDIO_BITRATE=%r; using %r", raw_bitrate, DEFAULT_AUDIO_BITRATE)
    fmp4_enabled = configured_record_fmp4(settings)
    if fmp4_enabled:
        LOGGER.warning(
            "RECORD_FMP4 is enabled: fragmented MP4 segments are experimental; "
            "verify indexing, playback and export before relying on them"
        )
    stall_timeout = configured_stall_timeout(settings)

    LOGGER.info(
        "starting RTSP recorder for camera=%s segment=%ss audio_mode=%s fmp4=%s url_configured=%s",
        settings.camera_id,
        settings.segment_seconds,
        mode,
        fmp4_enabled,
        bool(settings.rtsp_url),
    )

    force_audio_action: str | None = None
    failure_streak = 0
    attempt = 0
    last_logged_reason = ""
    last_logged_attempt = 0
    last_audio_codec = ""
    probe_fail_streak = 0
    last_probe_error = ""
    last_probe_log_attempt = 0
    active_proc: subprocess.Popen | None = None

    try:
        while not stop.is_set():
            attempt += 1

            # -- resolve audio action (probe only in auto mode) ----------
            audio_codec = ""
            if mode == "auto" and force_audio_action is None:
                if stop.is_set():
                    break
                probe = probe_audio(settings)
                if stop.is_set():
                    break
                if probe.ok:
                    audio_codec = probe.codec or ""
                    last_audio_codec = audio_codec
                    probe_fail_streak = 0
                else:
                    probe_fail_streak += 1
                    probe_error = _truncate(_redact(probe.error), 200)
                    should_log_probe = (
                        probe_fail_streak <= 3
                        or probe_error != last_probe_error
                        or attempt - last_probe_log_attempt >= 5
                    )
                    if should_log_probe:
                        LOGGER.warning(
                            "could not probe RTSP audio (%s); falling back to AAC audio transcode",
                            probe_error,
                        )
                        last_probe_error = probe_error
                        last_probe_log_attempt = attempt
                    else:
                        LOGGER.debug("could not probe RTSP audio (%s)", probe_error)
                action = choose_audio_action(
                    mode,
                    probe,
                    force_action=force_audio_action,
                )
            elif mode == "auto":
                audio_codec = last_audio_codec
                action = choose_audio_action(mode, None, force_action=force_audio_action)
            else:
                action = choose_audio_action(mode, None)

            if stop.is_set():
                break

            try:
                cmd = build_recorder_command(settings, audio_action=action)
            except Exception as exc:
                LOGGER.exception("could not build the recorder command")
                failure = FailureInfo(_truncate(_redact(f"could not build recorder command: {exc}")), "config")
                failure_streak = min(failure_streak + 1, 100)
                delay = reconnect_delay(failure_streak)
                failure_at_ms = now_ms()
                status.update(
                    ffmpeg_pid=0,
                    recording=False,
                    last_error=failure.reason,
                    last_error_at_ms=failure_at_ms,
                    consecutive_failures=failure_streak,
                    next_retry_at_ms=failure_at_ms + int(delay * 1000),
                )
                stop.wait(delay)
                continue

            # -- start FFmpeg -------------------------------------------
            status.update(
                ffmpeg_pid=0,
                recording=False,
                audio_codec=audio_codec,
                audio_action=action,
                next_retry_at_ms=0,
            )
            attempt_started_ms = now_ms()
            attempt_started_mono = time.monotonic()
            popen_kwargs: dict[str, Any] = {}
            if os.name == "nt":
                # Own process group so CTRL_BREAK_EVENT can be delivered to
                # FFmpeg alone for a graceful stop (see _terminate_process).
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                    **popen_kwargs,
                )
            except OSError as exc:
                failure = FailureInfo(_truncate(_redact(f"could not start ffmpeg: {exc}")), "spawn")
                failure_streak = min(failure_streak + 1, 100)
                delay = reconnect_delay(failure_streak)
                failure_at_ms = now_ms()
                status.update(
                    ffmpeg_pid=0,
                    recording=False,
                    last_error=failure.reason,
                    last_error_at_ms=failure_at_ms,
                    consecutive_failures=failure_streak,
                    next_retry_at_ms=failure_at_ms + int(delay * 1000),
                )
                if failure_streak <= 3 or failure.reason != last_logged_reason:
                    LOGGER.error("%s; reconnecting in %.0fs", failure.reason, delay)
                    last_logged_reason = failure.reason
                    last_logged_attempt = attempt
                stop.wait(delay)
                continue

            active_proc = proc
            tail: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
            reader = threading.Thread(
                target=_pump_stderr,
                args=(proc.stderr, tail),
                name="ffmpeg-stderr",
                daemon=True,
            )
            reader.start()
            status.update(ffmpeg_pid=proc.pid, recording=False, next_retry_at_ms=0)

            current_path: Path | None = None
            current_mtime_ms = 0
            current_size = 0
            current_started_ms = 0
            last_activity_mono = attempt_started_mono
            last_scan_mono = 0.0
            stall_reason = ""
            healthy_reported = False
            attempt_wrote_data = False

            # -- monitor FFmpeg + segment file --------------------------
            try:
                while proc.poll() is None and not stop.is_set():
                    mono = time.monotonic()
                    if mono - last_scan_mono >= SEGMENT_SCAN_INTERVAL_SECONDS:
                        last_scan_mono = mono
                        try:
                            recent = _recent_segment_stats(
                                settings,
                                since_ms=attempt_started_ms - 250,
                            )
                        except OSError:
                            recent = []
                        if recent:
                            path, mtime_ms, size = max(
                                recent,
                                key=lambda item: (item[1], item[0].name),
                            )
                            if path != current_path or mtime_ms != current_mtime_ms or size != current_size:
                                if path != current_path:
                                    current_path = path
                                    current_started_ms = segment_start_ms_from_name(path) or mtime_ms
                                current_mtime_ms = mtime_ms
                                current_size = size
                                last_activity_mono = mono
                                updates: dict[str, Any] = {
                                    "last_segment_path": str(path),
                                    "last_segment_started_at_ms": current_started_ms,
                                    "current_segment_bytes": size,
                                    "last_write_at_ms": mtime_ms,
                                    "last_segment_end_ms": mtime_ms,
                                }
                                if size > 0:
                                    attempt_wrote_data = True
                                    updates["recording"] = True
                                    # Media is flowing again; the reconnect
                                    # streak is over from the status reader's
                                    # point of view.  The internal backoff
                                    # streak is only cleared after
                                    # HEALTHY_RUN_SECONDS of stable writes, so
                                    # a flapping camera still backs off.
                                    updates["consecutive_failures"] = 0
                                status.update(**updates)

                    # Once media has been written for HEALTHY_RUN_SECONDS the
                    # reconnect streak is over for backoff purposes too; the
                    # status file already reports consecutive_failures=0.
                    if not healthy_reported and current_size > 0 and (mono - attempt_started_mono) >= HEALTHY_RUN_SECONDS:
                        healthy_reported = True
                        if failure_streak:
                            failure_streak = 0

                    grace = stall_timeout if current_path is not None else STARTUP_GRACE_SECONDS
                    idle = mono - last_activity_mono
                    if idle > grace:
                        if current_path is not None:
                            stall_reason = f"no recording data written for {int(idle)}s"
                        else:
                            stall_reason = f"recording did not start within {int(idle)}s"
                        LOGGER.warning("ffmpeg %s; restarting capture", stall_reason)
                        _terminate_process(proc, graceful_seconds=STALL_STOP_SECONDS)
                        break
                    time.sleep(POLL_INTERVAL_SECONDS)
            finally:
                reader.join(timeout=2.0)

            stop_requested = stop.is_set()
            if proc.poll() is None:
                _terminate_process(
                    proc,
                    graceful_seconds=GRACEFUL_STOP_SECONDS if stop_requested else STALL_STOP_SECONDS,
                )
            else:
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            reader.join(timeout=2.0)
            attempt_duration = time.monotonic() - attempt_started_mono

            # Final scan after FFmpeg exited: the last write may have happened
            # between the previous scan and process exit.
            try:
                recent = _recent_segment_stats(settings, since_ms=attempt_started_ms - 250)
            except OSError:
                recent = []
            if recent:
                path, mtime_ms, size = max(recent, key=lambda item: (item[1], item[0].name))
                if path != current_path or mtime_ms != current_mtime_ms or size != current_size:
                    if path != current_path:
                        current_path = path
                        current_started_ms = segment_start_ms_from_name(path) or current_started_ms or mtime_ms
                    current_mtime_ms = mtime_ms
                    current_size = size
                    if size > 0:
                        attempt_wrote_data = True
                    status.update(
                        last_segment_path=str(path),
                        last_segment_started_at_ms=current_started_ms,
                        current_segment_bytes=size,
                        last_write_at_ms=mtime_ms,
                        last_segment_end_ms=mtime_ms,
                    )

            active_proc = None

            # A 0-byte file means FFmpeg failed before writing the MP4 header.
            # Remove it so it cannot pile up or confuse the indexer; nonzero
            # partial files are kept (abrupt-kill evidence / possible recovery).
            try:
                _cleanup_zero_byte_segments(settings, since_ms=attempt_started_ms - 250)
            except OSError:
                pass

            # If the file the status points at was an empty placeholder (now
            # removed), fall back to the newest real recording, or clear the
            # segment fields when nothing usable exists yet.  This keeps
            # last_segment_path/current_segment_bytes truthful for the health
            # endpoint after a failed attempt.
            if current_path is not None:
                current_stat = None
                try:
                    current_stat = current_path.stat()
                except OSError:
                    current_stat = None
                if current_stat is None or current_stat.st_size == 0:
                    fallback: Path | None = None
                    try:
                        fallback = latest_segment_file(settings)
                    except OSError:
                        fallback = None
                    if fallback is not None and fallback != current_path:
                        try:
                            fallback_stat = fallback.stat()
                        except OSError:
                            fallback_stat = None
                        if fallback_stat is not None:
                            current_path = fallback
                            current_mtime_ms = int(fallback_stat.st_mtime * 1000)
                            current_size = int(fallback_stat.st_size)
                            current_started_ms = segment_start_ms_from_name(fallback) or current_mtime_ms
                            status.update(
                                last_segment_path=str(fallback),
                                last_segment_started_at_ms=current_started_ms,
                                current_segment_bytes=current_size,
                                last_write_at_ms=current_mtime_ms,
                                last_segment_end_ms=current_mtime_ms,
                            )
                        else:
                            fallback = None
                    if fallback is None:
                        current_path = None
                        current_mtime_ms = 0
                        current_size = 0
                        current_started_ms = 0
                        status.update(
                            last_segment_path="",
                            last_segment_started_at_ms=0,
                            current_segment_bytes=0,
                            last_write_at_ms=0,
                            last_segment_end_ms=0,
                        )

            wrote_data = attempt_wrote_data
            attempt_healthy = wrote_data and attempt_duration >= HEALTHY_RUN_SECONDS

            if stop_requested:
                status.update(ffmpeg_pid=0, recording=False, next_retry_at_ms=0)
                break

            # -- classify failure & back off ----------------------------
            failure = classify_ffmpeg_failure(
                "\n".join(tail),
                proc.returncode,
                stall_reason=stall_reason,
            )
            if attempt_healthy:
                failure_streak = 1
                if force_audio_action is not None and action == force_audio_action:
                    force_audio_action = None
            else:
                failure_streak = min(failure_streak + 1, 100)

            if mode == "auto" and action == "copy" and failure.audio_incompatible:
                force_audio_action = "aac"
                LOGGER.warning(
                    "audio stream copy was rejected by the MP4 muxer; retrying with AAC audio transcode"
                )

            delay = reconnect_delay(failure_streak)
            failure_at_ms = now_ms()
            status.update(
                ffmpeg_pid=0,
                recording=False,
                last_error=_truncate(failure.reason),
                last_error_at_ms=failure_at_ms,
                consecutive_failures=failure_streak,
                next_retry_at_ms=failure_at_ms + int(delay * 1000),
            )

            should_log = (
                failure_streak <= 3
                or failure.reason != last_logged_reason
                or attempt - last_logged_attempt >= 5
            )
            log_args = (
                proc.returncode,
                attempt,
                failure_streak,
                failure.reason,
                delay,
            )
            if should_log:
                LOGGER.warning(
                    "ffmpeg recorder exited (code=%s, attempt=%s, consecutive_failures=%s): %s; reconnecting in %.0fs",
                    *log_args,
                )
                last_logged_reason = failure.reason
                last_logged_attempt = attempt
            else:
                LOGGER.debug(
                    "ffmpeg recorder exited (code=%s, attempt=%s, consecutive_failures=%s): %s; reconnecting in %.0fs",
                    *log_args,
                )
            stop.wait(delay)

    except Exception:
        LOGGER.exception("recorder loop crashed")
        raise
    finally:
        stop.set()
        ticker_stop.set()
        if active_proc is not None and active_proc.poll() is None:
            _terminate_process(active_proc, graceful_seconds=GRACEFUL_STOP_SECONDS)
        try:
            status.mark_offline()
        except Exception:  # pragma: no cover - defensive
            LOGGER.exception("could not write final recorder status")
        LOGGER.info("recorder stopped")
