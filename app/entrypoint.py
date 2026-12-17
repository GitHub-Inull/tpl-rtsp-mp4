from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


class RecorderSupervisor:
    """Supervise the recorder child process in single-container mode.

    If the recorder exits unexpectedly it is restarted after a short delay so a
    transient FFmpeg/RTSP failure does not leave the deployment without
    recording. If it keeps crashing (more than ``RECORDER_MAX_RESTARTS`` exits
    within ``RECORDER_RESTART_WINDOW_SECONDS``) the supervisor asks the web
    server to shut down and the container exits with a non-zero status, so the
    deployment cannot stay "healthy" while the recorder is dead.
    """

    def __init__(self, settings, on_fatal: Callable[[], None] | None = None):
        self.settings = settings
        self._on_fatal = on_fatal
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._child: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self.exit_code = 0
        self.restart_count = 0
        self._crash_times: list[float] = []

    # ---- lifecycle ----------------------------------------------------

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="recorder-supervisor", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            child = self._child
        if child is not None:
            self._terminate(child)
        if self._thread is not None:
            self._thread.join(timeout=10)
        with self._lock:
            child = self._child
        if child is not None:
            self._terminate(child)

    # ---- child management ---------------------------------------------

    def _restart_delay(self) -> float:
        seconds = self.settings.recorder_restart_delay_seconds
        return float(seconds) if seconds and seconds > 0 else 0.1

    def _spawn(self) -> subprocess.Popen:
        env = os.environ.copy()
        env["APP_ROLE"] = "recorder"
        return subprocess.Popen([sys.executable, "-m", "app.entrypoint"], env=env)

    @staticmethod
    def _terminate(child: subprocess.Popen) -> None:
        if child.poll() is not None:
            return
        try:
            child.terminate()
        except OSError:
            pass
        try:
            child.wait(timeout=20)
        except subprocess.TimeoutExpired:
            try:
                child.kill()
            except OSError:
                pass
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        except OSError:
            pass

    def _record_crash(self) -> bool:
        """Returns False when the restart budget is exhausted (fatal)."""
        now = time.monotonic()
        window = max(1, int(self.settings.recorder_restart_window_seconds))
        self._crash_times = [t for t in self._crash_times if now - t <= window]
        self._crash_times.append(now)
        self.restart_count += 1
        max_restarts = int(self.settings.recorder_max_restarts)
        if max_restarts > 0 and len(self._crash_times) > max_restarts:
            LOGGER.error(
                "recorder child exited %s times within %ss; giving up and stopping the container",
                len(self._crash_times),
                window,
            )
            self.exit_code = 1
            if self._on_fatal is not None:
                try:
                    self._on_fatal()
                except Exception:
                    LOGGER.exception("recorder supervisor fatal callback failed")
            return False
        return True

    def _run(self) -> None:
        delay = self._restart_delay()
        while not self._stop.is_set():
            try:
                child = self._spawn()
            except Exception as exc:
                LOGGER.error("could not start recorder child: %s", exc)
                if not self._record_crash():
                    return
                self._stop.wait(delay)
                continue
            with self._lock:
                self._child = child
            if self._stop.is_set():
                self._terminate(child)
                return
            LOGGER.info("recorder child started pid=%s", child.pid)
            while not self._stop.is_set() and child.poll() is None:
                self._stop.wait(0.25)
            if self._stop.is_set():
                # stop() is responsible for terminating the child.
                return
            return_code = child.wait()
            with self._lock:
                if self._child is child:
                    self._child = None
            LOGGER.error("recorder child exited unexpectedly (code=%s)", return_code)
            if not self._record_crash():
                return
            if self._stop.wait(delay):
                return


def main() -> None:
    from .config import ensure_directories, load_settings
    from .recorder import run_recorder

    settings = load_settings()
    _configure_logging(settings.log_level)

    if settings.role == "recorder":
        run_recorder(settings)
        return

    import uvicorn

    if settings.role == "web":
        uvicorn.run(
            "app.web:app",
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level.lower(),
        )
        return

    # role == "all": run the recorder in a supervised child process and the web
    # app in this process. This is convenient for a single-container deployment.
    ensure_directories(settings)
    server_holder: dict[str, Any] = {}

    def _on_fatal() -> None:
        server = server_holder.get("server")
        if server is not None:
            server.should_exit = True

    supervisor = RecorderSupervisor(settings, on_fatal=_on_fatal)
    server = uvicorn.Server(
        uvicorn.Config(
            "app.web:app",
            host=settings.host,
            port=settings.port,
            log_level=settings.log_level.lower(),
        )
    )
    server_holder["server"] = server
    supervisor.start()
    try:
        server.run()
    finally:
        supervisor.stop()
    if supervisor.exit_code:
        LOGGER.error(
            "recorder supervisor exhausted its restart budget; exiting with code %s",
            supervisor.exit_code,
        )
        raise SystemExit(supervisor.exit_code)


if __name__ == "__main__":
    main()
