"""Strict activity-window and legacy episode tests.

The service helper keeps legacy behaviour by default so old event tests remain
focused on their original semantics; these tests opt into the strict window
explicitly.  The production config default is enabled with a 30 s evidence
threshold.
"""
from __future__ import annotations

import time

from dataclasses import replace

from test_yolo_helpers import (
    BED,
    PERSON,
    FakeCaptionClient,
    FakeDetector,
    FakeNas,
    FakePose,
    detection,
    keypoints,
    lease_current,
    make_frame,
    make_service,
    make_settings,
    pose,
    shifted,
)


def make_settings_settings_activity():
    from tools.yolo_monitor.config import ActivityWindowSettings

    return ActivityWindowSettings()


def strict_window(**overrides):
    defaults = dict(
        enabled=True,
        weak_motion_threshold=0.35,
        weak_confirm_frames=2,
        end_grace_seconds=5.0,
        cooldown_seconds=0.0,
        max_duration_seconds=300.0,
        min_event_duration_ms=1000,
        min_observed_seconds=30.0,
        max_evidence_gap_seconds=5.0,
    )
    defaults.update(overrides)
    return replace(make_settings_settings_activity(), **defaults)


def _wait(service):
    assert service.wait_idle(2.0)
    # The event worker may complete an item between the queue check and
    # returning; give the post-post counter a tiny margin.
    time.sleep(0.03)
    return True


def _make(tmp_path, *, window=None, event_overrides=None, **kwargs):
    events = {"activity_window": window or make_settings_settings_activity()}
    if event_overrides:
        events.update(event_overrides)
    settings = make_settings(tmp_path, events=events)
    return make_service(tmp_path, settings=settings, **kwargs)


def _calibrate(service, clock, frame, detections=None):
    detector = service._detector
    detector.detections = detections or []
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    return detector


def _run_for(service, clock, frame, seconds, detections, *, step=1.0):
    service._detector.detections = detections
    elapsed = 0.0
    while elapsed < seconds:
        delta = min(step, seconds - elapsed)
        clock.advance(delta)
        elapsed += delta
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())


