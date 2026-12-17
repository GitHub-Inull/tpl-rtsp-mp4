"""P0-03: segmentation, monitoring, recovery and atomic recorder state."""
import io
import json
import os
import signal
import subprocess
import time
from collections import deque
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import recorder as rec
from app import recorder_status as status
from app.config import load_settings
from recorder_helpers import local_rtsp, option, probe_segment, process, recorder_settings, run_fake


def test_hard_kill_preserves_completed_mp4(local_rtsp):
    """Interrupt the owned FFmpeg, not the publisher or another test's recorder."""
    settings = local_rtsp
    rec.ensure_segment_directories(settings)
    cmd = rec.build_recorder_command(settings, audio_action='aac')
    with process(cmd, env=dict(os.environ, TZ='UTC')) as child:
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            assert child.poll() is None
            segments = sorted(settings.record_camera_dir.rglob('*.mp4'))
            if len(segments) >= 2 and segments[-1].stat().st_size > 0:
                break
            time.sleep(0.1)
        else:
            pytest.fail('FFmpeg did not rotate to a second MP4')
        child.kill()
        child.wait(timeout=10)
    assert probe_segment(segments[0]) == {'video': 'h264', 'audio': 'aac'}
    # Ordinary MP4 can lose the in-flight segment. Regardless of recoverability,
    # never discard nonempty partial media during restart cleanup.
    rec._cleanup_zero_byte_segments(settings, since_ms=0)
    assert segments[-1].stat().st_size > 0


def test_startup_summary_reports_only_url_configured(recorder_settings, monkeypatch, caplog):
    monkeypatch.setenv('RTSP_URL', 'rtsp://user:pw@127.0.0.1/x?token=MARKER123')
    monkeypatch.setenv('RECORD_AUDIO_MODE', 'none')
    with caplog.at_level('INFO', logger=rec.LOGGER.name):
        run_fake(monkeypatch, load_settings(), [{'size': 512}])
    messages = [r.getMessage() for r in caplog.records if r.name == rec.LOGGER.name]
    summary, = [line for line in messages if 'starting RTSP recorder' in line]
    assert 'url_configured=True' in summary
    for forbidden in ('url=', 'rtsp://', 'pw', '127.0.0.1', 'token=', 'MARKER123'):
        assert forbidden not in '\n'.join(messages)


def test_segment_defaults_and_clocktime_opt_in(recorder_settings, monkeypatch):
    settings = recorder_settings
    assert settings.segment_seconds == 300 and not settings.record_fmp4
    assert rec.configured_stall_timeout(settings) == 60
    cmd = rec.build_recorder_command(settings)
    for name, expected in [('-f', 'segment'), ('-segment_time', '300'), ('-segment_format', 'mp4'),
                           ('-strftime', '1'), ('-reset_timestamps', '1'),
                           ('-rtsp_transport', 'tcp'), ('-timeout', '15000000')]:
        assert option(cmd, name) == expected
    assert cmd[-2:] == ['-y', (settings.record_camera_dir / '%Y%m%d/%Y%m%dT%H%M%SZ.mp4').as_posix()]
    assert '-segment_format_options' not in cmd and '-segment_atclocktime' not in cmd
    monkeypatch.setenv('SEGMENT_AT_CLOCKTIME', 'yes')
    monkeypatch.setenv('RECORD_FMP4', 'true')
    cmd = rec.build_recorder_command(load_settings())
    assert option(cmd, '-segment_atclocktime') == '1'
    assert option(cmd, '-segment_format_options') == 'movflags=+frag_keyframe+empty_moov+default_base_moof'
    assert rec.segment_start_ms_from_name(Path('20261217T152714Z.mp4')) == 1797521234000
    assert rec.segment_start_ms_from_name(Path('20260230T152714Z.mp4')) is None


