"""P2: API -> real range planner/HLS command, with only FFmpeg stubbed."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import media
from _api_helpers import START, WINDOW, client, web

ISO = {'start': '2025-01-01T00:00:00.100Z', 'end': '2025-01-01T00:00:00.800Z'}


@pytest.fixture
def recording(web, tmp_path):
    path = tmp_path / 'source.mp4'
    path.touch()
    web.db.upsert_segment(dict(camera_id='camera1', path=str(path), start_ms=START,
                               end_ms=START + 5000, duration_ms=5000, size_bytes=0,
                               mtime_ns=path.stat().st_mtime_ns, keyframes_ms='[0]'))
    return path


@pytest.mark.parametrize('options,expected', [({}, True), ({'transcode': False}, False)])
def test_play_event_window(client, web, recording, monkeypatch, options, expected):
    commands = []

    def launch(cmd, **kwargs):
        commands.append(cmd)
        Path(cmd[-1]).write_text('#EXTM3U\n#EXTINF:0.700,\nseg-000000.m4s\n', encoding='ascii')
        return SimpleNamespace(poll=lambda: 0, returncode=0)

    monkeypatch.setattr(media.subprocess, 'Popen', launch)
    info = client.get('/api/info').json()
    assert info['playback_transcode_default'] is True and info['transcode_height'] == 540
    assert info['max_play_seconds'] > 0 and info['max_export_seconds'] > 0
    event = client.post('/api/events', json=WINDOW).json()['event']
    response = client.post('/api/play', json=ISO | options)
    assert response.status_code == 200, response.text
    session = response.json()
    assert session['requested_start_ms'] == event['clip_start_ms'] == START
    assert session['requested_end_ms'] == event['clip_end_ms'] == START + 700
    assert session['end_position_ms'] - session['start_position_ms'] == 700
    assert session['transcode'] is expected
    assert session['allow_gaps'] is False
    assert session['has_gaps'] is False
    assert session['missing_intervals'] == []
    cmd, = commands
    if expected:
        assert 'libx264' in cmd and 'scale=-2:540' in cmd
    else:
        assert cmd[cmd.index('-c') + 1] == 'copy' and 'libx264' not in cmd
    assert client.get(session['playlist_url']).status_code == 200
    assert client.delete('/api/play/' + session['session_id']).status_code == 200


def test_export_iso_precision(client, recording):
    response = client.post('/api/exports', json=ISO | {'exact': True})
    assert response.status_code == 200, response.text
    job = response.json()
    assert (job['start_ms'], job['end_ms']) == (START, START + 700)
    assert job['exact'] and job['status'] == 'queued'
    assert job['actual_start_ms'] is job['actual_end_ms'] is None
    assert client.get('/api/exports/' + job['id']).json() == job


def test_export_revalidates_after_job_reservation(client, web, recording, monkeypatch):
    """Review R1: a source deleted after the first check must not leave a job."""
    calls = []
    real = web.resolve_range

    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) >= 2:
            raise media.RangeUnavailableError('source deleted during validation')
        return real(*args, **kwargs)

    monkeypatch.setattr(web, 'resolve_range', fail_second)
    response = client.post('/api/exports', json=ISO | {'exact': True})
    assert response.status_code == 409
    assert len(calls) == 2
    assert web.db.count_export_jobs() == 0
    assert web.db.pending_export_ranges() == []


def test_validating_export_reserves_its_source(client, web, recording):
    web.db.create_export_job(
        dict(camera_id='camera1', id='validating-job', start_ms=START,
             end_ms=START + 700, output_path=None, log_path=None),
        status='validating',
    )
    assert web.db.count_pending_exports() == 1
    assert web.db.pending_export_ranges() == [(START, START + 700)]
    assert web.db.has_queued_exports() is False


@pytest.mark.parametrize('endpoint', ['play', 'exports'])
def test_missing_media_and_empty_window(client, endpoint):
    url = '/api/' + endpoint
    assert client.post(url, json=ISO).status_code == 409
    assert client.post(url, json={'start': START, 'end': START}).status_code == 422
    # Playback has an explicit allow_gaps opt-in, but it never turns a range
    # without any recording into a successful session.
    if endpoint == 'play':
        assert client.post(url, json=ISO | {'allow_gaps': True}).status_code == 409
    else:
        # Exports do not accept or honor the playback-only option and remain strict.
        response = client.post(url, json=ISO | {'allow_gaps': True})
        assert response.status_code in (409, 422)


def test_play_allow_gaps_skips_and_reports_missing(client, web, tmp_path, monkeypatch):
    # Create two separate source files with a large gap between them.  The
    # shared ``recording`` fixture above intentionally stays unchanged.
    first = tmp_path / 'source-a.mp4'
    first.touch()
    second = tmp_path / 'source-b.mp4'
    second.touch()
    web.db.upsert_segment(dict(camera_id='camera1', path=str(first),
                               start_ms=START, end_ms=START + 3000,
                               duration_ms=3000, size_bytes=0,
                               mtime_ns=first.stat().st_mtime_ns,
                               keyframes_ms='[0]'))
    web.db.upsert_segment(dict(camera_id='camera1', path=str(second),
                               start_ms=START + 5000, end_ms=START + 8000,
                               duration_ms=3000, size_bytes=0,
                               mtime_ns=second.stat().st_mtime_ns,
                               keyframes_ms='[0]'))
    commands = []

    def launch(cmd, **kwargs):
        commands.append(cmd)
        Path(cmd[-1]).write_text('#EXTM3U\n#EXTINF:1.000,\nseg-000000.m4s\n', encoding='ascii')
        return SimpleNamespace(poll=lambda: 0, returncode=0)

    monkeypatch.setattr(media.subprocess, 'Popen', launch)
    payload = {'start': START, 'end': START + 6000}
    strict = client.post('/api/play', json=payload)
    assert strict.status_code == 409, strict.text
    assert 'missing' in strict.json()['detail']

    response = client.post('/api/play', json=payload | {'allow_gaps': True})
    assert response.status_code == 200, response.text
    session = response.json()
    assert session['allow_gaps'] is True
    assert session['has_gaps'] is True
    assert session['missing_intervals'] == [[START + 3000, START + 5000]]
    assert session['transcode'] is True
    assert session['end_position_ms'] - session['start_position_ms'] == 4000
    info = client.get('/api/play/' + session['session_id'])
    assert info.status_code == 200
    assert info.json()['allow_gaps'] is True
    assert info.json()['has_gaps'] is True
    assert info.json()['missing_intervals'] == session['missing_intervals']
    assert client.delete('/api/play/' + session['session_id']).status_code == 200

    # Fast/copy playback must also honor the opt-in while preserve the A/B
    # bounds and concat ordering.
    copy_response = client.post('/api/play', json={
        'start': START,
        'end': START + 6000,
        'transcode': False,
        'allow_gaps': True,
    })
    assert copy_response.status_code == 200, copy_response.text
    assert copy_response.json()['transcode'] is False
    assert len(commands) == 2


def test_post_play_passes_allow_gaps_to_session(client, web, monkeypatch):
    captured = {}

    def create_session(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(session_id='play-session-gaps')

    monkeypatch.setattr(web.hls_manager, 'create_session', create_session)
    monkeypatch.setattr(
        web.hls_manager,
        'info',
        lambda session_id: {
            'session_id': session_id,
            'transcode': False,
            'allow_gaps': True,
            'has_gaps': False,
            'missing_intervals': [],
        },
    )
    payload = {'start': START, 'end': START + 700, 'allow_gaps': True}
    response = client.post('/api/play', json=payload)
    assert response.status_code == 200
    assert captured['allow_gaps'] is True
    assert response.json()['allow_gaps'] is True


@pytest.mark.parametrize('web,configured', [({'API_TOKEN': ''}, False),
                                            ({'API_TOKEN': 'test-only'}, True)], indirect=['web'])
def test_event_token(client, web, configured):
    assert client.get('/api/info').json()['api_token_configured'] is configured
    if configured:
        for headers in ({}, {'Authorization': 'Bearer incorrect'}):
            assert client.post('/api/events', json=WINDOW, headers=headers).status_code == 401
        assert web.db.count_events() == 0
    headers = {'Authorization': 'Bearer test-only'} if configured else {}
    assert client.post('/api/events', json=WINDOW, headers=headers).status_code == 200
