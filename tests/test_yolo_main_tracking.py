"""Main-person identity tracking and leave-area event tests."""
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
    lease_current,
    make_frame,
    make_service,
    make_settings,
)
from tools.yolo_monitor.config import MainTrackingSettings


def _settings(tmp_path):
    base = make_settings(tmp_path)
    return replace(
        base,
        events=replace(
            base.events,
            main_tracking=MainTrackingSettings(
                enabled=True,
                match_iou=0.001,
                match_distance=1.0,
                track_timeout_seconds=5.0,
                leave_area_confirm_frames=2,
            ),
            # Use the production confirmation semantics for the explicit
            # leave-area transition instead of the legacy one-frame fixture.
            bed_motion_confirm_frames=2,
            other_person_confirm_frames=2,
        ),
    )


def test_main_person_crossing_roi_becomes_leave_area_not_other_person(tmp_path):
    settings = _settings(tmp_path)
    detector = FakeDetector([detection(PERSON, 0.9)])
    nas = FakeNas()
    caption = FakeCaptionClient("主人物下地")
    service, clock, _ = make_service(
        tmp_path,
        settings=settings,
        detector=detector,
        pose=FakePose([]),
        caption_client=caption,
        nas_client=nas,
    )
    frame = make_frame(1)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())

    # Same tracked main person crosses both calibrated ROIs; its identity is
    # retained and the explicit leave-area event is the only event emitted.
    detector.detections = [detection((0.0, 0.2, 0.1, 0.5), 0.9)]
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(6.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    payload = nas.payloads[0]
    assert "main_person_leave_area" in payload["event_types"]
    assert "other_person" not in payload["event_types"]
    assert len(caption.calls) == 1


def test_leave_area_requires_confirmation_frames(tmp_path):
    settings = _settings(tmp_path)
    detector = FakeDetector([detection(PERSON, 0.9)])
    nas = FakeNas()
    service, clock, _ = make_service(
        tmp_path, settings=settings, detector=detector, pose=FakePose([]), nas_client=nas
    )
    frame = make_frame(2)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = [detection((0.0, 0.2, 0.1, 0.5), 0.9)]
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service._main_leave_streak == 1
    assert service._active_event is None