@pytest.mark.parametrize('first,reason', [
    ({'size': 2048}, 'no recording data written'), ({}, 'recording did not start'),
])
def test_watchdog_stops_stalled_child_before_retry(recorder_settings, monkeypatch, first, reason):
    monkeypatch.setenv('RECORD_AUDIO_MODE', 'none')
    monkeypatch.setenv('RECORD_STALL_TIMEOUT_SECONDS', '3')
    settings = load_settings()
    run = run_fake(monkeypatch, settings, [first, {'size': 4096}])
    stalled, replacement = run.children
    assert stalled.terminated and replacement.terminated
    delay, failure = run.retries[0]
    assert delay == 2 and failure['consecutive_failures'] == 1
    assert reason in failure['last_error'] and failure['last_error_at_ms'] > 0
    assert not failure['recording'] and failure['ffmpeg_pid'] == 0
    assert run.samples[0]['recording'] is bool(first)
    if first:
        assert stalled.path.stat().st_size == 2048
    recovered = run.samples[-1]
    assert recovered['recording'] and recovered['ffmpeg_pid'] == replacement.pid
    assert recovered['last_segment_path'] == str(replacement.path)
    assert recovered['last_segment_started_at_ms'] == rec.segment_start_ms_from_name(replacement.path)
    assert recovered['last_write_at_ms'] == int(replacement.path.stat().st_mtime * 1000)
    assert recovered['consecutive_failures'] == 0 and recovered['last_error'] == failure['last_error']
    assert all(status.status_is_online(sample) for sample in run.samples)


def test_empty_header_cleanup_restores_previous_segment(recorder_settings, monkeypatch):
    monkeypatch.setenv('RECORD_AUDIO_MODE', 'none')
    settings = load_settings()
    rec.ensure_segment_directories(settings)
    day = min(settings.record_camera_dir.iterdir())
    previous = day / f'{day.name}T000001Z.mp4'
    previous.write_bytes(b'partial')
    old_empty = day / f'{day.name}T000002Z.mp4'
    old_empty.touch()
    for path in (previous, old_empty):
        os.utime(path, (1000000000, 1000000000))
    unrelated = day / 'other.mp4'
    unrelated.touch()
    run = run_fake(monkeypatch, settings, [{'size': 0, 'error': 'Could not write header'}])
    assert old_empty.exists() and unrelated.exists() and not run.children[0].path.exists()
    assert run.final['last_segment_path'] == str(previous)
    assert run.final['current_segment_bytes'] == len(b'partial')
    assert run.final['last_write_at_ms'] == 1000000000000
    assert 'MP4 header' in run.final['last_error']


def test_missing_executable_backs_off_without_logging_each_retry(recorder_settings, monkeypatch, caplog):
    monkeypatch.setenv('RECORD_AUDIO_MODE', 'none')
    run = run_fake(monkeypatch, load_settings(), [FileNotFoundError('missing binary')] * 6)
    assert [d for d, _ in run.retries] == [2, 4, 8, 16, 30, 30]
    assert run.final['consecutive_failures'] == 6 and 'missing binary' in run.final['last_error']
    assert 0 < caplog.text.count('could not start ffmpeg') < 6


@pytest.mark.parametrize('message,category', [
    ('401 Unauthorized', 'auth'), ('404 Not Found', 'not_found'), ('Connection refused', 'network'),
    ('Connection timed out', 'network'), ("Stream map '0:v:0' matches no streams", 'no_video'),
    ('No space left on device', 'disk'), ('Could not write header', 'muxer'),
    ('Invalid data found when processing input', 'input'), ('Could not find tag for codec pcm_mulaw', 'audio'),
    ('unknown failure', 'ffmpeg'),
])
def test_failure_classification_redacts_sensitive_details(message, category):
    text = f'rtsp://demo:dummy_value@127.0.0.1/stream?token=dummy_token {message}'
    failure = rec.classify_ffmpeg_failure(text, 7)
    assert failure.category == category
    assert failure.audio_incompatible is (category == 'audio')
    assert 'dummy_value' not in failure.reason and 'dummy_token' not in failure.reason
    if category == 'ffmpeg':
        assert 'exit code 7' in failure.reason and message in failure.reason


def test_stderr_deduplicated_bounded_and_redacted(caplog):
    tail = deque(maxlen=40)
    repeated = 'rtsp://demo:dummy_value@127.0.0.1/stream?token=dummy_token\n'
    rec._pump_stderr(io.StringIO(repeated * 100 + ''.join(f'warning {i}\n' for i in range(100))), tail)
    assert 'dummy_value' not in caplog.text and 'dummy_token' not in caplog.text
    assert 'repeated 99' in caplog.text and 'suppressed' in caplog.text
    assert len(caplog.records) <= 22 and len(tail) == 40 and tail[-1] == 'warning 99'


