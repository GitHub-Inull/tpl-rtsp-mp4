from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

from .config import Settings, ensure_directories
from .utils import redact_rtsp_url

LOGGER = logging.getLogger(__name__)


def build_recorder_command(settings: Settings) -> list[str]:
    if not settings.rtsp_url:
        raise RuntimeError("RTSP_URL is required for the recorder")
    pattern = settings.record_camera_dir / "%Y%m%d" / "%Y%m%dT%H%M%SZ.mp4"
    cmd = [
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
        "-map",
        "0:a:0?",
        "-c",
        "copy",
        "-f",
        "segment",
        "-segment_time",
        str(settings.segment_seconds),
        "-reset_timestamps",
        "1",
        "-strftime",
        "1",
        "-strftime_mkdir",
        "1",
        "-segment_format",
        "mp4",
        "-y",
        pattern.as_posix(),
    ]
    if settings.segment_at_clocktime:
        cmd.insert(-1, "-segment_atclocktime")
        cmd.insert(-1, "1")
    return cmd


def ensure_segment_directories(settings: Settings, days: int = 3) -> None:
    """Create the date directories used by the next few UTC days.

    The segment muxer's strftime_mkdir option only creates the last directory
    component on some builds, so the parent date directory is managed here.
    """
    now = datetime.now(timezone.utc)
    for offset in range(max(1, days)):
        day = (now + timedelta(days=offset)).strftime("%Y%m%d")
        (settings.record_camera_dir / day).mkdir(parents=True, exist_ok=True)


def _pump_stderr(stream) -> None:
    try:
        for line in stream:
            text = redact_rtsp_url(line.rstrip())
            if text:
                LOGGER.warning("ffmpeg: %s", text)
    except Exception:
        pass


def run_recorder(settings: Settings) -> None:
    ensure_directories(settings)
    if not settings.rtsp_url:
        raise RuntimeError("RTSP_URL is required for the recorder")

    stop = threading.Event()

    def handle_signal(signum, frame):  # noqa: ARG001
        LOGGER.info("recorder received signal %s, stopping", signum)
        stop.set()

    try:
        signal.signal(signal.SIGTERM, handle_signal)
        signal.signal(signal.SIGINT, handle_signal)
    except ValueError:
        # Not in the main thread (for example while running from tests).
        pass

    env = os.environ.copy()
    env["TZ"] = "UTC"
    retry_delay = 5.0

    ensure_segment_directories(settings)

    def directory_loop() -> None:
        while not stop.is_set():
            try:
                ensure_segment_directories(settings)
            except Exception:
                LOGGER.exception("could not create date directories for recording")
            stop.wait(300)

    threading.Thread(
        target=directory_loop,
        name="recording-date-directories",
        daemon=True,
    ).start()

    LOGGER.info(
        "starting RTSP recorder for camera=%s segment=%ss url=%s",
        settings.camera_id,
        settings.segment_seconds,
        redact_rtsp_url(settings.rtsp_url),
    )

    while not stop.is_set():
        cmd = build_recorder_command(settings)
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
            )
        except OSError as exc:
            LOGGER.error("could not start ffmpeg: %s", exc)
            stop.wait(retry_delay)
            continue

        reader = threading.Thread(
            target=_pump_stderr,
            args=(proc.stderr,),
            name="ffmpeg-stderr",
            daemon=True,
        )
        reader.start()

        while proc.poll() is None and not stop.is_set():
            time.sleep(0.25)

        if stop.is_set() and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                LOGGER.warning("ffmpeg did not stop gracefully, killing")
                proc.kill()
                proc.wait()
        else:
            proc.wait()

        reader.join(timeout=1)
        if stop.is_set():
            break

        LOGGER.warning("ffmpeg recorder exited with code %s; reconnecting in %.0fs", proc.returncode, retry_delay)
        stop.wait(retry_delay)

    LOGGER.info("recorder stopped")
