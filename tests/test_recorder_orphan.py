"""Contract §2.4: prove ownership before terminating a recording process."""
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import recorder as rec
from app import recorder_status as status
from recorder_helpers import local_rtsp, probe_segment, recorder_process, recorder_settings, wait_status


@pytest.fixture
def previous(recorder_settings, monkeypatch):
    """Synthetic PIDs never reach OS process inspection or termination."""
    settings = recorder_settings
    pid = os.getpid() + 100
    ffmpeg = pid + 1
    terminate = Mock(return_value=True)
    monkeypatch.setattr(rec, '_terminate_pid', terminate)
    monkeypatch.setattr(rec, '_pid_is_alive', lambda candidate: candidate == ffmpeg)
    pattern = rec.build_recorder_command(settings)[-1]
    inspect = Mock(return_value=('ffmpeg', f'ffmpeg -f segment -y "{pattern}"'))
    monkeypatch.setattr(rec, '_process_image_and_cmdline', inspect)
    payload = status.build_status_payload(settings.camera_id, recorder_pid=pid, ffmpeg_pid=ffmpeg)
    status.write_status_atomic(settings.recorder_status_path, payload)
    return payload, inspect, terminate


@pytest.mark.parametrize('field,value,outcome', [
    ('recorder_pid', 0, 'unknown_recorder_pid'), ('ffmpeg_pid', None, 'no_ffmpeg_pid'),
    ('ffmpeg_pid', 'bad', 'no_ffmpeg_pid'), ('ffmpeg_pid', 1, 'ffmpeg_not_running'),
])
def test_incomplete_or_dead_candidate_is_not_inspected(recorder_settings, previous, field, value, outcome):
    payload, inspect, terminate = previous
    payload[field] = value
    status.write_status_atomic(recorder_settings.recorder_status_path, payload)
    assert rec.cleanup_orphan_ffmpeg(recorder_settings) == outcome
    inspect.assert_not_called()
    terminate.assert_not_called()


def test_no_previous_status(recorder_settings):
    assert rec.cleanup_orphan_ffmpeg(recorder_settings) == 'no_status'


def test_previous_recorder_alive_takes_priority(recorder_settings, previous, monkeypatch, caplog):
    _, inspect, terminate = previous
    monkeypatch.setattr(rec, '_pid_is_alive', lambda pid: True)
    assert rec.cleanup_orphan_ffmpeg(recorder_settings) == 'previous_recorder_alive'
    assert 'still alive' in caplog.text
    inspect.assert_not_called()
    terminate.assert_not_called()


@pytest.mark.parametrize('image,command', [
    (None, None), ('ffmpeg', None), ('python.exe', 'python {pattern}'), ('ffmpeg', 'ffmpeg other.mp4'),
    ('ffmpeg-helper.exe', 'ffmpeg-helper {pattern}'),
    ('ffmpeg', 'ffmpeg -y {pattern}.bak'),
])
def test_unproven_candidate_only_logs(recorder_settings, previous, caplog, image, command):
    payload, inspect, terminate = previous
    pattern = rec.build_recorder_command(recorder_settings)[-1]
    inspect.return_value = (image, command and command.format(pattern=pattern))
    result = rec.cleanup_orphan_ffmpeg(recorder_settings)
    inspect.assert_called_once_with(payload['ffmpeg_pid'])
    terminate.assert_not_called()
    assert result.startswith('not_proven') and 'residual risk' in caplog.text


@pytest.mark.parametrize('success', [True, False])
def test_proven_candidate_termination_outcome(recorder_settings, previous, success, caplog):
    payload, inspect, terminate = previous
    terminate.return_value = success
    outcome = rec.cleanup_orphan_ffmpeg(recorder_settings)
    inspect.assert_called_once_with(payload['ffmpeg_pid'])
    terminate.assert_called_once_with(payload['ffmpeg_pid'], graceful_seconds=rec.ORPHAN_TERMINATE_GRACE_SECONDS)
    assert outcome == ('terminated' if success else 'failed')
    assert 'continuing startup' in caplog.text


