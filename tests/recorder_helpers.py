"""Shared recorder fixtures. RTSP_TEST_DIR opts into trusted local MediaMTX + MKVs."""
from __future__ import annotations

import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import recorder as rec
from app import recorder_status as status
from app.config import load_settings

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def recorder_settings(backend_env, monkeypatch):
    monkeypatch.setenv('APP_ROLE', 'recorder')
    monkeypatch.setenv('CAMERA_ID', 'audit-camera')
    monkeypatch.setenv('RTSP_URL', 'rtsp://127.0.0.1:9/fake')
    monkeypatch.setenv('PYTHONDONTWRITEBYTECODE', '1')
    monkeypatch.setenv('LOG_LEVEL', 'INFO')
    return load_settings()


def option(cmd, flag):
    assert cmd.count(flag) == 1
    return cmd[cmd.index(flag) + 1]


class FakeChild:
    def __init__(self, settings, number, *, size=None, error=''):
        self.pid = 50000 + number
        self.stderr = io.StringIO(error)
        self.returncode = 22 if error else None
        self.terminated = False
        self.path = None
        if size is not None:
            day = datetime.now(timezone.utc).strftime('%Y%m%d')
            self.path = settings.record_camera_dir / day / f'{day}T0101{number:02d}Z.mp4'
            self.path.write_bytes(b'x' * size)

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout):
        assert self.returncode is not None
        return self.returncode


def run_fake(monkeypatch, settings, attempts, *, probes=()):
    """Script FFmpeg attempts, advance only the monitor's clock, keep real status I/O.

    A final live child is stopped after its first monitor tick. Earlier live
    children must be stopped by the watchdog. Retries never sleep in real time.
    """
    commands, children, samples, retries = [], [], [], []
    probe = Mock(side_effect=probes)
    owner = threading.current_thread()
    clock = 100.0

    class Stop(threading.Event):
        def wait(self, timeout=None):
            if threading.current_thread() is not owner:  # directory maintenance
                return super().wait(timeout)
            retries.append((timeout, status.read_recorder_status(settings)))
            if len(commands) == len(attempts):
                self.set()
            return self.is_set()

    stop = Stop()

    def tick(seconds):
        nonlocal clock
        clock += seconds
        assert clock < 200, 'watchdog failed to interrupt a stalled recorder'
        samples.append(status.read_recorder_status(settings))
        if len(commands) == len(attempts):
            stop.set()

    def spawn(cmd, **kwargs):
        assert kwargs['env']['TZ'] == 'UTC'
        behavior = attempts[len(commands)]
        commands.append(cmd)
        if isinstance(behavior, OSError):
            raise behavior
        child = FakeChild(settings, len(commands), **behavior)
        children.append(child)
        return child

    monkeypatch.setattr(rec, 'time', SimpleNamespace(monotonic=lambda: clock, sleep=tick))
    monkeypatch.setattr(rec, 'probe_audio', probe)
    monkeypatch.setattr(rec.subprocess, 'Popen', spawn)
    rec.run_recorder(settings, stop)
    assert len(commands) == len(attempts)
    assert all(child.poll() is not None for child in children)
    final = status.read_recorder_status(settings)
    assert final['online'] is False and final['recording'] is False
    assert final['ffmpeg_pid'] == final['next_retry_at_ms'] == 0
    return SimpleNamespace(commands=commands, children=children, samples=samples,
                           retries=retries, final=final, probe=probe)


def loopback_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@contextmanager
def process(cmd, **kwargs):
    if os.name == 'nt':
        kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(cmd, cwd=ROOT, **kwargs)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


@pytest.fixture
def local_rtsp(recorder_settings, monkeypatch, request, tmp_path):
    """Launch only a local TCP listener; no external camera or shared server."""
    directory = os.getenv('RTSP_TEST_DIR')
    if not directory:
        pytest.skip('set RTSP_TEST_DIR to a trusted MediaMTX and sample MKV directory')
    assets = Path(directory).resolve()
    binary = assets / ('mediamtx.exe' if os.name == 'nt' else 'mediamtx')
    source = getattr(request, 'param', 'alaw')
    video = assets / f'{source}.mkv'
    if not binary.is_file() or not video.is_file() or not all(map(shutil.which, ('ffmpeg', 'ffprobe'))):
        pytest.skip('local RTSP test requires MediaMTX, FFmpeg, FFprobe and ' + video.name)
    port = loopback_port()
    url = f'rtsp://127.0.0.1:{port}/{source}'
    monkeypatch.setenv('RTSP_URL', url)
    monkeypatch.setenv('SEGMENT_SECONDS', '5')
    monkeypatch.setenv('RTSP_TIMEOUT_US', '5000000')
    config = tmp_path / 'mediamtx.yml'
    config.write_text(f'rtspAddress: 127.0.0.1:{port}\nprotocols: [tcp]\n'
                      'rtmp: no\nhls: no\nwebrtc: no\nsrt: no\npaths:\n  all_others:\n', encoding='utf-8')
    publish = ['ffmpeg', '-nostdin', '-loglevel', 'error', '-re', '-stream_loop', '-1',
               '-i', str(video), '-c', 'copy', '-f', 'rtsp', '-rtsp_transport', 'tcp', url]
    env = {k: v for k, v in os.environ.items() if not k.startswith('MTX_')}
    with process([binary, config], env=env) as server:
        deadline = time.monotonic() + 8
        while True:
            assert server.poll() is None and time.monotonic() < deadline, 'MediaMTX startup failed'
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.3):
                    break
            except OSError:
                time.sleep(0.1)
        with process(publish) as publisher:
            settings = load_settings()
            deadline = time.monotonic() + 15
            while True:
                assert server.poll() is None and publisher.poll() is None
                probe = rec.probe_audio(settings, timeout=6)
                if probe.ok:
                    break
                assert time.monotonic() < deadline, probe.error
                time.sleep(0.2)
            yield settings


def wait_status(settings, proc, predicate, timeout=25):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        assert proc.poll() is None, f'early exit {proc.returncode}: {last}'
        last = status.read_recorder_status(settings)
        if last and predicate(last):
            return last
        time.sleep(0.15)
    pytest.fail(f'timed out waiting for recorder: {last}')


@contextmanager
def recorder_process(settings):
    with process([sys.executable, '-m', 'app.entrypoint']) as child:
        try:
            yield child
        finally:
            try:
                if child.poll() is None:
                    child.send_signal(signal.CTRL_BREAK_EVENT if os.name == 'nt' else signal.SIGTERM)
                    assert child.wait(timeout=35) == 0
            finally:
                # If a test fails after a hard kill, clean up only a verified
                # FFmpeg with this test's unique tmp_path output pattern.
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)
                pid = (status.read_recorder_status(settings) or {}).get('ffmpeg_pid', 0)
                if pid and rec._pid_is_alive(pid) and rec._orphan_ffmpeg_owned_by_recorder(settings, pid)[0]:
                    assert rec._terminate_pid(pid, graceful_seconds=2)


def probe_segment(path):
    result = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                             'stream=codec_type,codec_name:format=duration', '-of', 'json', str(path)],
                            capture_output=True, timeout=10, check=True)
    payload = json.loads(result.stdout)
    assert float(payload['format']['duration']) > 0
    return {stream['codec_type']: stream['codec_name'] for stream in payload['streams']}
