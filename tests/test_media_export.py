"""P0-01/P0-05 and P2: export bounds, output verification, hard deadline."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import media
from app.probe import ProbeError, probe_media
from media_helpers import assert_manifest, assert_window, camera, manifests


@pytest.mark.parametrize('exact,actual_start', [(True, 2500), (False, 2000)])
def test_export_start_end_and_duration(camera, manifests, exact, actual_start):
    camera.add(0)
    camera.add(4, 3)
    assert camera.clip(2500, 6500, exact=exact) == (actual_start, 6500)
    assert_manifest(manifests.pop(), [4000, 3000])
    info = probe_media(camera.settings, camera.output)
    assert abs(info['duration_ms'] - (6500 - actual_start)) <= 100
    assert_window(camera.output, actual_start, 6500)


def test_fast_export_does_not_claim_missing_tail(camera):
    camera.add(0)
    start, end = camera.clip(1500, 4200, exact=False)
    info = probe_media(camera.settings, camera.output)
    assert start == 1000
    # Stream copy may hide part of a frame in the MP4 edit list.
    assert end == min(4000, start + info['duration_ms'])
    assert 3950 <= end <= 4000
    assert_window(camera.output, 1000, 4000)


@pytest.mark.parametrize('duration', [0, 3000, None])
def test_no_unverifiable_or_overlong_export(camera, monkeypatch, duration):
    camera.add(0)

    def probe(settings, path):
        assert path == camera.output and path.is_file()
        if duration is None:
            raise ProbeError('unreadable output')
        return {'duration_ms': duration}

    monkeypatch.setattr(media, 'probe_media', probe)
    with pytest.raises(media.OutputVerificationError):
        camera.clip(500, 2500)
    assert not camera.output.exists()


def test_sigkill_export_reports_likely_oom(camera, monkeypatch):
    camera.add(0)
    proc = Mock(stdout=[], returncode=-9)
    proc.wait.return_value = -9
    monkeypatch.setattr(
        media, 'subprocess',
        SimpleNamespace(Popen=Mock(return_value=proc), PIPE=-1),
    )
    with pytest.raises(media.MediaError) as error:
        camera.clip(0, 2000)
    message = str(error.value)
    assert 'code -9' in message
    assert 'out of memory' in message
    assert '720p' in message
    assert not camera.output.exists()


def test_clip_total_timeout_includes_planning(camera, monkeypatch):
    camera.add(0)
    # Simulate 7 seconds spent before FFmpeg starts. Trigger the real kill
    # callback synchronously, without sleeping for the configured 30 seconds.
    clock = Mock(side_effect=[100, 107])
    monkeypatch.setattr(media, 'time', SimpleNamespace(monotonic=clock))
    proc = Mock(stdout=[], returncode=-1)
    proc.wait.return_value = -1
    monkeypatch.setattr(media, 'subprocess', SimpleNamespace(Popen=Mock(return_value=proc), PIPE=-1))
    timer = Mock()

    def start_timer(interval, callback):
        assert interval == 23
        camera.output.write_bytes(b'partial')
        timer.start.side_effect = callback
        return timer

    monkeypatch.setattr(media, 'threading', SimpleNamespace(Event=media.threading.Event, Timer=start_timer))
    with pytest.raises(media.ClipTimeoutError) as error:
        camera.clip(0, 2000)
    assert error.value.timeout_seconds == 30
    proc.kill.assert_called_once()
    timer.cancel.assert_called_once()
    assert not camera.output.exists()
