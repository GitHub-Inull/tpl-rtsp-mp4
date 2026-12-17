"""P0-04/P0-05: index boundary snapping before strict event generation."""
import pytest

from app import media
from media_helpers import assert_window, camera


@pytest.mark.parametrize('delta', [2, 8, -11, -35, 100, -100])
def test_normalize_jitter_and_generate_exact_event(camera, delta):
    assert camera.settings.segment_boundary_snap_ms == 100
    camera.add(0)
    second = camera.add(4, shift=delta)
    if delta > 0:
        with pytest.raises(media.RangeUnavailableError) as error:
            media.resolve_range(camera.db, 'cam', 2000, 7500, exact=True)
        assert error.value.missing == [(4000, 4000 + delta)]

    # The incremental scan must include the predecessor ending before since_ms.
    assert camera.db.snap_segment_boundaries('cam', 100, since_ms=5000) == 1
    assert camera.db.snap_segment_boundaries('cam', 100) == 0
    row = camera.db.get_segment(str(second))
    assert (row['start_ms'], row['end_ms'], row['duration_ms']) == (4000, 8000, 4000)
    a, b = media.resolve_range(camera.db, 'cam', 2000, 7500, exact=True)
    assert a['end_ms'] == b['start_ms']
    assert camera.clip(2000, 7500) == (2000, 7500)
    assert_window(camera.output, 2000, 7500)


@pytest.mark.parametrize('delta', [101, 800, -101])
def test_real_discontinuity_not_normalized(camera, delta):
    camera.add(0)
    second = camera.add(4, shift=delta)
    assert camera.db.snap_segment_boundaries('cam', 100) == 0
    row = camera.db.get_segment(str(second))
    assert (row['start_ms'], row['end_ms']) == (4000 + delta, 8000 + delta)
    if delta > 0:
        with pytest.raises(media.RangeUnavailableError) as error:
            camera.clip(2000, 7500)
        assert error.value.missing == [(4000, 4000 + delta)]
        assert not camera.output.exists()
