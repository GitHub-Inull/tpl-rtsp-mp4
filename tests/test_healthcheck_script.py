"""P1-01: exercise the Docker probe as a CLI on loopback only."""
import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from scripts import healthcheck

SCRIPT = Path(healthcheck.__file__).resolve()


@pytest.fixture
def probe(tmp_path, monkeypatch):
    env = dict(DATA_DIR=str(tmp_path), CAMERA_ID='camera1', WEB_PORT='1',
               HEALTHCHECK_HOST='127.0.0.1', NO_PROXY='*', HEALTH_HTTP_TIMEOUT_SECONDS='2',
               RECORDER_STATUS_MAX_AGE_SECONDS='15', RECORDER_MAX_WRITE_AGE_SECONDS='30')
    monkeypatch.setenv('no_proxy', '*')
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    def run(role, expected, *args):
        monkeypatch.setenv('APP_ROLE', role)
        result = subprocess.run([sys.executable, '-B', str(SCRIPT), *args], cwd=tmp_path,
                                capture_output=True, text=True, timeout=10)
        assert result.returncode == expected, (result.stdout, result.stderr)
        assert result.stdout.startswith('unhealthy:' if expected else 'ok:')
        assert 'private diagnostic' not in result.stdout + result.stderr
        return result.stdout
    return run


def write_status(root, **changes):
    path = root / 'status' / 'recorder.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time_ns() // 1_000_000
    data = dict(camera_id='camera1', online=True, recording=True, updated_at_ms=now,
                last_write_at_ms=now, ffmpeg_pid=os.getpid(), last_error='private diagnostic')
    path.write_text(json.dumps(data | changes), encoding='utf-8')
    return now


@pytest.fixture
def http(monkeypatch, probe):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(self.server.code)
            self.end_headers()
            self.wfile.write(json.dumps(self.server.payload).encode())

        def log_message(self, *args):
            pass

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        server.code = 200
        server.payload = {'ok': True, 'recorder_online': False, 'recording': False}
        monkeypatch.setenv('WEB_PORT', str(server.server_port))
        thread = Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)
        assert requests and set(requests) == {'/api/health'}


@pytest.mark.parametrize('changes,expected', [
    (None, 1), ({}, 0), ({'updated_at_ms': 1}, 1), ({'online': False}, 1),
    ({'recording': False}, 1), ({'last_write_at_ms': 0}, 1), ({'last_write_at_ms': 1}, 1),
    ({'ffmpeg_pid': 0}, 1), ({'camera_id': 'other'}, 1),
])
def test_recorder_role(probe, tmp_path, changes, expected):
    if changes is not None:
        write_status(tmp_path, **changes)
    probe('recorder', expected)


def test_dead_pid_with_fake_proc(tmp_path):
    now = write_status(tmp_path, ffmpeg_pid=123)
    proc = tmp_path / 'proc'
    proc.mkdir()
    args = dict(data_dir=tmp_path, now_ms=now, check_proc=True, proc_root=proc)
    assert any('123' in issue for issue in healthcheck.evaluate('recorder', **args))
    (proc / '123').mkdir()
    assert healthcheck.evaluate('recorder', **args) == []


@pytest.mark.parametrize('code,update,expected', [
    (200, {}, 0), (503, {}, 1), (204, {}, 1), (200, {'ok': False}, 1),
    (200, {'database': False}, 1), (200, {'worker_healthy': False}, 1),
    (200, {'indexer_healthy': False}, 1),
])
def test_web_role(http, probe, code, update, expected):
    http.code = code
    http.payload.update(update)
    probe('web', expected)


def test_all_requires_both(http, probe, tmp_path):
    probe('all', 1)
    write_status(tmp_path)
    probe('all', 0)
    http.payload['ok'] = False
    probe('all', 1)


def test_cli_overrides(http, probe, tmp_path, monkeypatch):
    root = tmp_path / 'override'
    write_status(root)
    monkeypatch.setenv('WEB_PORT', '1')
    text = probe('recorder', 0, '--role', 'all', '--data-dir', str(root), '--port', str(http.server_port))
    assert 'role=all' in text
