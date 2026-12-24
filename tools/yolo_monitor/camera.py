"""Background single-connection RTSP frame source with native stderr isolation.

Only the service's capture loop owns this object.  HTTP handlers read the
latest frame kept by the service; a preview request never opens a connection.
Every native open/read/release/reconnect path is wrapped in the audited
fd-2 silence boundary; network sources never fall back to a capture without
explicit open/read timeouts.
"""

from __future__ import annotations

from typing import Any, Mapping

import numpy as np

from .config import ServiceSettings, resolve_source, redact_source
from .native import is_network_source, silenced_native_stderr


class OpenCvFrameSource:
    """One OpenCV ``VideoCapture`` for the configured camera2 substream."""

    def __init__(
        self,
        source: str,
        *,
        read_timeout_ms: int = 5000,
        backend: Any = None,
    ) -> None:
        self.source = source
        self.read_timeout_ms = int(read_timeout_ms)
        self._backend = backend
        self._capture: Any = None
        self._network = is_network_source(source)
        self.open_count = 0

    def _cv2(self) -> Any:
        if self._backend is None:
            import cv2

            self._backend = cv2
        return self._backend

    def open(self) -> bool:
        """Open with explicit network timeouts; never logs the source URL."""

        backend = self._cv2()
        self.close()
        capture: Any = None
        try:
            with silenced_native_stderr(strict=self._network):
                if self._network:
                    if not (
                        hasattr(backend, "CAP_PROP_OPEN_TIMEOUT_MSEC")
                        and hasattr(backend, "CAP_PROP_READ_TIMEOUT_MSEC")
                        and hasattr(backend, "CAP_FFMPEG")
                    ):
                        return False
                    params = [
                        int(backend.CAP_PROP_OPEN_TIMEOUT_MSEC),
                        int(self.read_timeout_ms),
                        int(backend.CAP_PROP_READ_TIMEOUT_MSEC),
                        int(self.read_timeout_ms),
                    ]
                    capture = backend.VideoCapture(
                        self.source, backend.CAP_FFMPEG, params
                    )
                else:
                    capture = backend.VideoCapture(self.source)
                if capture is None or not capture.isOpened():
                    if capture is not None:
                        capture.release()
                    return False
            self._capture = capture
            self.open_count += 1
            return True
        except Exception:
            if capture is not None:
                try:
                    with silenced_native_stderr(strict=self._network):
                        capture.release()
                except Exception:
                    pass
            self._capture = None
            return False

    def read(self) -> np.ndarray | None:
        capture = self._capture
        if capture is None:
            return None
        try:
            with silenced_native_stderr(strict=self._network):
                ok, frame = capture.read()
        except Exception:
            return None
        if not ok or not isinstance(frame, np.ndarray) or frame.size == 0:
            return None
        if frame.ndim == 2:
            try:
                import cv2

                frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
            except Exception:
                return None
        return frame

    def close(self) -> None:
        capture = self._capture
        self._capture = None
        if capture is not None:
            try:
                with silenced_native_stderr(strict=self._network):
                    capture.release()
            except Exception:
                pass


def build_frame_source(
    settings: ServiceSettings,
    environ: Mapping[str, str] | None = None,
) -> OpenCvFrameSource | None:
    raw = resolve_source(settings, environ)
    if not raw:
        return None
    return OpenCvFrameSource(raw, read_timeout_ms=settings.camera.read_timeout_ms)


def camera_label(settings: ServiceSettings, environ: Mapping[str, str] | None = None) -> str:
    raw = resolve_source(settings, environ)
    return redact_source(raw) if raw else "<not configured>"


__all__ = ["OpenCvFrameSource", "build_frame_source", "camera_label"]
