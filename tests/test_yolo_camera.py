"""Native stderr isolation, no-timeout fallback refusal and CLI token ordering."""

from __future__ import annotations

import os
import sys
import types

import pytest

from test_yolo_helpers import EXAMPLE, make_frame
from tools.yolo_monitor.camera import OpenCvFrameSource


class FakeCapture:
    def __init__(self, source, *, fail_open=False):
        self.source = source
        self.opened = not fail_open
        # Simulate an OpenCV/FFmpeg backend writing credentials to native fd 2.
        os.write(2, f"native open {source}\n".encode("utf-8"))

    def isOpened(self):
        return self.opened

    def read(self):
        os.write(2, f"native read {self.source}\n".encode("utf-8"))
        return True, make_frame(41)

    def release(self):
        os.write(2, f"native release {self.source}\n".encode("utf-8"))


class FakeBackend:
    CAP_FFMPEG = 1900
    CAP_PROP_OPEN_TIMEOUT_MSEC = 53
    CAP_PROP_READ_TIMEOUT_MSEC = 54

    def __init__(self, *, fail_open=False):
        self.fail_open = fail_open
        self.calls = []

    def VideoCapture(self, source, *params):
        self.calls.append((source, params))
        return FakeCapture(source, fail_open=self.fail_open)


class NoTimeoutBackend:
    """A backend without explicit timeout/FFmpeg parameters must not fall back."""

    def __init__(self):
        self.calls = []

    def VideoCapture(self, *args):
        self.calls.append(args)
        raise AssertionError("network capture without timeout parameters was attempted")


def test_native_stderr_isolation_hides_rtsp_credentials_on_all_operations(tmp_path, capfd):
    blank = capfd.readouterr()
    source = "rtsp://user:super-secret@camera.local:554/live/stream2"
    backend = FakeBackend()
    frame_source = OpenCvFrameSource(source, backend=backend, read_timeout_ms=1234)
    assert frame_source.open() is True
    assert frame_source.read() is not None
    frame_source.close()
    assert frame_source.open() is True
    frame_source.close()
    captured = capfd.readouterr()
    output = captured.err + captured.out
    assert "super-secret" not in output
    assert "rtsp://" not in output
    assert "camera.local" not in output
    assert blank.err == ""
    assert frame_source.open_count == 2
    # Network open used the FFmpeg backend with explicit open/read timeout values.
    assert len(backend.calls) == 2
    assert backend.calls[0][1][0] == backend.CAP_FFMPEG
    assert list(backend.calls[0][1][1]) == [
        backend.CAP_PROP_OPEN_TIMEOUT_MSEC,
        1234,
        backend.CAP_PROP_READ_TIMEOUT_MSEC,
        1234,
    ]


def test_native_open_failure_is_silenced_and_no_timeout_fallback(tmp_path, capfd):
    source = "rtsp://user:secret@camera.local:554/stream2"
    backend = FakeBackend(fail_open=True)
    frame_source = OpenCvFrameSource(source, backend=backend)
    assert frame_source.open() is False
    frame_source.close()
    captured = capfd.readouterr()
    assert "secret" not in captured.err + captured.out
    assert len(backend.calls) == 1

    no_timeout = NoTimeoutBackend()
    frame_source2 = OpenCvFrameSource(source, backend=no_timeout)
    assert frame_source2.open() is False
    assert no_timeout.calls == []
    captured2 = capfd.readouterr()
    assert "secret" not in captured2.err + captured2.out


def test_local_file_source_does_not_require_network_timeout_constants(tmp_path, capfd):
    backend = NoTimeoutBackend()
    frame_source = OpenCvFrameSource("sample-video.mp4", backend=backend)
    # The fake backend deliberately raises, proving no network timeout params
    # are forced for a local path; the failure is caught and returned safely.
    assert frame_source.open() is False
    assert backend.calls == [("sample-video.mp4",)]
    assert "super-secret" not in capfd.readouterr().err


def test_cli_checks_service_token_before_building_real_dependencies(monkeypatch):
    from tools.yolo_monitor import app as app_module

    monkeypatch.delenv("YOLO_SERVICE_TOKEN", raising=False)
    called = []
    monkeypatch.setattr(
        app_module,
        "build_default_service",
        lambda *args, **kwargs: called.append("built"),
    )
    assert app_module.main(["--config", str(EXAMPLE)]) == 2
    assert called == []


def test_cli_disables_uvicorn_access_log(monkeypatch):
    from tools.yolo_monitor import app as app_module

    monkeypatch.setenv("YOLO_SERVICE_TOKEN", "test-token")
    monkeypatch.setattr(app_module, "build_default_service", lambda *a, **k: object())
    monkeypatch.setattr(app_module, "create_app", lambda settings, service: "app")
    captured = {}

    def run(app, **kwargs):
        captured["app"] = app
        captured.update(kwargs)

    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=run))
    assert app_module.main(["--config", str(EXAMPLE)]) == 0
    assert captured["app"] == "app"
    assert captured["access_log"] is False
    assert captured["log_level"] == "warning"