def test_repeated_groups_do_not_bypass_stderr_suppression(caplog):
    rec._pump_stderr(io.StringIO('warning A\nwarning A\nwarning B\nwarning B\n' * 100))
    warnings = [r.message for r in caplog.records if r.levelname == 'WARNING']
    # Even if each permitted line is followed by a repeat summary, logging
    # must stop once the per-attempt suppression notice has been emitted.
    assert len(warnings) <= 2 * rec.MAX_STDERR_LOG_LINES + 1


@pytest.mark.parametrize('stubborn', [False, True])
def test_stop_signals_child_before_escalating(stubborn):
    child = Mock(pid=42)
    child.poll.return_value = None
    if stubborn:
        child.wait.side_effect = [subprocess.TimeoutExpired('ffmpeg', 15), -9]
    rec._terminate_process(child, graceful_seconds=15)
    if os.name == 'nt':
        child.send_signal.assert_called_once_with(signal.CTRL_BREAK_EVENT)
        child.terminate.assert_not_called()
    else:
        child.terminate.assert_called_once_with()
    assert child.wait.call_args_list[0].kwargs == {'timeout': 15}
    assert child.kill.call_count == int(stubborn)
    assert child.wait.call_count == 1 + int(stubborn)


def test_atomic_status_updates_keep_previous_on_replace_error(recorder_settings, monkeypatch):
    settings = recorder_settings
    path = settings.data_dir / 'status' / 'recorder.json'
    assert status.recorder_status_path(settings) == path
    assert 0 < rec.STATUS_WRITE_INTERVAL_SECONDS <= 5
    writer = status.RecorderStatusWriter(path, settings.camera_id)
    before = writer.update()
    assert {'camera_id', 'online', 'recording', 'recorder_pid', 'ffmpeg_pid', 'updated_at_ms',
            'last_write_at_ms', 'last_segment_path', 'last_segment_started_at_ms',
            'last_error', 'last_error_at_ms'} <= before.keys()
    assert before['recorder_pid'] == os.getpid() and before['camera_id'] == settings.camera_id
    assert before['last_error'] == '' and before['last_error_at_ms'] == 0
    replacement = os.replace
    observed = []

    def inspect(tmp, target):
        assert Path(target) == path and Path(tmp).parent == path.parent and Path(tmp) != path
        assert json.loads(path.read_text(encoding='utf-8')) == before
        observed.append(json.loads(Path(tmp).read_text(encoding='utf-8')))
        if len(observed) == 1:
            raise OSError('simulated disk error')
        replacement(tmp, target)

    monkeypatch.setattr(os, 'replace', inspect)
    writer.update(last_error='test failure', last_error_at_ms=12345)
    assert writer.last_write_error and status.read_recorder_status(settings) == before
    assert list(path.parent.iterdir()) == [path]
    after = writer.touch()
    assert observed[0]['last_error'] == 'test failure'
    assert observed[1] == after == status.read_recorder_status(settings)
    assert not writer.last_write_error and list(path.parent.iterdir()) == [path]


def test_heartbeat_is_distinct_from_recent_media(recorder_settings, monkeypatch):
    now = 1000000
    monkeypatch.setattr(status, 'now_ms', lambda: now)
    writer = status.RecorderStatusWriter(recorder_settings.recorder_status_path, 'test')
    live = writer.update(ffmpeg_pid=1234, recording=True, last_write_at_ms=now)
    assert live['recording'] and status.status_is_online(live)
    assert not status.status_is_online(live, now_ms=0)
    now += 16000
    assert not status.status_is_online(live)
    stale = writer.touch()
    assert status.status_is_online(stale) and not stale['recording']
    assert not writer.update(ffmpeg_pid=0, recording=True, last_write_at_ms=now)['recording']
    writer.mark_offline()
    assert not status.status_is_online(status.read_recorder_status(recorder_settings))


def test_missing_or_corrupt_status_is_unavailable(recorder_settings):
    path = recorder_settings.recorder_status_path
    assert status.read_status_file(path) is None
    path.parent.mkdir(exist_ok=True)
    for invalid in ('{broken', '[]'):
        path.write_text(invalid, encoding='utf-8')
        assert status.read_recorder_status(recorder_settings) is None
