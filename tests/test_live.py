"""Live preview: FFmpeg command, manager lifecycle and API mapping."""

from pathlib import Path

import pytest

from app import live
from app.config import ensure_directories, load_settings
from _api_helpers import client, web


class FakeProcess:
    def __init__(self, cmd):
        self.cmd = cmd
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.terminated = True
        self.returncode = -9


def _settings(monkeypatch, tmp_path, **extra):
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    monkeypatch.setenv('APP_ROLE', 'web')
    for key, value in extra.items():
        monkeypatch.setenv(key, value)
    settings = load_settings()
    ensure_directories(settings)
    return settings


def test_build_live_command_transcode(monkeypatch, tmp_path):
    settings = _settings(
        monkeypatch,
        tmp_path,
        LIVE_RTSP_URL='rtsp://example.test/live',
        LIVE_TRANSCODE='true',
        LIVE_HLS_SEGMENT_SECONDS='2',
        LIVE_HLS_LIST_SIZE='6',
        TRANSCODE_HEIGHT='720',
    )
    out = tmp_path / 'live' / 'session'
    cmd = live.build_live_command(settings, out)
    assert cmd[cmd.index('-i') + 1] == 'rtsp://example.test/live'
    assert 'libx264' in cmd and 'zerolatency' in cmd
    assert "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease" in cmd
    assert cmd[cmd.index('-hls_segment_type') + 1] == 'fmp4'
    assert cmd[cmd.index('-hls_time') + 1] == '2'
    assert cmd[cmd.index('-hls_list_size') + 1] == '6'
    assert '-hls_playlist_type' not in cmd  # live, not a finished VOD/event list
    assert '-hls_segment_filename' in cmd and cmd[-1] == str(out / 'index.m3u8')


def test_build_live_command_copy_mode(monkeypatch, tmp_path):
    settings = _settings(
        monkeypatch,
        tmp_path,
        LIVE_RTSP_URL='rtsp://example.test/live',
        LIVE_TRANSCODE='false',
    )
    cmd = live.build_live_command(settings, tmp_path / 'live' / 'session')
    assert cmd[cmd.index('-c') + 1] == 'copy'
    assert 'libx264' not in cmd


def test_build_live_command_requires_source(monkeypatch, tmp_path):
    settings = _settings(monkeypatch, tmp_path)
    with pytest.raises(live.LiveUnavailableError):
        live.build_live_command(settings, tmp_path / 'live' / 'session')


def test_live_manager_spawns_and_resolves_hls(monkeypatch, tmp_path):
    settings = _settings(
        monkeypatch,
        tmp_path,
        LIVE_RTSP_URL='rtsp://example.test/live',
        LIVE_TRANSCODE='true',
        LIVE_START_TIMEOUT_SECONDS='5',
    )
    processes = []

    def fake_popen(cmd, **kwargs):
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        (out.parent / 'index.m3u8').write_text(
            '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:2.0,\nseg-000000.m4s\n',
            encoding='ascii',
        )
        (out.parent / 'seg-000000.m4s').write_bytes(b'segment')
        proc = FakeProcess(cmd)
        processes.append(proc)
        return proc

    monkeypatch.setattr(live.subprocess, 'Popen', fake_popen)
    manager = live.LiveHlsManager(settings)
    manager.cleanup_startup()
    try:
        status = manager.ensure()
        assert status['active'] is True and status['transcode'] is True
        assert status['playlist_url'].endswith('/index.m3u8')
        session_id = status['session_id']
        playlist = manager.resolve_file(session_id, 'index.m3u8')
        assert playlist is not None and playlist.is_file()
        segment = manager.resolve_file(session_id, 'seg-000000.m4s')
        assert segment is not None and segment.read_bytes() == b'segment'
        assert manager.resolve_file('other-session', 'index.m3u8') is None
        assert manager.resolve_file(session_id, '../escape') is None
        assert len(processes) == 1
        # A second ensure while alive reuses the same FFmpeg session.
        again = manager.ensure()
        assert again['session_id'] == session_id and len(processes) == 1
    finally:
        manager.close_all()
    assert processes[0].terminated is True
    assert manager.status()['active'] is False


@pytest.mark.parametrize('web', [{'RTSP_URL': ''}], indirect=True)
def test_live_api_unavailable(client, web):
    status = client.get('/api/live')
    assert status.status_code == 200
    assert status.json()['available'] is False and status.json()['active'] is False
    response = client.post('/api/live/start')
    assert response.status_code == 503
    assert 'LIVE_RTSP_URL' in response.json()['detail']


def test_live_api_start_and_stop(client, web, monkeypatch):
    monkeypatch.setattr(
        web.live_manager,
        'ensure',
        lambda: {
            'available': True,
            'active': True,
            'session_id': 'live-session',
            'playlist_url': '/live/live-session/index.m3u8',
            'transcode': True,
            'started_at_ms': 1,
            'last_error': '',
        },
    )
    response = client.post('/api/live/start')
    assert response.status_code == 200
    assert response.json()['playlist_url'] == '/live/live-session/index.m3u8'
    assert client.delete('/api/live').json() == {'stopped': True}
