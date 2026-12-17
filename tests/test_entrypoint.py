"""P1-01: role routing, restart policy and single-container failure exit."""
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
import uvicorn

from app import entrypoint, recorder
from app.config import load_settings
from app.entrypoint import RecorderSupervisor
from app.recorder_status import read_recorder_status, status_is_online
from recorder_helpers import ROOT, loopback_port, recorder_settings


@pytest.mark.parametrize('role', ['web', 'recorder'])
def test_split_roles_do_not_spawn_children(recorder_settings, monkeypatch, role):
    monkeypatch.setenv('APP_ROLE', role)
    supervisor, spawn, record, web = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(entrypoint, 'RecorderSupervisor', supervisor)
    monkeypatch.setattr(entrypoint.subprocess, 'Popen', spawn)
    monkeypatch.setattr(recorder, 'run_recorder', record)
    monkeypatch.setattr(uvicorn, 'run', web)
    entrypoint.main()
    supervisor.assert_not_called()
    spawn.assert_not_called()
    if role == 'recorder':
        record.assert_called_once_with(load_settings())
        web.assert_not_called()
    else:
        record.assert_not_called()
        web.assert_called_once_with('app.web:app', host=recorder_settings.host,
                                    port=recorder_settings.port, log_level='info')


def test_restart_window_expires_old_crashes(recorder_settings, monkeypatch):
    monkeypatch.setenv('RECORDER_MAX_RESTARTS', '2')
    monkeypatch.setenv('RECORDER_RESTART_WINDOW_SECONDS', '10')
    clock = Mock(side_effect=[100, 105, 111, 115])
    monkeypatch.setattr(entrypoint, 'time', SimpleNamespace(monotonic=clock))
    fatal = Mock()
    supervisor = RecorderSupervisor(load_settings(), on_fatal=fatal)
    # At 111 the first crash has aged out. At 115 the second is still in scope.
    assert [supervisor._record_crash() for _ in range(4)] == [True, True, True, False]
    assert supervisor.exit_code == 1 and supervisor.restart_count == 4
    fatal.assert_called_once_with()


def test_zero_max_restarts_means_unlimited(recorder_settings, monkeypatch):
    monkeypatch.setenv('RECORDER_MAX_RESTARTS', '0')
    monkeypatch.setenv('RECORDER_RESTART_DELAY_SECONDS', '0')
    supervisor = RecorderSupervisor(load_settings())
    assert supervisor._restart_delay() == 0.1
    assert all(supervisor._record_crash() for _ in range(20))
    assert supervisor.exit_code == 0


def test_spawn_failure_and_child_crash_share_restart_budget(recorder_settings, monkeypatch):
    monkeypatch.setenv('APP_ROLE', 'all')
    monkeypatch.setenv('RECORDER_MAX_RESTARTS', '2')
    monkeypatch.setenv('RECORDER_RESTART_DELAY_SECONDS', '7')
    dead = Mock(pid=1001)
    dead.poll.return_value = dead.wait.return_value = 9
    spawn = Mock(side_effect=[OSError('spawn failed'), dead, dead])
    monkeypatch.setattr(entrypoint.subprocess, 'Popen', spawn)
    fatal = Mock()
    supervisor = RecorderSupervisor(load_settings(), on_fatal=fatal)
    delay = Mock(return_value=False)
    monkeypatch.setattr(supervisor._stop, 'wait', delay)
    supervisor._run()
    assert delay.call_args_list == [call(7), call(7)]
    assert spawn.call_count == 3 and supervisor.exit_code == 1
    fatal.assert_called_once_with()
    for invocation in spawn.call_args_list:
        assert invocation.args[0] == [sys.executable, '-m', 'app.entrypoint']
        assert invocation.kwargs['env']['APP_ROLE'] == 'recorder'
    assert os.environ['APP_ROLE'] == 'all'


def test_normal_supervisor_stop_reaps_child_without_restart(recorder_settings, monkeypatch, tmp_path):
    # A missing binary leaves the actual recorder alive in reconnect backoff
    # without any grandchildren to leak on Windows TerminateProcess.
    monkeypatch.setenv('APP_ROLE', 'all')
    monkeypatch.setenv('RECORD_AUDIO_MODE', 'none')
    monkeypatch.setenv('FFMPEG_BIN', str(tmp_path / 'nonexistent-ffmpeg'))
    settings = load_settings()
    supervisor = RecorderSupervisor(settings)
    supervisor.start()
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            state = read_recorder_status(settings)
            if status_is_online(state) and state['next_retry_at_ms'] > 0:
                break
            time.sleep(0.05)
        else:
            pytest.fail('recorder did not publish a reconnect heartbeat')
        assert state['camera_id'] == settings.camera_id and not state['recording']
        with supervisor._lock:
            child = supervisor._child
        assert child and child.poll() is None
    finally:
        supervisor.stop()
    assert child.poll() is not None and not supervisor._thread.is_alive()
    assert supervisor.restart_count == supervisor.exit_code == 0


def test_all_crash_loop_closes_real_web_and_exits_one(recorder_settings, monkeypatch):
    for name, value in {
        'APP_ROLE': 'all', 'RTSP_URL': '', 'WEB_HOST': '127.0.0.1', 'WEB_PORT': str(loopback_port()),
        'RECORDER_RESTART_DELAY_SECONDS': '1', 'RECORDER_MAX_RESTARTS': '2',
        'RECORDER_RESTART_WINDOW_SECONDS': '60', 'INDEX_ON_START': 'false',
    }.items():
        monkeypatch.setenv(name, value)
    result = subprocess.run([sys.executable, '-m', 'app.entrypoint'], cwd=ROOT,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding='utf-8', errors='replace', timeout=35)
    log = result.stdout
    assert result.returncode == 1, log
    assert log.count('recorder child started pid=') == 3, log
    assert log.count('recorder child exited unexpectedly') == 3, log
    assert 'RTSP_URL is required' in log and 'giving up' in log
    assert 'Application startup complete' in log and 'Application shutdown complete' in log
    assert log.index('Application shutdown complete') < log.index('exiting with code 1')
