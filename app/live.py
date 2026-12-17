"""Live RTSP -> HLS preview for the browser.

The archive player deliberately serves recorded files.  The main page also
shows the camera live by default; browsers cannot open RTSP directly, so this
module runs one short-lived FFmpeg process that converts the configured live
source (normally the camera substream) into an HLS fMP4 stream.

Design constraints:

* one live session at a time, shared by all viewers;
* started on demand (``ensure()``) and stopped after an idle period so an
  unopened page does not keep transcoding on the NAS;
* FFmpeg exits / camera drops are reported through the API and recovered by
  the next ``ensure()`` call (the frontend retries);
* logs and API payloads never contain the RTSP URL or credentials.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .media import MediaError
from .utils import now_ms

LOGGER = logging.getLogger(__name__)

LIVE_PLAYLIST_NAME = "index.m3u8"
LIVE_INIT_NAME = "init.mp4"


class LiveUnavailableError(MediaError):
    """Live preview is not configured (no LIVE_RTSP_URL / RTSP_URL)."""


class LiveTimeoutError(MediaError):
    """The live FFmpeg did not produce a playable playlist in time."""

    def __init__(self, message: str = "", *, timeout_seconds: int | None = None):
        super().__init__(message)
        self.timeout_seconds = timeout_seconds


class LiveStartError(MediaError):
    """The live FFmpeg process could not be started."""


@dataclass
class LiveSession:
    session_id: str
    directory: Path
    playlist_path: Path
    process: subprocess.Popen
    log_path: Path
    transcode: bool
    started_at: float
    last_access: float
    started_at_ms: int


def build_live_command(settings: Settings, output_dir: Path) -> list[str]:
    """Build the FFmpeg command for the live HLS preview.

    The source is scaled down to at most ``TRANSCODE_HEIGHT`` high (and at most
    1280 wide) so a 4K main stream does not accidentally become a 4K transcode
    if the operator did not configure the substream.  ``LIVE_TRANSCODE=false``
    keeps the source codecs for browsers/displays that support them.
    """
    if not settings.live_rtsp_url:
        raise LiveUnavailableError(
            "实时预览未配置：请设置 LIVE_RTSP_URL（建议使用摄像头子码流，如 .../stream2）"
        )

    seg_seconds = max(1, int(settings.live_segment_seconds))
    list_size = max(2, int(settings.live_list_size))
    height = max(144, int(settings.transcode_height))

    cmd: list[str] = [
        settings.ffmpeg_bin,
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "warning",
        "-y",
        "-rtsp_transport",
        "tcp",
        "-timeout",
        str(max(1_000_000, int(settings.rtsp_timeout_us))),
        "-i",
        settings.live_rtsp_url,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-sn",
        "-dn",
    ]

    if settings.live_transcode:
        # Cap the output instead of always scaling to 720p: with a 640x360
        # substream this stays 640x360, avoiding an unnecessary upscale.
        scale_filter = (
            f"scale='min(1280,iw)':'min({height},ih)':force_original_aspect_ratio=decrease"
        )
        cmd += [
            "-c:v",
            "libx264",
            "-preset",
            settings.transcode_preset,
            "-tune",
            "zerolatency",
            "-crf",
            str(settings.transcode_crf),
            "-pix_fmt",
            "yuv420p",
            "-vf",
            scale_filter,
            "-force_key_frames",
            f"expr:gte(t,n_forced*{seg_seconds})",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
        ]
    else:
        cmd += ["-c", "copy"]

    cmd += [
        "-f",
        "hls",
        "-hls_time",
        str(seg_seconds),
        "-hls_segment_type",
        "fmp4",
        "-hls_list_size",
        str(list_size),
        "-hls_flags",
        "delete_segments+independent_segments",
        "-hls_fmp4_init_filename",
        LIVE_INIT_NAME,
        "-hls_segment_filename",
        str(Path(output_dir) / "seg-%06d.m4s"),
        str(Path(output_dir) / LIVE_PLAYLIST_NAME),
    ]
    return cmd


def _tail_text(path: Path, limit: int = 1200) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    text = raw[-limit:].decode("utf-8", errors="replace").strip()
    return text


class LiveHlsManager:
    """Single on-demand live HLS producer with idle shutdown."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._session: LiveSession | None = None
        self._monitor: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._wanted = False
        self._error = ""

    # ---- lifecycle -----------------------------------------------------

    def start(self) -> None:
        if self._monitor is not None and self._monitor.is_alive():
            return
        self._stop_event.clear()
        self._monitor = threading.Thread(
            target=self._monitor_loop,
            name="live-hls-monitor",
            daemon=True,
        )
        self._monitor.start()

    def cleanup_startup(self) -> None:
        # HlsManager.cleanup_startup() also wipes hls_dir children; this is
        # idempotent and also covers standalone use of this manager.
        shutil.rmtree(self.settings.live_dir, ignore_errors=True)

    def close_all(self) -> None:
        self._stop_event.set()
        self._wanted = False
        monitor = self._monitor
        if monitor is not None and monitor.is_alive():
            monitor.join(timeout=3)
        with self._lock:
            self._stop_locked()

    def stop(self) -> None:
        self._wanted = False
        with self._lock:
            self._stop_locked()

    # ---- public API ----------------------------------------------------

    def ensure(self) -> dict:
        """Ensure a live HLS process is running and ready, then return status."""
        if not self.settings.live_rtsp_url:
            raise LiveUnavailableError(
                "实时预览未配置：请设置 LIVE_RTSP_URL（建议使用摄像头子码流，如 .../stream2）"
            )

        with self._start_lock:
            self._wanted = True
            with self._lock:
                session = self._session
                if session is not None and session.process.poll() is None:
                    session.last_access = time.monotonic()
                    return self._status_locked()
                self._stop_locked()
                self._error = ""
                session = self._spawn_locked()

            if not self._wait_ready(session):
                with self._lock:
                    if self._session is session:
                        self._stop_locked()
                error = self._error
                raise LiveTimeoutError(
                    f"实时预览启动超时：{error}" if error else "实时预览启动超时",
                    timeout_seconds=self.settings.live_start_timeout_seconds,
                )

            with self._lock:
                if self._session is session:
                    session.last_access = time.monotonic()
                return self._status_locked()

    def status(self) -> dict:
        with self._lock:
            return self._status_locked()

    def resolve_file(self, session_id: str, filename: str) -> Path | None:
        with self._lock:
            session = self._session
            if session is None or session.session_id != session_id:
                return None
            if session.process.poll() is not None:
                return None
            if not filename or Path(filename).name != filename:
                return None
            candidate = session.directory / filename
            try:
                candidate.resolve().relative_to(session.directory.resolve())
            except ValueError:
                return None
            if not candidate.is_file():
                return None
            session.last_access = time.monotonic()
            return candidate

    # ---- internals -----------------------------------------------------

    def _status_locked(self) -> dict:
        session = self._session
        active = bool(session is not None and session.process.poll() is None)
        available = bool(self.settings.live_rtsp_url)
        if not available and not self._error:
            error = "实时预览未配置：请设置 LIVE_RTSP_URL（建议使用摄像头子码流）"
        else:
            error = self._error
        if active and session is not None:
            return {
                "available": available,
                "active": True,
                "session_id": session.session_id,
                "playlist_url": f"/live/{session.session_id}/{LIVE_PLAYLIST_NAME}",
                "transcode": session.transcode,
                "started_at_ms": session.started_at_ms,
                "last_error": error,
            }
        return {
            "available": available,
            "active": False,
            "session_id": None,
            "playlist_url": None,
            "transcode": self.settings.live_transcode,
            "started_at_ms": 0,
            "last_error": error,
        }

    def _spawn_locked(self) -> LiveSession:
        session_id = uuid.uuid4().hex
        directory = self.settings.live_dir / session_id
        playlist_path = directory / LIVE_PLAYLIST_NAME
        log_path = directory / "ffmpeg.log"

        try:
            directory.mkdir(parents=True, exist_ok=True)
            cmd = build_live_command(self.settings, directory)
            log_handle = open(log_path, "wb")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log_handle,
                    text=True,
                    cwd=str(directory),
                )
            finally:
                log_handle.close()
        except LiveUnavailableError:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        except OSError as exc:
            shutil.rmtree(directory, ignore_errors=True)
            self._error = f"无法启动实时 FFmpeg：{exc}"
            raise LiveStartError(self._error) from exc

        session = LiveSession(
            session_id=session_id,
            directory=directory,
            playlist_path=playlist_path,
            process=proc,
            log_path=log_path,
            transcode=bool(self.settings.live_transcode),
            started_at=time.monotonic(),
            last_access=time.monotonic(),
            started_at_ms=now_ms(),
        )
        self._session = session
        self._error = ""
        LOGGER.info(
            "live preview started session=%s transcode=%s source_configured=%s",
            session_id,
            session.transcode,
            bool(self.settings.live_rtsp_url),
        )
        return session

    def _wait_ready(self, session: LiveSession) -> bool:
        deadline = time.monotonic() + max(3, int(self.settings.live_start_timeout_seconds))
        while time.monotonic() < deadline:
            if session.process.poll() is not None:
                self._error = "实时 FFmpeg 已退出" + (
                    f"：{_tail_text(session.log_path)}" if _tail_text(session.log_path) else ""
                )
                return False
            if session.playlist_path.is_file():
                try:
                    content = session.playlist_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    content = ""
                if "#EXTINF" in content:
                    segments = [
                        p
                        for p in session.directory.glob("seg-*.m4s")
                        if p.is_file() and p.stat().st_size > 0
                    ]
                    if segments:
                        return True
            time.sleep(0.2)

        self._error = (
            "实时 FFmpeg 在 "
            f"{self.settings.live_start_timeout_seconds}s 内未生成可播放分片"
        )
        return False

    def _stop_locked(self) -> None:
        session = self._session
        self._session = None
        if session is None:
            return
        if session.process.poll() is None:
            try:
                session.process.terminate()
                session.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    session.process.kill()
                    session.process.wait(timeout=2)
                except Exception:  # noqa: BLE001 - best effort shutdown
                    pass
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(session.directory, ignore_errors=True)

    def _monitor_loop(self) -> None:
        while not self._stop_event.wait(1.0):
            with self._lock:
                session = self._session
                if session is None:
                    continue
                rc = session.process.poll()
                if rc is not None:
                    if not self._error:
                        detail = _tail_text(session.log_path)
                        self._error = "实时预览已中断" + (f"：{detail}" if detail else "")
                    self._stop_locked()
                    continue
                idle = time.monotonic() - session.last_access
                if self._wanted and idle > max(5, int(self.settings.live_idle_seconds)):
                    LOGGER.info(
                        "live preview idle for %ss; stopping session=%s",
                        round(idle, 1),
                        session.session_id,
                    )
                    self._wanted = False
                    self._stop_locked()
