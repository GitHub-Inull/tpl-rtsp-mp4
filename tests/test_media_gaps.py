"""P0-04: map wall time to compressed gaps and bounded repeated content."""
import pytest

from app import media
from app.probe import probe_media
from media_helpers import assert_manifest, assert_window, camera, decode, manifests


@pytest.mark.parametrize('gap', [501, 2000])
def test_reject_gaps_before_encoding(camera, gap):
    assert camera.settings.range_gap_tolerance_ms == media.gap_tolerance_ms() == 500
    camera.add(0, 6)
    camera.add(6, shift=gap)
    missing = [(6000, 6000 + gap)]
    for exact in (False, True):
        with pytest.raises(media.RangeUnavailableError) as error:
            camera.clip(4000, 10000, exact=exact)
        assert error.value.reason == 'gap'
        assert error.value.missing == missing
        assert not camera.output.exists() and not camera.output.with_suffix('.log').exists()
    with pytest.raises(media.RangeUnavailableError) as error:
        with camera.hls(4000, 10000):
            pytest.fail('unexpected HLS output')
    assert error.value.missing == missing
    with pytest.raises(media.RangeUnavailableError) as error:
        media.resolve_range(camera.db, 'cam', 4000, 13000)
    assert error.value.missing == missing + [(10000 + gap, 13000)]


@pytest.mark.parametrize('gap', [200, 500])
def test_tolerated_gap_compresses_play_time_only(camera, gap):
    camera.add(0)
    camera.add(4, shift=gap)
    end = 6500 + gap
    with pytest.raises(media.RangeUnavailableError) as error:
        camera.clip(1500, end)
    assert error.value.missing == [(4000, 4000 + gap)]
    assert camera.clip(1500, end, exact=False) == (1000, end)
    # B's first colour is labelled 4 even though its wall start is 4s + gap.
    assert_window(camera.output, 1000, 6500)
    with camera.hls(1500, end) as session:
        assert session.missing_intervals == [(4000, 4000 + gap)]
        assert (session.media_start_ms, session.media_end_ms) == (1000, end)
        assert (session.start_position_ms, session.end_position_ms) == (500, 5500)
        assert_window(session.playlist_path, 1000, 6500, tail=True)


def test_trim_earlier_tail_and_drop_nested_recording(camera, manifests):
    camera.add(0, 5)
    camera.add(1, 2)
    camera.add(4)
    plan = media.build_plan(camera.db, 'cam', 1000, 7000)
    assert [(p.seg_start_ms, p.play_end_ms) for p in plan.pieces] == [(0, 4000), (4000, 8000)]
    assert plan.pieces[0].wants_trim
    def check_trim(text):
        # Stream-copy retains the last complete AAC packet. The manifests
        # fixture additionally checks both entries against FFprobe exactly.
        trimmed_ms = round(float(text.splitlines()[2].split()[1]) * 1000)
        assert 4000 <= trimmed_ms <= 4025
        assert_manifest(text, [trimmed_ms, 4000])
        return trimmed_ms

    for exact in (True, False):
        assert camera.clip(1000, 7000, exact=exact) == (1000, 7000)
        check_trim(manifests.pop())
        assert_window(camera.output, 1000, 7000)
    with camera.hls(1000, 7000) as session:
        trimmed_ms = check_trim(manifests.pop())
        assert session.end_position_ms == trimmed_ms + 2000
        assert_window(session.playlist_path, 1000, 7000, tail=True)


def test_small_overlap_bounded_and_start_inside_uses_later_file(camera):
    camera.add(0)
    camera.add(4, shift=-300)
    plan = media.build_plan(camera.db, 'cam', 1000, 6700)
    assert not any(p.wants_trim for p in plan.pieces)
    assert camera.clip(1000, 6700) == (1000, 6700)
    assert probe_media(camera.settings, camera.output)['duration_ms'] == 6000
    assert_window(camera.output, 1000, 7000)
    with camera.hls(1000, 6700) as session:
        assert session.end_position_ms == 6000
        assert session.media_end_ms == 6700
    assert camera.clip(3800, 5700) == (3800, 5700)
    assert decode(camera.output)[0] == 4
    assert_window(camera.output, 4100, 6000)


def test_allow_gaps_skips_large_gap_and_reports_missing(camera):
    camera.add(0, 4)
    camera.add(6, 4)
    plan = media.build_plan(camera.db, 'cam', 1000, 9000, allow_gaps=True)
    assert plan.missing == [(4000, 6000)]
    assert [(piece.seg_start_ms, piece.seg_end_ms) for piece in plan.pieces] == [
        (0, 4000),
        (6000, 10000),
    ]

    # The explicit opt-in applies to the playback plan, while exact validation
    # and the default behavior continue to reject the same gap.
    with pytest.raises(media.RangeUnavailableError):
        media.build_plan(camera.db, 'cam', 1000, 9000)
    with pytest.raises(media.RangeUnavailableError):
        media.build_plan(camera.db, 'cam', 1000, 9000, allow_gaps=True, exact=True)
    with pytest.raises(media.RangeUnavailableError):
        camera.clip(1000, 9000, exact=True)

    with camera.hls(1000, 9000, allow_gaps=True) as session:
        assert session.allow_gaps is True
        assert session.has_gaps is True
        assert session.missing_intervals == [(4000, 6000)]
        # The concat timeline skips the missing wall-clock interval.
        assert session.media_start_ms == 1000
        assert session.media_end_ms == 9000
        assert (session.start_position_ms, session.end_position_ms) == (0, 6000)
        # The output is the compressed play timeline: segment A (1-4s), then
        # segment B (6-9s) directly after it, with the gap skipped.
        frames = decode(session.playlist_path)
        # HLS may include up to its post-roll tail; the middle must jump from
        # segment A directly to segment B without a wall-clock 6s wait.
        assert len(frames) >= 110
        assert 1 in frames[:60] and 6 in frames[40:100]
        assert 6 not in frames[:30]


def test_allow_gaps_still_requires_some_coverage(camera, manifests):
    camera.add(0, 4)
    with pytest.raises(media.RangeUnavailableError) as error:
        media.build_plan(camera.db, 'cam', 5000, 8000, allow_gaps=True)
    assert error.value.reason == 'no_recordings'
    assert error.value.missing == [(5000, 8000)]
    # The first piece of a partially covered request is still available to
    # play, with both the head and tail gaps reported.
    plan = media.build_plan(camera.db, 'cam', 1000, 6000, allow_gaps=True)
    assert plan.missing == [(4000, 6000)]
    with camera.hls(1000, 6000, allow_gaps=True) as session:
        assert session.missing_intervals == [(4000, 6000)]
        assert session.end_position_ms == 3000


def test_deleted_source_is_not_coverage(camera):
    camera.add(0).unlink()
    with pytest.raises(media.RangeUnavailableError) as error:
        camera.clip(1000, 3000)
    assert error.value.reason == 'no_recordings'
    assert error.value.missing == [(1000, 3000)]
