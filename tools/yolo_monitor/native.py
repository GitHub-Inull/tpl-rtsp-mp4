"""OS-level native stderr isolation for OpenCV/FFmpeg camera I/O.

Native backends write diagnostics directly to file descriptor 2; those lines
can contain complete RTSP URLs (including credentials).  Camera open/read/
release/reconnect operations are performed while fd 2 points at the null
device, matching the verified boundary in ``tools/camera_watch``.
"""

from __future__ import annotations

import contextlib
import os
import sys
import urllib.parse


@contextlib.contextmanager
def silenced_native_stderr(*, strict: bool = False):
    """Temporarily point OS-level stderr at the null device."""

    try:
        sys.stderr.flush()
        saved_fd = os.dup(2)
        null_fd = os.open(os.devnull, os.O_WRONLY)
    except OSError as exc:
        if strict:
            raise RuntimeError("native stderr isolation is unavailable") from exc
        yield
        return
    try:
        os.dup2(null_fd, 2)
        yield
    finally:
        try:
            sys.stderr.flush()
        except Exception:  # pragma: no cover - best effort restore
            pass
        try:
            os.dup2(saved_fd, 2)
        finally:
            os.close(saved_fd)
            os.close(null_fd)


def is_network_source(source: object) -> bool:
    text = str(source)
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return False
    return "://" in text and bool(parsed.scheme)


__all__ = ["is_network_source", "silenced_native_stderr"]
