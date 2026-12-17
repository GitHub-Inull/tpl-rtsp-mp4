"""P0-02: video passthrough, audio compatibility and muxer rejection."""
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import recorder as rec
from app import recorder_status as status
from app.config import load_settings
from recorder_helpers import (
    local_rtsp, option, probe_segment, recorder_process, recorder_settings, run_fake, wait_status,
)

MUX_ERROR = ('Could not find tag for codec pcm_alaw in stream #1, '
             'codec not currently supported in container\nCould not write header\n')


@pytest.mark.parametrize('mode,codec,expected', [
    ('auto', 'aac', 'copy'), ('auto', 'mp3', 'copy'), ('auto', 'ac3', 'copy'),
    ('auto', 'pcm_alaw', 'aac'), ('auto', 'pcm_mulaw', 'aac'), ('auto', 'opus', 'aac'),
    ('auto', None, 'none'), (' COPY ', 'pcm_alaw', 'copy'), ('aac', 'aac', 'aac'),
    ('none', 'aac', 'none'), ('bogus', 'aac', 'copy'),
])
def test_audio_policy_in_recording_loop(recorder_settings, monkeypatch, mode, codec, expected):
    assert recorder_settings.record_audio_mode == 'auto'
    monkeypatch.setenv('RECORD_AUDIO_MODE', mode)
    run = run_fake(monkeypatch, load_settings(), [{'size': 512}], probes=[rec.AudioProbe(True, codec)])
    assert run.probe.call_count == int(mode in ('auto', 'bogus'))
    cmd, = run.commands
    assert option(cmd, '-c:v') == 'copy'
    assert [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '-map'] == (
        ['0:v:0'] if expected == 'none' else ['0:v:0', '0:a:0?']
    )
    if expected == 'none':
        assert '-c:a' not in cmd
    else:
        assert option(cmd, '-c:a') == expected
    if expected == 'aac':
        assert option(cmd, '-b:a') == '64k'
    else:
        assert '-b:a' not in cmd
    assert run.samples[0]['audio_action'] == expected
    assert run.samples[0]['recording'] is True


@pytest.mark.parametrize('raw,expected', [('96k', '96k'), ('128000', '128000'), ('64k -an', '64k')])
def test_bitrate_and_unresolved_auto(recorder_settings, monkeypatch, raw, expected):
    assert recorder_settings.record_audio_bitrate == '64k'
    monkeypatch.setenv('RECORD_AUDIO_BITRATE', raw)
    cmd = rec.build_recorder_command(load_settings())
    assert option(cmd, '-c:a') == 'aac'
    assert option(cmd, '-b:a') == expected
    with pytest.raises(ValueError, match='audio_action'):
        rec.build_recorder_command(load_settings(), audio_action='invalid')


@pytest.mark.parametrize('stdout,codec', [('\nAAC\n', 'aac'), ('pcm_mulaw\n', 'pcm_mulaw'), ('', None)])
def test_probe_first_audio_stream(recorder_settings, monkeypatch, stdout, codec):
    invoke = Mock(return_value=subprocess.CompletedProcess([], 0, stdout, ''))
    monkeypatch.setattr(rec.subprocess, 'run', invoke)
    assert rec.probe_audio(recorder_settings) == rec.AudioProbe(True, codec)
    cmd = invoke.call_args.args[0]
    assert option(cmd, '-select_streams') == 'a:0'
    assert option(cmd, '-rtsp_transport') == 'tcp'
    assert option(cmd, '-i') == recorder_settings.rtsp_url
    assert invoke.call_args.kwargs['timeout'] > 0


def test_probe_timeout_uses_optional_aac(recorder_settings, monkeypatch):
    monkeypatch.setattr(rec.subprocess, 'run', Mock(side_effect=subprocess.TimeoutExpired('ffprobe', 5)))
    failed = rec.probe_audio(recorder_settings, timeout=5)
    assert not failed.ok and 'timed out' in failed.error
    run = run_fake(monkeypatch, recorder_settings, [{'size': 512}], probes=[failed])
    assert option(run.commands[0], '-c:a') == 'aac' and '0:a:0?' in run.commands[0]
    assert run.samples[0]['recording'] and run.final['audio_action'] == 'aac'


def test_auto_reprobes_after_network_failure(recorder_settings, monkeypatch):
    run = run_fake(monkeypatch, recorder_settings, [{'error': 'Connection refused'}, {'size': 512}],
                   probes=[rec.AudioProbe(True, 'aac'), rec.AudioProbe(True, 'pcm_mulaw')])
    assert run.probe.call_count == 2
    assert [option(cmd, '-c:a') for cmd in run.commands] == ['copy', 'aac']
    assert run.final['audio_codec'] == 'pcm_mulaw'