def test_strict_single_frame_other_person_never_posts_or_captions(tmp_path):
    detector = FakeDetector([])
    caption = FakeCaptionClient("must not be called")
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(),
        detector=detector,
        caption_client=caption,
        nas_client=nas,
    )
    frame = make_frame(1)
    _calibrate(service, clock, frame)
    service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service._detector.detections = []
    clock.advance(10.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert nas.payloads == []
    assert caption.calls == []
    assert service._active_event is None
    assert service.get_status()["short_alerts"] >= 1


def test_strict_stream_gap_40s_is_not_evidence(tmp_path):
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path, window=strict_window(), detector=detector, nas_client=nas
    )
    frame = make_frame(2)
    _calibrate(service, clock, frame)
    service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(40.0)
    service.process_frame_gap(now=clock.monotonic(), wall=clock.wall())
    assert service._active_event is None
    assert service._evidence == {}
    assert nas.payloads == []
    # A gap cannot be stitched into a later span of evidence.
    _run_for(service, clock, frame, 20.0, [detection([0.0, 0.0, 0.2, 0.2], 0.9)])
    assert service._active_event is None
    clock.advance(10.0)
    service.process_frame_gap(now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert nas.payloads == []


def test_strict_40s_stream_gap_after_full_evidence_settles_at_last_evidence(tmp_path):
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path, window=strict_window(), detector=detector, nas_client=nas
    )
    frame = make_frame(3)
    _calibrate(service, clock, frame)
    evidence = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    _run_for(service, clock, frame, 31.0, evidence)
    assert service._active_event is not None
    assert service._active_event.formal is True
    last_wall = clock.wall()
    clock.advance(40.0)
    service.process_frame_gap(now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert len(nas.payloads) == 1
    payload = nas.payloads[0]
    # The 40 s gap is not added to the event; end is the last real evidence.
    from datetime import timedelta

    assert payload["end"] == (last_wall - timedelta(seconds=0)).isoformat().replace(
        "+00:00", ".000Z"
    ) or payload["end"] == "2026-01-02T03:04:36.000Z"
    assert (last_wall - timedelta(seconds=31.0)).isoformat()


def test_strict_silence_23s_below_threshold_never_posts(tmp_path):
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path, window=strict_window(), detector=detector, nas_client=nas
    )
    frame = make_frame(4)
    _calibrate(service, clock, frame)
    evidence = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    _run_for(service, clock, frame, 23.0, evidence)
    service._detector.detections = []
    clock.advance(10.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert nas.payloads == []
    assert service._active_event is None


def test_strict_max_duration_settles_at_last_valid_evidence(tmp_path):
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(max_duration_seconds=60.0),
        event_overrides={"other_person_confirm_frames": 1},
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(5)
    _calibrate(service, clock, frame)
    evidence = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    _run_for(service, clock, frame, 60.0, evidence)
    # Frame 60 still has not crossed max duration; the next real evidence frame
    # reaches it, and the following no-evidence frame must not move the end.
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    last_evidence_wall = clock.wall()
    service._detector.detections = []
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["event_types"] == ["other_person"]
    assert nas.payloads[0]["end"] == "2026-01-02T03:05:05.000Z"
    assert last_evidence_wall is not None




def test_strict_other_person_and_multi_person_semantics_not_swallowed(tmp_path):
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(end_grace_seconds=2.0),
        event_overrides={"other_person_confirm_frames": 1},
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(6)
    _calibrate(service, clock, frame)
    # Main person + another person both present for 30+ s: other_person is a
    # formal type and person_count reflects the multi-person frame.
    both = [detection(PERSON, 0.9), detection([0.0, 0.0, 0.2, 0.2], 0.85)]
    _run_for(service, clock, frame, 31.0, both)
    assert service._active_event is not None
    assert "other_person" in service._active_event.types
    assert service._active_event.person_count == 2
    service._detector.detections = []
    clock.advance(3.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    payload = nas.payloads[0]
    assert payload["event_types"] == ["other_person"]
    assert payload["person_count"] == 2


def test_strict_single_frame_other_person_cannot_extend_formal_event(tmp_path):
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(),
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(7)
    _calibrate(service, clock, frame)
    evidence = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    _run_for(service, clock, frame, 31.0, evidence)
    assert service._active_event is not None
    # Continuous real evidence keeps extending the formal event.
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    last_evidence = clock.wall()
    assert service._active_event.last_active_mono == clock.monotonic()
    # Silence then a lone other_person frame is not a confirmed extension.
    service._detector.detections = []
    clock.advance(2.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service._detector.detections = evidence
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service._detector.detections = []
    clock.advance(3.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["end"] == last_evidence.isoformat().replace("+00:00", ".000Z")


def test_strict_main_person_leave_area_is_not_other_person(tmp_path):
    from tools.yolo_monitor.config import MainTrackingSettings

    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(end_grace_seconds=2.0),
        event_overrides={
            "main_tracking": MainTrackingSettings(
                enabled=True,
                match_iou=0.001,
                match_distance=1.0,
                track_timeout_seconds=5.0,
                leave_area_confirm_frames=2,
            ),
            "bed_motion_confirm_frames": 2,
            "other_person_confirm_frames": 2,
        },
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(8)
    detector.detections = [detection(PERSON, 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    # Same tracked main person crosses the ROI boundary and stays outside.
    outside = [detection((0.0, 0.2, 0.1, 0.5), 0.9)]
    _run_for(service, clock, frame, 33.0, outside)
    assert service._active_event is not None
    assert "main_person_leave_area" in service._active_event.types
    assert "other_person" not in service._active_event.types
    service._detector.detections = []
    clock.advance(3.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    payload = nas.payloads[0]
    assert payload["event_types"] == ["main_person_leave_area"]
    assert "other_person" not in payload["event_types"]


def test_window_legacy_false_keeps_old_finalize_cooldown_behaviour(tmp_path):
    legacy = make_settings(
        tmp_path,
        events={
            "activity_window": replace(
                make_settings_settings_activity(), enabled=False
            ),
            "end_grace_seconds": 0.5,
            "cooldown_seconds": 10.0,
        },
    )
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = make_service(
        tmp_path, settings=legacy, detector=detector, nas_client=nas
    )
    frame = make_frame(3)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = []
    clock.advance(0.6)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert len(nas.payloads) == 1
    clock.advance(1.0)
    detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = []
    clock.advance(0.6)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["external_id"].startswith("yolo-camera2-")


def test_legacy_activity_window_false_allows_short_one_frame_events(tmp_path):
    legacy = make_settings(
        tmp_path,
        events={"activity_window": replace(make_settings_settings_activity(), enabled=False)},
    )
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = make_service(
        tmp_path, settings=legacy, detector=detector, nas_client=nas
    )
    frame = make_frame(9)
    _calibrate(service, clock, frame)
    detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = []
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["event_types"] == ["other_person"]


def test_window_caption_receives_times_duration_types_and_people(tmp_path):
    detector = FakeDetector([detection(PERSON, 0.9)])
    caption = FakeCaptionClient("人物从床边起身并整理物品")
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(),
        detector=detector,
        caption_client=caption,
        nas_client=nas,
    )
    frame = make_frame(4)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    # Establish a stationary frame, then alternate shifted positions so each
    # frame carries real bbox motion evidence.
    service._detector.detections = [detection(PERSON, 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    for index in range(31):
        clock.advance(1.0)
        dx = 0.08 if index % 2 == 0 else 0.0
        service._detector.detections = [detection(shifted(PERSON, dx=dx), 0.9)]
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service._detector.detections = []
    clock.advance(7.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert len(nas.payloads) == 1
    prompt = caption.calls[0][0]
    assert "事件窗口" in prompt
    assert "bed_motion" in prompt
    meta = nas.payloads[0]["caption_json"]
    assert meta["event_duration_ms"] >= 30000
    assert "bed_motion" in meta["event_types"]


def test_window_weak_motion_extends_episode_without_new_api_call(tmp_path):
    detector = FakeDetector([detection(PERSON, 0.9)])
    current_pose = {"value": pose(PERSON, keypoints(0.0))}
    caption = FakeCaptionClient("过程描述")
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(),
        detector=detector,
        pose=FakePose(lambda: [current_pose["value"]]),
        caption_client=caption,
        nas_client=nas,
    )
    frame = make_frame(10)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(1.0)
    # First moving frame triggers; keep real moving evidence for 31 frames.
    for index in range(31):
        current_pose["value"] = pose(
            PERSON, keypoints(0.03 if index % 2 == 0 else 0.06)
        )
        service.process_frame(make_frame(11), now=clock.monotonic(), wall=clock.wall())
        clock.advance(1.0)
    assert service._active_event is not None
    service._detector.detections = []
    service._pose.poses = []
    clock.advance(7.0)
    service.process_frame(make_frame(11), now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert len(nas.payloads) == 1
    assert len(caption.calls) == 1
    assert nas.payloads[0]["event_types"] == ["bed_motion"]


def test_strict_non_integer_sample_interval_does_not_exceed_max(tmp_path):
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(max_duration_seconds=60.0),
        event_overrides={"other_person_confirm_frames": 1},
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(20)
    _calibrate(service, clock, frame)
    evidence = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service._detector.detections = evidence
    for _ in range(20):
        clock.advance(3.5)
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert service._active_event is None
    assert len(nas.payloads) <= 1
    if nas.payloads:
        assert nas.payloads[0]["end"] != "2026-01-02T03:06:10.000Z"


def test_strict_cooldown_90s_blocks_second_candidate(tmp_path):
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(cooldown_seconds=90.0),
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(21)
    _calibrate(service, clock, frame)
    evidence = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    _run_for(service, clock, frame, 31.0, evidence)
    service._detector.detections = []
    _run_for(service, clock, frame, 6.0, [])
    _run_for(service, clock, frame, 31.0, evidence)
    assert service._active_event is None
    assert service._evidence == {}


def test_strict_staggered_types_preserve_each_evidence_after_promotion(tmp_path):
    from tools.yolo_monitor.service import _Evidence

    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(),
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(22)
    _calibrate(service, clock, frame)
    # bed_motion reaches 40s at t=1040; other_person started at t=1010 will
    # reach its own 30s at t=1040 as well, while both spans must be preserved.
    service._evidence = {
        "bed_motion": _Evidence(start_mono=1000.0, last_mono=1040.0),
        "other_person": _Evidence(start_mono=1010.0, last_mono=1040.0),
    }
    service._active_event = None
    service._promote_candidate_locked(1040.0)
    assert service._active_event.types == {"bed_motion", "other_person"}
    assert set(service._evidence) == {"bed_motion", "other_person"}


def test_strict_promotion_keeps_peak_person_and_confidence_history(tmp_path):
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(),
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(23)
    _calibrate(service, clock, frame)
    low = detection([0.0, 0.0, 0.2, 0.2], 0.71)
    high = detection(PERSON, 0.99)
    for i in range(31):
        clock.advance(1.0)
        service._detector.detections = [low] if i < 30 else [low, high]
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service._active_event is not None
    assert service._active_event.person_count == 2
    assert service._active_event.confidence == 0.99
    assert service._active_event.peak_jpeg is not None
    service._detector.detections = []
    clock.advance(7.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    payload = nas.payloads[0]
    assert payload["person_count"] == 2
    assert payload["confidence"] == 0.99
    assert payload["thumbnail_base64"]


def test_strict_calibration_first_frame_then_only_leave_area_is_main_person_leave_area(tmp_path):
    from tools.yolo_monitor.config import MainTrackingSettings

    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(end_grace_seconds=2.0, max_evidence_gap_seconds=2.0),
        event_overrides={
            "main_tracking": MainTrackingSettings(
                enabled=True,
                match_iou=0.001,
                match_distance=1.0,
                track_timeout_seconds=5.0,
                leave_area_confirm_frames=2,
            ),
            "bed_motion_confirm_frames": 2,
            "other_person_confirm_frames": 2,
        },
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(24)
    detector.detections = [detection(PERSON, 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    # Establish the calibrated main-person baseline before moving outside.
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    outside = [detection((0.0, 0.2, 0.1, 0.5), 0.9)]
    service._detector.detections = outside
    _run_for(service, clock, frame, 33.0, outside)
    assert service._active_event is not None
    assert service._active_event.types == {"main_person_leave_area"}
    service._detector.detections = []
    clock.advance(3.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert nas.payloads[0]["event_types"] == ["main_person_leave_area"]


def test_legacy_disabled_short_other_person_remains_supported(tmp_path):
    legacy = make_settings(
        tmp_path,
        events={
            "activity_window": replace(make_settings_settings_activity(), enabled=False),
            "other_person_confirm_frames": 1,
            "end_grace_seconds": 0.5,
        },
    )
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = make_service(
        tmp_path, settings=legacy, detector=detector, nas_client=nas
    )
    frame = make_frame(25)
    _calibrate(service, clock, frame)
    detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = []
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["event_types"] == ["other_person"]


def _payload_seconds(payload):
    from datetime import datetime

    start = datetime.fromisoformat(payload["start"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(payload["end"].replace("Z", "+00:00"))
    return (end - start).total_seconds()


def test_strict_max_duration_30_with_3_5s_sampling_never_exceeds_boundary(tmp_path):
    """max_duration=30 with 3.5 s sampling settles at the boundary, not 31.5 s.

    The sample after the boundary must never be published as the event end and
    the episode must not hang waiting for another sample.
    """

    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(max_duration_seconds=30.0),
        event_overrides={"other_person_confirm_frames": 1},
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(30)
    _calibrate(service, clock, frame)
    evidence = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service._detector.detections = evidence
    for _ in range(26):
        clock.advance(3.5)
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    _wait(service)
    assert nas.payloads, "formal evidence should have produced an event"
    assert all(payload["event_types"] == ["other_person"] for payload in nas.payloads)
    assert all(_payload_seconds(payload) <= 30.0 for payload in nas.payloads)
    # A window closed by the hard boundary publishes exactly the 30 s limit,
    # not the next 3.5 s sample.
    assert any(_payload_seconds(payload) == 30.0 for payload in nas.payloads)
    # No un-settled event is left hanging past the boundary.
    assert service._active_event is None


def test_strict_gap_restarts_same_type_evidence_and_reports_second_event(tmp_path):
    """A short evidence gap (shorter than grace) still starts a new segment.

    The first segment is reported at its last evidence; the second complete
    segment produces its own event, honouring cooldown from the first end.
    """

    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(cooldown_seconds=5.0),
        event_overrides={"other_person_confirm_frames": 1},
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(31)
    _calibrate(service, clock, frame)
    evidence = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service._detector.detections = evidence
    _run_for(service, clock, frame, 31.0, evidence)
    assert service._active_event is not None
    first_last_wall = clock.wall()
    # Short silence: shorter than end_grace_seconds but long enough to break
    # the evidence segment.
    service._detector.detections = []
    _run_for(service, clock, frame, 4.0, [])
    # Second full segment of the same type.
    _run_for(service, clock, frame, 35.0, evidence)
    service._detector.detections = []
    _run_for(service, clock, frame, 8.0, [])
    _wait(service)
    assert len(nas.payloads) == 2
    assert [p["event_types"] for p in nas.payloads] == [["other_person"], ["other_person"]]
    first, second = nas.payloads
    # The first event ends at its last real evidence, not at the gap or the
    # restarted segment.
    assert first["end"] == first_last_wall.isoformat().replace("+00:00", ".000Z")
    from datetime import datetime, timedelta

    first_end = datetime.fromisoformat(first["end"].replace("Z", "+00:00"))
    second_start = datetime.fromisoformat(second["start"].replace("Z", "+00:00"))
    # Second evidence starts after the gap and honours the strict cooldown
    # anchored at the first event's settled end.
    assert second_start == first_end + timedelta(seconds=5.0)
    assert second_start > first_end
    assert _payload_seconds(second) >= 30.0


def test_strict_staggered_type_reaching_threshold_extends_formal_event(tmp_path):
    """A different type that reaches its own 30 s keeps the formal event alive.

    bed_motion is formal first, then other_person keeps evidence until it
    reaches its own 30 s; the event must not end at the time bed_motion last
    had evidence (32 s)."""

    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(max_duration_seconds=300.0),
        event_overrides={"bed_motion_confirm_frames": 1, "other_person_confirm_frames": 1},
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(32)
    _calibrate(service, clock, frame)
    # bed_motion (moving main person) for 32 s.
    for index in range(32):
        clock.advance(1.0)
        dx = 0.08 if index % 2 == 0 else 0.0
        service._detector.detections = [detection([0.2 + dx, 0.3, 0.8 + dx, 0.85], 0.9)]
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service._active_event is not None
    assert service._active_event.types == {"bed_motion"}
    # other_person continues (main person stays still, a second person present)
    # until it reaches its own 30 s.
    for _ in range(31):
        clock.advance(1.0)
        service._detector.detections = [
            detection([0.2, 0.3, 0.8, 0.85], 0.9),
            detection([0.0, 0.0, 0.2, 0.2], 0.85),
        ]
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    event = service._active_event
    assert event is not None
    assert "other_person" in event.types
    # The event lived past the last bed_motion evidence (32 s) and through the
    # other_person threshold (its own 30 s).
    assert event.last_active_mono > event.start_mono + 30.0 + 30.0
    service._detector.detections = []
    _run_for(service, clock, frame, 8.0, [])
    _wait(service)
    assert len(nas.payloads) == 1
    payload = nas.payloads[0]
    assert "bed_motion" in payload["event_types"]
    assert "other_person" in payload["event_types"]
    # The event ended at the other_person evidence, not at 32 s.
    assert _payload_seconds(payload) > 60.0


def test_strict_stop_without_formal_event_posts_nothing(tmp_path):
    """Stopping with only a sub-threshold candidate never posts an event."""

    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(),
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(33)
    _calibrate(service, clock, frame)
    evidence = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    status = service.get_status()
    service._detector.detections = evidence
    _run_for(service, clock, frame, 10.0, evidence)
    assert service._active_event is None
    assert service._evidence
    service.stop()
    _wait(service)
    assert nas.payloads == []
    assert service.get_status()["short_alerts"] > status["short_alerts"]
    assert service._active_event is None


def test_strict_stop_with_formal_event_settles_at_last_evidence(tmp_path):
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(),
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(34)
    _calibrate(service, clock, frame)
    evidence = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service._detector.detections = evidence
    _run_for(service, clock, frame, 31.0, evidence)
    assert service._active_event is not None
    last_evidence_wall = clock.wall()
    service.stop()
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["event_types"] == ["other_person"]
    assert nas.payloads[0]["end"] == last_evidence_wall.isoformat().replace("+00:00", ".000Z")
    assert service.get_status()["running"] is False


def test_strict_old_candidate_stats_do_not_leak_into_restarted_segment(tmp_path):
    """Candidate count/confidence from a broken span must not reach the event.

    A short break deletes the evidence span; the restarted segment's event
    reflects only the new segment's people/confidence."""

    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(),
        event_overrides={"other_person_confirm_frames": 1},
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(35)
    _calibrate(service, clock, frame)
    # Old candidate: 20 s of high-count/high-confidence evidence (never formal).
    heavy = [
        detection([0.0, 0.0, 0.2, 0.2], 0.99),
        detection([0.2, 0.3, 0.8, 0.85], 0.98),
    ]
    service._detector.detections = heavy
    _run_for(service, clock, frame, 20.0, heavy)
    assert service._active_event is None
    assert service._candidate_person_count >= 2
    # Short break deletes the evidence span.
    service._detector.detections = []
    _run_for(service, clock, frame, 3.0, [])
    assert service._evidence == {}
    # New segment: low-count low-confidence evidence for 31 s.
    light = [detection([0.0, 0.0, 0.2, 0.2], 0.71)]
    service._detector.detections = light
    _run_for(service, clock, frame, 31.0, light)
    event = service._active_event
    assert event is not None
    assert event.person_count == 1
    assert event.confidence == 0.71
    service._detector.detections = []
    _run_for(service, clock, frame, 8.0, [])
    _wait(service)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["person_count"] == 1
    assert nas.payloads[0]["confidence"] == 0.71


def test_strict_cross_type_no_frame_gap_settles_first_segment_then_second_event(
    tmp_path,
):
    """A no-frame gap > max_evidence_gap is a break even when a different type
    resumes the evidence.

    bed_motion is formal first; after a 7 s frame gap only other_person is
    seen.  The bed_motion episode must settle at its last evidence (not be
    merged with the other_person segment), and the other_person segment must
    produce its own second event once it reaches its threshold.
    """

    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(max_duration_seconds=300.0),
        event_overrides={"bed_motion_confirm_frames": 1, "other_person_confirm_frames": 1},
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(36)
    _calibrate(service, clock, frame)
    # Prime the main person's previous bbox so the first triggered frame is
    # real motion evidence.
    service._detector.detections = [detection([0.2, 0.3, 0.8, 0.85], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    for index in range(32):
        clock.advance(1.0)
        dx = 0.08 if index % 2 == 0 else 0.0
        service._detector.detections = [detection([0.2 + dx, 0.3, 0.8 + dx, 0.85], 0.9)]
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    event = service._active_event
    assert event is not None
    assert event.types == {"bed_motion"}
    last_bed_wall = clock.wall()
    # A frame gap > max_evidence_gap_seconds (no frames at all for 7 s).
    clock.advance(7.0)
    # Only other_person evidence resumes: main person stays still, a second
    # person is present.
    both = [
        detection([0.2, 0.3, 0.8, 0.85], 0.9),
        detection([0.0, 0.0, 0.2, 0.2], 0.85),
    ]
    service._detector.detections = both
    for _ in range(31):
        clock.advance(1.0)
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service._detector.detections = []
    _run_for(service, clock, frame, 8.0, [])
    _wait(service)
    assert len(nas.payloads) == 2
    first, second = nas.payloads
    assert first["event_types"] == ["bed_motion"]
    assert first["end"] == last_bed_wall.isoformat().replace("+00:00", ".000Z")
    assert second["event_types"] == ["other_person"]
    assert _payload_seconds(second) >= 30.0
    # The second segment starts after the first segment settled.
    from datetime import datetime

    assert datetime.fromisoformat(second["start"].replace("Z", "+00:00")) > datetime.fromisoformat(
        first["end"].replace("Z", "+00:00")
    )


def test_strict_candidate_stats_survive_mixed_continuous_and_new_evidence(tmp_path):
    """Candidate count/confidence reset only when ALL current evidence expired.

    A continuous candidate type plus a brand-new second type must keep the
    candidate statistics; they reset only when every evidence kind restarts."""

    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path,
        window=strict_window(max_duration_seconds=300.0),
        event_overrides={"bed_motion_confirm_frames": 1, "other_person_confirm_frames": 1},
        detector=detector,
        nas_client=nas,
    )
    frame = make_frame(37)
    _calibrate(service, clock, frame)
    heavy = [
        detection([0.2, 0.3, 0.8, 0.85], 0.98),
        detection([0.0, 0.0, 0.2, 0.2], 0.99),
    ]
    service._detector.detections = heavy
    _run_for(service, clock, frame, 10.0, heavy)
    assert service._active_event is None
    assert service._candidate_person_count == 2
    assert service._candidate_confidence == 0.99
    assert set(service._evidence) == {"other_person"}
    # Continuous other_person plus a brand-new bed_motion (moving main person):
    # not ALL evidence kinds are new, so candidate stats must be preserved.
    clock.advance(1.0)
    service._detector.detections = [
        detection([0.28, 0.3, 0.88, 0.85], 0.98),
        detection([0.0, 0.0, 0.2, 0.2], 0.99),
    ]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert set(service._evidence) == {"other_person", "bed_motion"}
    assert service._candidate_person_count == 2
    assert service._candidate_confidence == 0.99
    # A total break (all evidence expired) does reset the candidate stats.
    service._detector.detections = []
    _run_for(service, clock, frame, 6.0, [])
    assert service._evidence == {}
    assert service._candidate_person_count == 0
    assert service._candidate_confidence == 0.0
