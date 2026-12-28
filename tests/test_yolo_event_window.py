"""Activity-window episode tests.

The service helper keeps legacy behaviour by default so old event tests remain
focused on their original semantics; these tests opt into the new window
explicitly.  The production config default is enabled.
"""
from __future__ import annotations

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


def _window_events(**overrides):
    return {
        "activity_window": replace(
            make_settings_settings_activity(),
            enabled=True,
            weak_motion_threshold=0.35,
            weak_confirm_frames=2,
            end_grace_seconds=5.0,
            cooldown_seconds=0.0,
            max_duration_seconds=300.0,
            min_event_duration_ms=1000,
        ),
        **overrides,
    }


def make_settings_settings_activity():
    # Import through a helper instance to avoid relying on a mutable default.
    from tools.yolo_monitor.config import ActivityWindowSettings

    return ActivityWindowSettings()


def _make(tmp_path, **kwargs):
    settings = make_settings(tmp_path, events={"activity_window": make_settings_settings_activity()})
    window = replace(settings.events.activity_window, enabled=True, end_grace_seconds=5.0)
    settings = replace(settings, events=replace(settings.events, activity_window=window))
    return make_service(tmp_path, settings=settings, **kwargs)


def test_window_weak_motion_extends_episode_without_new_api_call(tmp_path):
    detector = FakeDetector([detection(PERSON, 0.9)])
    current_pose = {"value": pose(PERSON, keypoints(0.0))}
    caption = FakeCaptionClient("过程描述")
    nas = FakeNas()
    service, clock, store = _make(
        tmp_path,
        detector=detector,
        pose=FakePose(lambda: [current_pose["value"]]),
        caption_client=caption,
        nas_client=nas,
    )
    frame = make_frame(1)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.process_frame(make_frame(2), now=clock.monotonic(), wall=clock.wall())

    clock.advance(1.0)
    current_pose["value"] = pose(PERSON, keypoints(0.03))
    service.process_frame(make_frame(2), now=clock.monotonic(), wall=clock.wall())
    assert nas.payloads == []

    # Below strong threshold, but above weak threshold for two frames.
    clock.advance(1.0)
    current_pose["value"] = pose(PERSON, keypoints(0.012))
    service.process_frame(make_frame(2), now=clock.monotonic(), wall=clock.wall())
    clock.advance(0.2)
    service.process_frame(make_frame(2), now=clock.monotonic(), wall=clock.wall())
    assert nas.payloads == []

    # Weak motion disappeared for 5 seconds: one finalize only.
    clock.advance(5.2)
    service.process_frame(make_frame(2), now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    assert len(caption.calls) == 1
    payload = nas.payloads[0]
    assert payload["event_types"] == ["bed_motion"]
    assert payload["caption"] == "过程描述"
    assert payload["caption_json"]["event_duration_ms"] >= 1000
    assert payload["caption_json"]["duration_seconds"] >= 1.0
    assert payload["caption_json"]["event_start"] < payload["caption_json"]["event_end"]


def test_window_legacy_false_keeps_old_finalize_cooldown_behaviour(tmp_path):
    legacy = make_settings(
        tmp_path,
        events={
            "activity_window": replace(
                make_settings_settings_activity(),
                enabled=False,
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
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    clock.advance(1.0)
    detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = []
    clock.advance(0.6)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["external_id"].startswith("yolo-camera2-")


def test_window_caption_receives_times_duration_types_and_people(tmp_path):
    detector = FakeDetector([detection(PERSON, 0.9)])
    caption = FakeCaptionClient("人物从床边起身并整理物品")
    nas = FakeNas()
    service, clock, _ = _make(
        tmp_path, detector=detector, caption_client=caption, nas_client=nas
    )
    frame = make_frame(4)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    clock.advance(1.0)
    detector.detections = [detection(shifted(PERSON, dx=0.08), 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = [detection(PERSON, 0.9)]
    clock.advance(5.2)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    if service._active_event is not None:
        clock.advance(5.2)
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    prompt = caption.calls[0][0]
    assert "事件窗口" in prompt
    assert "持续约" in prompt
    assert "bed_motion" in prompt
    assert "人数峰值" in prompt
    meta = nas.payloads[0]["caption_json"]
    assert meta["event_start_ms"] < meta["event_end_ms"]
    assert meta["event_duration_ms"] >= 1
    assert "bed_motion" in meta["event_types"]


def test_window_other_person_and_motion_merge_once(tmp_path):
    detector = FakeDetector([detection(PERSON, 0.9)])
    nas = FakeNas()
    caption = FakeCaptionClient("人物活动")
    service, clock, _ = _make(
        tmp_path,
        detector=detector,
        pose=FakePose([]),
        caption_client=caption,
        nas_client=nas,
    )
    frame = make_frame(5)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, [0.0, 0.0, 0.25, 0.3], actor="web", frame_id=lease_current(service))
    clock.advance(1.0)
    detector.detections = [
        detection(PERSON, 0.9),
        detection([0.0, 0.0, 0.25, 0.3], 0.85),
    ]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = [detection(PERSON, 0.9)]
    clock.advance(6.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    assert len(caption.calls) == 1
    assert nas.payloads[0]["event_types"] == ["other_person"]
    assert nas.payloads[0]["person_count"] == 2


def test_window_camera_gap_respects_window_grace_and_keeps_api_count(tmp_path):
    detector = FakeDetector([detection([0.0, 0.0, 0.2, 0.2], 0.9)])
    nas = FakeNas()
    caption = FakeCaptionClient("gap 后描述")
    service, clock, _ = _make(
        tmp_path, detector=detector, caption_client=caption, nas_client=nas
    )
    frame = make_frame(6)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(2.0)
    service.process_frame_gap(now=clock.monotonic(), wall=clock.wall())
    assert nas.payloads == []
    assert service._active_event is not None
    clock.advance(4.0)
    service.process_frame_gap(now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    assert len(caption.calls) == 1


def test_window_max_duration_is_hard_limit(tmp_path):
    detector = FakeDetector([detection([0.0, 0.0, 0.2, 0.2], 0.9)])
    nas = FakeNas()
    service, clock, _ = _make(tmp_path, detector=detector, nas_client=nas)
    frame = make_frame(7)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(301.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