@pytest.mark.skipif(os.name != 'nt', reason='Windows tasklist liveness check')
@pytest.mark.parametrize('failure', [
    pytest.param(subprocess.TimeoutExpired('tasklist', 10), id='timeout'),
    pytest.param(OSError('tasklist unavailable'), id='os-error'),
    pytest.param(subprocess.CompletedProcess([], 1, stdout='', stderr='query failed'), id='nonzero'),
])
def test_failed_previous_pid_query_is_not_proof_of_death(recorder_settings, previous, monkeypatch, failure):
    payload, inspect, terminate = previous
    # Use the real Windows liveness function, but never invoke tasklist or taskkill.
    monkeypatch.setattr(rec, '_pid_is_alive', windows_liveness)
    result = subprocess.CompletedProcess([], 0, stdout=f'"ffmpeg.exe","{payload["ffmpeg_pid"]}"')
    query = Mock(side_effect=[failure, result])
    monkeypatch.setattr(rec.subprocess, 'run', query)
    assert rec.cleanup_orphan_ffmpeg(recorder_settings) == 'previous_recorder_alive'
    assert query.call_count == 1
    assert f'PID eq {payload["recorder_pid"]}' in query.call_args.args[0]
    inspect.assert_not_called()
    terminate.assert_not_called()


@pytest.mark.skipif(os.name != 'nt', reason='Windows tasklist liveness check')
def test_tasklist_nonzero_exit_presumes_pid_alive(monkeypatch):
    failed = subprocess.CompletedProcess([], 1, stdout='', stderr='query failed')
    query = Mock(return_value=failed)
    monkeypatch.setattr(rec.subprocess, 'run', query)
    assert rec._pid_is_alive(12345) is True
    assert query.call_count == 1 and 'PID eq 12345' in query.call_args.args[0]


windows_liveness = rec._pid_is_alive


@pytest.mark.skipif(os.name != 'nt' and not sys.platform.startswith('linux'), reason='needs PID inspection')
def test_kill_restart_reaps_orphan_and_writes_new_segments(local_rtsp):
    settings = local_rtsp
    with recorder_process(settings) as first:
        initial = wait_status(settings, first, lambda s: s['recording'] and s['current_segment_bytes'] > 0)
        old_pid = initial['ffmpeg_pid']
        old_owner = initial['recorder_pid']  # Windows venv launcher PID may differ
        assert old_pid > 0 and old_owner > 0
        assert rec._orphan_ffmpeg_owned_by_recorder(settings, old_pid)[0]
        first.kill()
        first.wait(timeout=10)
        assert not rec._pid_is_alive(old_owner) and rec._pid_is_alive(old_pid)
        stale = status.read_recorder_status(settings)
        assert stale['online'] and stale['ffmpeg_pid'] == old_pid
        assert not status.status_is_online(stale, now_ms=stale['updated_at_ms'] + 16000)
        try:
            with recorder_process(settings) as second:
                fresh = wait_status(settings, second, lambda s: s['recording'] and
                                    s['ffmpeg_pid'] not in (0, old_pid) and
                                    s['last_segment_path'] != stale['last_segment_path'], timeout=40)
                assert not rec._pid_is_alive(old_pid)
                assert rec._pid_is_alive(fresh['ffmpeg_pid']) and fresh['audio_action'] == 'aac'
                assert status.status_is_online(fresh)
        finally:
            # A failed restart may already have overwritten the old PID in status.
            if rec._pid_is_alive(old_pid) and rec._orphan_ffmpeg_owned_by_recorder(settings, old_pid)[0]:
                assert rec._terminate_pid(old_pid, graceful_seconds=2)
    final = status.read_recorder_status(settings)
    assert not final['online'] and not final['recording'] and final['ffmpeg_pid'] == 0
    assert all(p.stat().st_size for p in settings.record_camera_dir.rglob('*.mp4'))
    assert probe_segment(Path(fresh['last_segment_path'])) == {'video': 'h264', 'audio': 'aac'}
