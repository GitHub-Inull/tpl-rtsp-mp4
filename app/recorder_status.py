"""Recorder runtime status shared with the web/health side.

The recorder process atomically writes ``<data_dir>/status/recorder.json`` at
least every few seconds.  The web process (possibly in another container that
shares ``/data``) reads that file to answer questions such as "is the recorder
alive", "is FFmpeg currently writing" and "what was the last failure".

Design constraints:

* the file must always be complete JSON (atomic temp file + ``os.replace``);
* writing status must never take the recorder down (a full disk or a missing
  directory is reported in the log, not raised to the recording loop);
* the payload contains no RTSP credentials;
* ``updated_at_ms`` proves the recorder process is alive; ``last_write_at_ms``
  is the media evidence (mtime of the current/last segment file).  They are
  deliberately separate so a reconnect/backoff window is distinguishable from
  a running recorder that stopped receiving media.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .utils import now_ms

LOGGER = logging.getLogger(__name__)

STATUS_DIR_NAME = "status"
STATUS_FILE_NAME = "recorder.json"

#: The recorder refreshes the file every 2 seconds (contract: at least 5s).
STATUS_WRITE_INTERVAL_SECONDS = 2.0
#: A status file older than this is considered stale even if online=true.
#: Kept in sync with the recorder; the web side may use a different threshold.
DEFAULT_STATUS_STALE_MS = 15_000
#: "recording" is only true while a segment file has been written recently.
DEFAULT_RECORDING_STALE_MS = 15_000

#: Fields promised by docs/audit-fix-contract.md §2.3.  Extra fields are additive.
REQUIRED_STATUS_FIELDS = (
    "camera_id",
    "recorder_pid",
    "online",
    "recording",
    "ffmpeg_pid",
    "updated_at_ms",
    "last_write_at_ms",
    "last_segment_path",
    "last_segment_started_at_ms",
    "last_error",
    "last_error_at_ms",
)


def recorder_status_path(settings: Any) -> Path:
    """Return the status file path for ``settings``.

    Prefers the backend-provided ``settings.recorder_status_path`` property and
    falls back to ``settings.data_dir / "status" / "recorder.json"`` so the
    recorder also works with a Settings object from an older checkout.
    """
    explicit = getattr(settings, "recorder_status_path", None)
    if explicit is not None:
        return Path(explicit)
    data_dir = getattr(settings, "data_dir", None)
    if data_dir is None:
        raise AttributeError("settings has no data_dir / recorder_status_path")
    return Path(data_dir) / STATUS_DIR_NAME / STATUS_FILE_NAME


def write_status_atomic(path: Path | str, payload: dict[str, Any]) -> None:
    """Atomically replace ``path`` with ``payload`` encoded as JSON.

    Writes a temporary file in the same directory, flushes and fsyncs it, then
    uses ``os.replace`` so readers never observe a partially written file.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        # On Windows a reader that currently has the file open can briefly
        # block the rename; retry a few times before giving up (the next status
        # tick writes again anyway).
        for attempt in range(3):
            try:
                os.replace(tmp_name, target)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.02)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    # Best effort: make the rename durable on POSIX filesystems.  Windows does
    # not support opening a directory, so this is skipped there.
    if os.name == "posix":
        try:
            dir_fd = os.open(str(target.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass


def read_status_file(path: Path | str) -> dict[str, Any] | None:
    """Read a status JSON file; return ``None`` when missing or unreadable."""
    try:
        raw = Path(path).read_text(encoding="utf-8")
        payload = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def read_recorder_status(settings: Any) -> dict[str, Any] | None:
    """Read the recorder status file for ``settings`` (``None`` when absent)."""
    try:
        path = recorder_status_path(settings)
    except AttributeError:
        return None
    return read_status_file(path)


def _coerce_ms(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def status_age_ms(payload: dict[str, Any] | None, now_ms_value: int | None = None) -> int | None:
    """Age of the status file in milliseconds, or ``None`` if not determinable."""
    if not isinstance(payload, dict):
        return None
    updated = _coerce_ms(payload.get("updated_at_ms"))
    if updated is None or updated <= 0:
        return None
    now = now_ms() if now_ms_value is None else int(now_ms_value)
    return now - updated


def status_is_fresh(
    payload: dict[str, Any] | None,
    now_ms: int | None = None,
    stale_ms: int = DEFAULT_STATUS_STALE_MS,
) -> bool:
    """True when the recorder refreshed the status file within ``stale_ms``."""
    age = status_age_ms(payload, now_ms)
    if age is None:
        return False
    # A small amount of negative age (clock skew / same-millisecond writes) is
    # acceptable; a wildly future timestamp is treated as invalid.
    return -max(1000, int(stale_ms)) <= age <= max(0, int(stale_ms))


def status_is_online(
    payload: dict[str, Any] | None,
    now_ms: int | None = None,
    stale_ms: int = DEFAULT_STATUS_STALE_MS,
) -> bool:
    """True when the recorder process reports itself alive and is fresh."""
    return (
        isinstance(payload, dict)
        and payload.get("online") is True
        and status_is_fresh(payload, now_ms=now_ms, stale_ms=stale_ms)
    )


def build_status_payload(camera_id: str, **overrides: Any) -> dict[str, Any]:
    """Return a complete status payload with sensible defaults."""
    now = now_ms()
    payload: dict[str, Any] = {
        "camera_id": camera_id,
        "online": True,
        "recording": False,
        "ffmpeg_pid": 0,
        "updated_at_ms": now,
        "last_write_at_ms": 0,
        "last_segment_path": "",
        "last_segment_started_at_ms": 0,
        "last_error": "",
        "last_error_at_ms": 0,
        "last_segment_end_ms": 0,
        "current_segment_bytes": 0,
        "consecutive_failures": 0,
        "next_retry_at_ms": 0,
        "audio_codec": "",
        "audio_action": "",
        "recorder_pid": os.getpid(),
    }
    payload.update(overrides)
    payload["updated_at_ms"] = now
    return payload


class RecorderStatusWriter:
    """Thread-safe holder that atomically writes the recorder status file.

    ``update()`` applies fields, refreshes ``updated_at_ms`` and writes.  The
    writer downgrades ``recording`` to ``False`` whenever the FFmpeg pid is gone
    or the last file write is older than ``recording_stale_ms``, so a crashed
    FFmpeg or a stalled capture cannot keep claiming to record.
    """

    def __init__(
        self,
        path: Path | str,
        camera_id: str,
        *,
        recording_stale_ms: int = DEFAULT_RECORDING_STALE_MS,
        recorder_pid: int | None = None,
    ):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._recording_stale_ms = max(1000, int(recording_stale_ms))
        self._last_error_log_monotonic = 0.0
        self.last_write_error: str | None = None
        self._state = build_status_payload(
            camera_id,
            recorder_pid=os.getpid() if recorder_pid is None else int(recorder_pid),
        )

    # -- state access -----------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def _recording_is_current(self, now: int) -> bool:
        state = self._state
        if not state.get("ffmpeg_pid"):
            return False
        last_write = _coerce_ms(state.get("last_write_at_ms")) or 0
        return last_write > 0 and (now - last_write) <= self._recording_stale_ms

    def update(self, **fields: Any) -> dict[str, Any]:
        """Merge ``fields`` into the status, enforce invariants and write it.

        The write happens under the same lock as the state update so two
        threads (monitor loop + status ticker) can never publish snapshots out
        of order.
        """
        with self._lock:
            self._state.update(fields)
            now = now_ms()
            self._state["updated_at_ms"] = now
            if self._state.get("recording") and not self._recording_is_current(now):
                self._state["recording"] = False
            last_write = _coerce_ms(self._state.get("last_write_at_ms")) or 0
            if not self._state.get("last_segment_end_ms") and last_write:
                self._state["last_segment_end_ms"] = last_write
            payload = dict(self._state)
            self._write(payload)
        return payload

    def touch(self) -> dict[str, Any]:
        """Refresh ``updated_at_ms`` and re-evaluate recording freshness."""
        return self.update()

    def mark_offline(self, **fields: Any) -> dict[str, Any]:
        """Record a graceful stop (online=false, not recording, no ffmpeg)."""
        values: dict[str, Any] = {
            "online": False,
            "recording": False,
            "ffmpeg_pid": 0,
            "next_retry_at_ms": 0,
        }
        values.update(fields)
        return self.update(**values)

    # -- writing ----------------------------------------------------------
    def _write(self, payload: dict[str, Any]) -> None:
        try:
            write_status_atomic(self.path, payload)
        except OSError as exc:  # never let telemetry kill the recorder
            self.last_write_error = str(exc)
            now_mono = time.monotonic()
            if now_mono - self._last_error_log_monotonic >= 60.0:
                self._last_error_log_monotonic = now_mono
                LOGGER.warning("could not write recorder status %s: %s", self.path, exc)
            return
        self.last_write_error = None
