"""P0-01: decoded pixels, not the requested timestamps, identify A and B."""
import pytest

from app.utils import ffconcat_text
from media_helpers import assert_manifest, assert_window, camera, decode


def test_ffconcat_millisecond_precision():
    text = ffconcat_text([('first.mp4', 300120), {'path': 'last.mp4', 'duration_ms': 299960}])
    assert text.splitlines() == [
        'ffconcat version 1.0', "file 'first.mp4'", 'duration 300.120',
        "file 'last.mp4'", 'duration 299.960',
    ]


@pytest.mark.parametrize('codec', ['h264', 'hevc'])
def test_input_seek_across_four_files(camera, codec, tmp_path):
    # Seek on the entire concat input, not just a preselected single file.
    entries = []
    for second in (0, 4, 8, 12):
        path = camera.add(second, codec=codec)
        entries.append((path, camera.db.get_segment(str(path))['duration_ms']))
    playlist = tmp_path / 'all.ffconcat'
    playlist.write_text(ffconcat_text(entries), encoding='utf-8')
    for second in (5, 9, 13):
        frames = decode(playlist, '-f', 'concat', '-safe', '0', '-ss', f'{second}.5')
        assert frames[:10] == [second] * 10
        assert frames[10:30] == [second + 1] * 20


@pytest.mark.parametrize('codec', ['h264', 'hevc'])
@pytest.mark.parametrize('start', [5500, 9500, 13500])
def test_cross_file_seek_in_every_output(camera, codec, start):
    base = start // 1000 - 1
    camera.add(base, 2, codec=codec)
    camera.add(base + 2, 2, codec=codec)
    end = start + 2000
    for exact in (False, True):
        actual = start if exact else start - 500
        assert camera.clip(start, end, exact=exact) == (actual, end)
        assert_window(camera.output, actual, end)
        with camera.hls(start, end, transcode=exact) as session:
            assert (session.media_start_ms, session.media_end_ms) == (actual, end)
            assert session.start_position_ms == start - actual
            assert session.end_position_ms == end - actual
            assert_manifest((session.directory / 'concat.txt').read_text('utf-8'), [2000, 2000])
            assert_window(session.playlist_path, actual, end, tail=True)
