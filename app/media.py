from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import Settings
from .db import Database
from .utils import ffconcat_text, now_ms

LOGGER = logging.getLogger(__name__)


class MediaError(RuntimeError):
    pass


class RangeUnavailableError(MediaError):
    pass


class HlsBusyError(MediaError):
    pass


def _keyframes(segment: dict) -> list[int]:
    try:
        values = json.loads(segment.get("keyframes_ms") or "[]")
        if isinstance(values, list):
            return sorted({max(0, int(v)) for v in values})
    except Exception:
        pass
    return []


def resolve_range(
    db: Database,
    camera_id: str,
    start_ms: int,
    end_ms: int,
    tolerance_ms: int = 3000,
) -> list[dict]:
    if end_ms <= start_ms:
        raise MediaError("end must be after start")
    segments = db.segments_overlapping(camera_id, start_ms, end_ms)
    if not segments:
        raise RangeUnavailableError("no recordings cover the requested range")

    if start_ms < segments[0]["start_ms"] - tolerance_ms:
        raise RangeUnavailableError("recording starts after the requested start")
    if end_ms > segments[-1]["end_ms"] + tolerance_ms:
        raise RangeUnavailableError("recording ends before the requested end")

    for prev, nxt in zip(segments, segments[1:]):
        if nxt["start_ms"] - prev["end_ms"] > tolerance_ms:
            raise RangeUnavailableError(
                f"gap between recording segments at {prev['end_ms']} and {nxt['start_ms']}"
            )
    return segments


def choose_preroll(segments: list[dict], start_ms: int) -> int:
    first = segments[0]
    target = int(start_ms) - int(first["start_ms"])
    if target < 0:
        target = 0
    candidates = [k for k in _keyframes(first) if k <= target]
    if not candidates:
        return int(first["start_ms"])
    return int(first["start_ms"]) + max(candidates)


def _write_concat_file(paths: list[Path], target: Path) -> None:
    target.write_text(ffconcat_text(paths), encoding="utf-8")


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


def _tail_text(path: Path, limit: int = 4000) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return data[-limit:]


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
) -> tuple[int, int]:
    """Create an MP4 clip. Returns (actual_start_ms, actual_end_ms).

    Stream-copy clips begin at the preceding keyframe. Exact clips are
    transcoded to H.264/AAC and start/end at the requested timestamps.
    """
    if end_ms <= start_ms:
        raise MediaError("end must be after start")
    segments = resolve_range(db, camera_id, start_ms, end_ms)
    if exact:
        effective_start_ms = int(start_ms)
    else:
        effective_start_ms = choose_preroll(segments, start_ms)

    # The prerelease start is inside the first selected segment.
    first = segments[0]
    offset_ms = max(0, effective_start_ms - int(first["start_ms"]))
    duration_ms = max(1, int(end_ms) - effective_start_ms)

    work_dir = settings.cache_dir / "clips" / uuid.uuid4().hex
    work_dir.mkdir(parents=True, exist_ok=True)
    concat_path = work_dir / "concat.txt"
    _write_concat_file([Path(s["path"]) for s in segments], concat_path)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)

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
        "-ss",
        f"{offset_ms / 1000.0:.3f}",
        "-i",
        str(concat_path),
        "-t",
        f"{duration_ms / 1000.0:.3f}",
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-sn",
        "-dn",
    ]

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
        # Do not combine -avoid_negative_ts with a concat input seek here: on
        # the tested ffmpeg builds it can leave audio starting at zero while
        # video starts at the pre-roll offset, inflating the output duration.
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

    log_handle = open(log_path, "ab")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=log_handle,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        assert proc.stdout is not None
        last_update = 0.0
        for raw_line in proc.stdout:
            line = raw_line.strip()
            seconds = _progress_fraction_from_line(line)
            if seconds is not None and progress_cb:
                fraction = min(1.0, max(0.0, seconds / (duration_ms / 1000.0)))
                now = time.monotonic()
                if now - last_update >= 0.5:
                    progress_cb(fraction)
                    last_update = now
        return_code = proc.wait()
    finally:
        log_handle.close()

    if return_code != 0:
        error = _tail_text(log_path) or f"ffmpeg exited with code {return_code}"
        raise MediaError(error)

    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise MediaError("ffmpeg did not produce an output file")

    # The concat file is not needed once ffmpeg has completed. The log is kept.
    shutil.rmtree(work_dir, ignore_errors=True)
    return int(effective_start_ms), int(end_ms)