def test_muxer_rejection_pins_aac_and_preserves_history(recorder_settings, monkeypatch):
    run = run_fake(monkeypatch, recorder_settings, [{'size': 0, 'error': MUX_ERROR}, {'size': 4096}],
                   probes=[rec.AudioProbe(True, 'aac')])
    run.probe.assert_called_once_with(recorder_settings)
    first, second = run.commands
    assert option(first, '-c:a') == 'copy'
    assert option(second, '-c:a') == 'aac' and option(second, '-b:a') == '64k'
    assert not run.children[0].path.exists()
    delay, failure = run.retries[0]
    assert delay == 2 and 'pcm_alaw' in failure['last_error']
    assert failure['last_error_at_ms'] > 0
    recovered = run.samples[-1]
    assert recovered['recording'] and recovered['consecutive_failures'] == 0
    for snapshot in (recovered, run.final):
        assert snapshot['last_error'] == failure['last_error']
        assert snapshot['last_error_at_ms'] == failure['last_error_at_ms']


def test_explicit_copy_rejects_g711_without_empty_file_loop(recorder_settings, monkeypatch, caplog):
    monkeypatch.setenv('RECORD_AUDIO_MODE', 'copy')
    run = run_fake(monkeypatch, load_settings(), [{'size': 0, 'error': MUX_ERROR}] * 8)
    run.probe.assert_not_called()
    assert [delay for delay, _ in run.retries] == [2, 4, 8, 16, 30, 30, 30, 30]
    for attempt, (delay, snapshot) in enumerate(run.retries, 1):
        assert snapshot['consecutive_failures'] == attempt
        assert snapshot['next_retry_at_ms'] == snapshot['last_error_at_ms'] + delay * 1000
        assert snapshot['recording'] is False and snapshot['ffmpeg_pid'] == 0
        assert snapshot['last_segment_path'] == '' and snapshot['audio_action'] == 'copy'
        assert 'pcm_alaw' in snapshot['last_error'] and 'RECORD_AUDIO_MODE=aac' in snapshot['last_error']
    assert not list(recorder_settings.record_dir.rglob('*.mp4'))
    warnings = [r for r in caplog.records if r.levelname == 'WARNING' and 'recorder exited' in r.message]
    assert 0 < len(warnings) < len(run.commands)


def test_rtsp_explicit_copy_reports_mux_failure(local_rtsp, monkeypatch):
    monkeypatch.setenv('RECORD_AUDIO_MODE', 'copy')
    settings = load_settings()
    with recorder_process(settings) as proc:
        failed = wait_status(settings, proc, lambda s: s['next_retry_at_ms'] > 0)
        assert failed['online'] and not failed['recording'] and not failed['ffmpeg_pid']
        assert failed['audio_action'] == 'copy' and 'pcm_alaw' in failed['last_error']
        assert failed['next_retry_at_ms'] - failed['last_error_at_ms'] == 2000
        assert not list(settings.record_camera_dir.rglob('*.mp4'))
    final = status.read_recorder_status(settings)
    assert not final['online'] and final['last_error'] == failed['last_error']


@pytest.mark.parametrize('local_rtsp,codec,action', [
    ('alaw', 'pcm_alaw', 'aac'), ('mulaw', 'pcm_mulaw', 'aac'),
    ('aac', 'aac', 'copy'), ('noaudio', '', 'none'),
], indirect=['local_rtsp'])
def test_rtsp_auto_finalizes_segments(local_rtsp, codec, action):
    settings = local_rtsp
    with recorder_process(settings) as proc:
        live = wait_status(settings, proc, lambda s: s['recording'] and s['current_segment_bytes'] > 0)
        assert status.status_is_online(live) and live['ffmpeg_pid'] > 0
        assert (live['audio_codec'], live['audio_action']) == (codec, action)
        later = wait_status(settings, proc, lambda s: s['recording'] and
                            s['last_segment_path'] != live['last_segment_path'] and
                            s['current_segment_bytes'] > 0)
        assert later['updated_at_ms'] > live['updated_at_ms']
    final = status.read_recorder_status(settings)
    assert final['online'] is False and final['recording'] is False and not final['ffmpeg_pid']
    assert not final['last_error'] and Path(final['last_segment_path']).is_file()
    segments = sorted(settings.record_camera_dir.rglob('*.mp4'))
    assert len(segments) >= 2
    expected = {'video': 'h264', 'audio': 'aac'} if codec else {'video': 'h264'}
    for segment in segments:
        assert probe_segment(segment) == expected
