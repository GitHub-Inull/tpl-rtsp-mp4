"""P0-05 and P2: retryable event failures and thumbnail fallbacks."""
import pytest

from app import media
from app.probe import probe_media
from media_helpers import assert_manifest, assert_window, camera, decode, generate, manifests


def test_event_waits_until_next_segment_arrives(camera, manifests):
    camera.add(8)
    with pytest.raises(media.RangeUnavailableError) as error:
        camera.clip(10000, 14000)
    assert error.value.reason == 'end_uncovered'
    assert error.value.missing == [(12000, 14000)]
    assert not manifests and not camera.output.exists()
    camera.add(12)
    assert camera.clip(10000, 14000) == (10000, 14000)
    assert_manifest(manifests.pop(), [4000, 4000])
    assert_window(camera.output, 10000, 14000)


def test_event_rejects_even_a_short_tail_gap(camera, manifests):
    camera.add(8)
    with pytest.raises(media.RangeUnavailableError) as error:
        camera.clip(10000, 12200)
    assert error.value.missing == [(12000, 12200)]
    assert not manifests and not camera.output.exists()


def test_index_outlives_recording_partial_output_is_retryable(camera):
    path = camera.add(8)
    generate(path, 8, 3)  # Real file now ends 1s before the index says it does.
    with pytest.raises(media.IncompleteSourceError) as error:
        camera.clip(9000, 12000)
    exc = error.value
    assert isinstance(exc, media.RangeUnavailableError)
    assert exc.reason == 'incomplete_output'
    assert (exc.requested_start_ms, exc.requested_end_ms) == (9000, 12000)
    assert exc.actual_start_ms == 9000
    assert abs(exc.actual_end_ms - 11000) <= 50  # AAC packet rounding
    assert exc.missing == [(exc.actual_end_ms, 12000)]
    assert not camera.output.exists()


def test_audio_must_not_mask_missing_event_video(camera):
    path = camera.add(8, 2, audio_seconds=4)
    info = probe_media(camera.settings, path)
    assert info['video_duration_ms'] == 2000 and info['audio_duration_ms'] == 4000
    with pytest.raises(media.IncompleteSourceError):
        camera.clip(8000, 12000)
    assert not camera.output.exists()


def test_event_clip_copy_mode_start_preroll_maps_actual_start(camera, manifests):
    """Playback clips use stream-copy and report the keyframe preroll start."""
    camera.add(0, 4)  # keyframes at 0, 1000, 2000, 3000 ms
    actual_start, actual_end = camera.clip(1500, 3500, exact=False)
    assert actual_start == 1000
    assert actual_end == 3500
    assert manifests and "duration 4.000" in manifests[0]


@pytest.mark.parametrize('failures', [0, 1, 2])
def test_thumbnail_mjpeg_range_fallback(camera, monkeypatch, tmp_path, failures):
    camera.add(0)
    target = tmp_path / 'thumb.jpg'
    run = media._run_thumbnail_command
    commands = []

    def simulate_mjpeg_error(cmd, path):
        commands.append(cmd)
        if len(commands) <= failures:
            return False
        return run(cmd, path)

    monkeypatch.setattr(media, '_run_thumbnail_command', simulate_mjpeg_error)
    media.extract_thumbnail_from_segment(camera.settings, camera.db, 'cam', 3999, target, width=128)
    assert target.read_bytes().startswith(b'\xff\xd8')
    assert decode(target) == [3]
    if failures:
        assert 'yuvj420p' in commands[1]
    if failures == 2:
        assert 'png' in commands[2]
        assert commands[2][-1] == commands[3][commands[3].index('-i') + 1]
        assert not list(tmp_path.glob('*.png'))


def test_thumbnail_in_gap_is_retryable(camera, tmp_path):
    camera.add(0)
    with pytest.raises(media.RangeUnavailableError) as error:
        media.extract_thumbnail_from_segment(camera.settings, camera.db, 'cam', 4000, tmp_path / 'x.jpg')
    assert error.value.missing == [(4000, 4001)]