def extract_thumbnail(
    settings: Settings,
    input_path: Path,
    offset_ms: int,
    output_path: Path,
    width: int = 640,
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        settings.ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{max(0, offset_ms) / 1000.0:.3f}",
        "-i",
        str(input_path),
        "-frames:v",
        "1",
        "-vf",
        f"scale={int(width)}:-2",
        "-q:v",
        "3",
        str(output_path),
    ]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if result.returncode != 0:
        raise MediaError(result.stderr.strip() or "thumbnail extraction failed")
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise MediaError("thumbnail extraction produced no file")


def extract_thumbnail_from_segment(
    settings: Settings,
    db: Database,
    camera_id: str,
    at_ms: int,
    output_path: Path,
    width: int = 640,
) -> None:
    segments = db.segments_overlapping(camera_id, at_ms, at_ms + 1)
    if not segments:
        raise RangeUnavailableError("recording is not available for thumbnail")
    segment = segments[0]
    offset_ms = max(0, int(at_ms) - int(segment["start_ms"]))
    extract_thumbnail(settings, Path(segment["path"]), offset_ms, output_path, width=width)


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
    _lock: threading.Lock = field(default_factory=threading.Lock)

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
        transcode: bool = False,
    ) -> HlsSession:
        if end_ms <= start_ms:
            raise MediaError("end must be after start")
        transcode = bool(transcode or self.settings.playback_transcode)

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
            segments = resolve_range(self.db, camera_id, start_ms, end_ms)
            if transcode:
                effective_start_ms = int(start_ms)
            else:
                effective_start_ms = choose_preroll(segments, start_ms)

            first = segments[0]
            offset_ms = max(0, effective_start_ms - int(first["start_ms"]))
            tail_ms = max(2000, self.settings.hls_segment_seconds * 1000)
            duration_ms = max(1, int(end_ms) - effective_start_ms + tail_ms)

            session_dir.mkdir(parents=True, exist_ok=True)
            _write_concat_file([Path(s["path"]) for s in segments], concat_path)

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
                "-ss",
                f"{offset_ms / 1000.0:.3f}",
                "-i",
                str(concat_path),
                "-t",
                f"{duration_ms / 1000.0:.3f}",
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-sn",
                "-dn",
            ]
            if transcode:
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
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=log_handle,
                    text=True,
                    cwd=str(session_dir),
                )
            finally:
                log_handle.close()

            deadline = time.monotonic() + (120.0 if transcode else 35.0)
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
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                error = _tail_text(log_path)
                raise MediaError(error or "HLS generation did not produce segments")

            now = time.monotonic()
            session = HlsSession(
                session_id=session_id,
                directory=session_dir,
                playlist_path=playlist_path,
                process=proc,
                start_position_ms=int(start_ms) - effective_start_ms,
                end_position_ms=int(end_ms) - effective_start_ms,
                media_start_ms=effective_start_ms,
                media_end_ms=int(end_ms),
                transcode=transcode,
                log_path=log_path,
                created_at=now,
                last_access=now,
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
        }


def update_export_progress(db: Database, job_id: str, fraction: float) -> None:
    db.update_export_job(job_id, {"progress": round(min(1.0, max(0.0, fraction)), 4)})


def now_iso() -> str:
    from .utils import iso_utc

    return iso_utc(now_ms())
