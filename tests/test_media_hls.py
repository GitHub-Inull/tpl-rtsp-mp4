"""P0-01/P2: HLS seeks, GOP, explicit overrides and bounded startup."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import media
from app.config import load_settings
from media_helpers import assert_manifest, assert_window, camera, decode


@pytest.mark.parametrize('default,requested,expected', [
    (True, False, False), (False, True, True), (True, None, True), (False, None, False),
])
def test_playback_override_and_transcode_keyframe_grid(camera, monkeypatch, default, requested, expected):
    monkeypatch.setenv('PLAYBACK_TRANSCODE', str(int(default)))
    camera.settings = load_settings()
    camera.add(0)
    camera.add(4)
    with camera.hls(1500, 7500, requested) as session:
        assert session.transcode is expected
        args = session.process.args
        assert args.index('-ss') < args.index('-i')
        assert_manifest((session.directory / 'concat.txt').read_text('utf-8'), [4000, 4000])
        if expected:
            assert args[args.index('-force_key_frames') + 1] == 'expr:gte(t,n_forced*2)'
            playlist = session.playlist_path.read_text('utf-8')
            durations = [float(line.split(':')[1].split(',')[0])
                         for line in playlist.splitlines() if line.startswith('#EXTINF:')]
            assert len(durations) >= 3
            assert all(0 < t <= 2.05 for t in durations)
            assert_window(session.playlist_path, 1500, 7500, tail=True)
        else:
            assert args[args.index('-c') + 1] == 'copy'
            assert_window(session.playlist_path, 1000, 7500, tail=True)


@pytest.mark.parametrize('transcode,limit', [(False, 10), (True, 15)])
def test_hls_timeout_terminates_and_releases_slot(camera, monkeypatch, transcode, limit):
    camera.add(0)
    manager = media.HlsManager(camera.settings, camera.db)
    proc = Mock()
    proc.poll.return_value = None
    monkeypatch.setattr(media, 'subprocess', SimpleNamespace(Popen=Mock(return_value=proc), DEVNULL=-3))
    # One simulated polling interval per second. Exhaustion fails rather than hangs.
    clock = Mock(side_effect=range(25))
    monkeypatch.setattr(media, 'time', SimpleNamespace(monotonic=clock, sleep=Mock()))
    with pytest.raises(media.HlsTimeoutError) as error:
        manager.create_session(camera_id='cam', start_ms=0, end_ms=3000, transcode=transcode)
    assert error.value.timeout_seconds == limit
    assert media.time.sleep.call_count == limit - 1
    proc.terminate.assert_called_once()
    proc.wait.assert_called_once_with(timeout=3)
    assert manager._creating == 0 and not manager._sessions
    assert not list(camera.settings.hls_dir.iterdir())


def test_hevc_bframes_hls_transcode(camera):
    camera.add(4, codec='hevc_bframes')
    with camera.hls(5500, 7000, True) as session:
        assert session.media_start_ms == 5500
        assert_window(session.playlist_path, 5500, 7000, tail=True)


def test_hevc_bframes_hls_copy_starts_on_keyframe(camera):
    camera.add(4, codec='hevc_bframes')
    with camera.hls(5500, 7000, False) as session:
        assert session.media_start_ms == 5000
        assert decode(session.playlist_path)[0] == 5


@pytest.mark.xfail(
    reason='P0-01: HEVC B-frame HLS copy can delay transitions by 250 ms on FFmpeg git',
    raises=AssertionError, strict=False,  # Build-dependent; other FFmpeg versions may align.
)
def test_hevc_bframes_hls_copy_color_transition(camera):
    camera.add(4, codec='hevc_bframes')
    with camera.hls(5500, 7000, False) as session:
        frames = decode(session.playlist_path)
        assert abs(frames.index(6) * 50 - 1000) <= 100
