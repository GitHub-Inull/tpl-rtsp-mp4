"""Service event logic, captioning, auto-recalibration and clip tests."""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cv2
import numpy as np
import pytest

from test_yolo_helpers import (
    BED,
    OFF_SOFA_PERSON,
    OTHER,
    PERSON,
    SOFA,
    SOFA_PERSON,
    FakeCaptionClient,
    FakeDetector,
    FakeNas,
    FakePose,
    FakeSource,
    detection,
    keypoints,
    lease_current,
    make_frame,
    make_service,
    make_settings,
    pose,
    shifted,
)
from tools.yolo_monitor.clip import ClipError, ClipTooLargeError, sample_timestamps_ms
from tools.yolo_monitor.errors import (
    ConflictError,
    GoneError,
    PayloadTooLargeError,
    UnavailableError,
    UpstreamError,
    ValidationError,
)


def _start_other_person_event(service, clock, frame):
    detector = service._detector
    detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.95)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = []
    clock.advance(2.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)


def test_pose_motion_event_posts_peak_caption_and_fields(tmp_path):
    settings = make_settings(tmp_path, events={"bed_motion_confirm_frames": 1, "end_grace_seconds": 1.0})
    detector = FakeDetector([detection(PERSON, 0.9)])
    current_pose = {"value": pose(PERSON, keypoints(0.0))}
    pose_estimator = FakePose(lambda: [current_pose["value"]])
    caption = FakeCaptionClient("a person is moving on the bed")
    nas = FakeNas()
    service, clock, store = make_service(
        tmp_path,
        settings=settings,
        detector=detector,
        pose=pose_estimator,
        caption_client=caption,
        nas_client=nas,
    )
    frame = make_frame(1)
    service.process_frame(frame)
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    assert store.current["version"] == 1

    # Establish the previous pose without triggering.
    current_pose["value"] = pose(PERSON, keypoints(0.0))
    service.process_frame(make_frame(2), now=clock.monotonic(), wall=clock.wall())
    assert nas.payloads == []

    clock.advance(1.0)
    current_pose["value"] = pose(PERSON, keypoints(0.06))
    service.process_frame(make_frame(2), now=clock.monotonic(), wall=clock.wall())
    assert nas.payloads == []

    clock.advance(1.0)
    # Same pose/bbox again: no motion for the grace window -> finalize.
    service.process_frame(make_frame(2), now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    payload = nas.payloads[0]
    assert payload["camera_id"] == "camera1"
    assert payload["external_id"].startswith("yolo-camera2-")
    assert payload["source"] == "yolo-monitor"
    assert payload["event_types"] == ["bed_motion"]
    assert payload["person_count"] == 1
    assert payload["confidence"] == 0.9
    assert payload["start"] == "2026-01-02T03:04:06.000Z"
    assert payload["end"] == "2026-01-02T03:04:06.001Z"
    assert payload["start"] < payload["end"]
    assert payload["caption"] == "a person is moving on the bed"
    assert payload["caption_json"]["model"] == settings.vision.model
    assert payload["caption_json"]["prompt_version"] == "yolo-caption-v2"
    assert payload["caption_json"]["event_duration_ms"] >= 1
    assert payload["caption_json"]["duration_seconds"] >= 0.001
    assert payload["caption_json"]["timezone"] == "Asia/Shanghai"
    assert payload["caption_json"]["event_types"] == ["bed_motion"]
    assert payload["caption_json"]["person_count"] == 1
    thumbnail = base64.b64decode(payload["thumbnail_base64"])
    assert thumbnail[:2] == b"\xff\xd8"
    assert len(caption.calls) == 1
    assert "bed_motion" in caption.calls[0][0]
    # No duplicate POST on following frames.
    clock.advance(5.0)
    service.process_frame(make_frame(2), now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1


def test_bbox_motion_without_pose_triggers_event(tmp_path):
    settings = make_settings(tmp_path, events={"bed_motion_confirm_frames": 1, "end_grace_seconds": 1.0})
    moved = shifted(PERSON, dx=0.05)
    detector = FakeDetector([detection(PERSON, 0.8)])
    nas = FakeNas()
    service, clock, _ = make_service(
        tmp_path, settings=settings, detector=detector, pose=FakePose([]), nas_client=nas
    )
    frame = make_frame(3)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(1.0)
    detector.detections = [detection(moved, 0.8)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert nas.payloads == []
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["event_types"] == ["bed_motion"]


def test_frame_diff_fallback_runs_when_pose_is_unavailable(tmp_path):
    settings = make_settings(tmp_path, events={"bed_motion_confirm_frames": 1, "end_grace_seconds": 0.5})
    detector = FakeDetector([detection(PERSON, 0.9)])
    nas = FakeNas()
    service, clock, _ = make_service(
        tmp_path, settings=settings, detector=detector, pose=FakePose([]), nas_client=nas
    )
    service.process_frame(make_frame(10), now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.process_frame(make_frame(10), now=clock.monotonic(), wall=clock.wall())
    clock.advance(1.0)
    # Same bbox but a completely different image: frame-diff fallback triggers.
    service.process_frame(make_frame(11), now=clock.monotonic(), wall=clock.wall())
    clock.advance(1.0)
    service.process_frame(make_frame(11), now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["event_types"] == ["bed_motion"]


def test_other_person_by_count_merges_with_bed_motion(tmp_path):
    settings = make_settings(tmp_path, events={"bed_motion_confirm_frames": 1, "other_person_confirm_frames": 1, "end_grace_seconds": 1.0})
    detector = FakeDetector([detection(PERSON, 0.9)])
    current_pose = {"value": pose(PERSON, keypoints(0.0))}
    nas = FakeNas()
    service, clock, _ = make_service(
        tmp_path,
        settings=settings,
        detector=detector,
        pose=FakePose(lambda: [current_pose["value"]]),
        nas_client=nas,
    )
    frame = make_frame(4)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, OTHER, actor="web", frame_id=lease_current(service))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(1.0)
    detector.detections = [
        detection(PERSON, 0.9),
        detection([0.0, 0.0, 0.25, 0.3], 0.85),
    ]
    current_pose["value"] = pose(PERSON, keypoints(0.06))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(1.0)
    detector.detections = [detection(PERSON, 0.9)]  # extra person has left
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    payload = nas.payloads[0]
    assert payload["event_types"] == ["bed_motion", "other_person"]
    assert payload["person_count"] == 2


def test_other_person_by_position_with_single_person_outside_roi(tmp_path):
    settings = make_settings(tmp_path, events={"other_person_confirm_frames": 1, "end_grace_seconds": 1.0})
    detector = FakeDetector([detection([0.0, 0.0, 0.2, 0.2], 0.9)])
    nas = FakeNas()
    service, clock, _ = make_service(tmp_path, settings=settings, detector=detector, nas_client=nas)
    frame = make_frame(5)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = []
    clock.advance(2.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["event_types"] == ["other_person"]
    assert nas.payloads[0]["person_count"] == 1


def test_cooldown_blocks_new_event_and_each_event_posts_once(tmp_path):
    settings = make_settings(tmp_path, events={"other_person_confirm_frames": 1, "end_grace_seconds": 0.5, "cooldown_seconds": 10.0})
    detector = FakeDetector([])
    nas = FakeNas()
    service, clock, _ = make_service(tmp_path, settings=settings, detector=detector, nas_client=nas)
    frame = make_frame(6)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = []
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1

    # Still inside cooldown -> ignored.
    detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = []
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1

    # After cooldown, a new distinct event is posted.
    clock.advance(20.0)
    detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    detector.detections = []
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 2
    assert nas.payloads[0]["external_id"] != nas.payloads[1]["external_id"]


def test_max_duration_finalizes_active_event(tmp_path):
    settings = make_settings(
        tmp_path,
        events={
            "other_person_confirm_frames": 1,
            "end_grace_seconds": 100.0,
            "cooldown_seconds": 1.0,
            "max_duration_seconds": 3.0,
        },
    )
    detector = FakeDetector([detection([0.0, 0.0, 0.2, 0.2], 0.9)])
    nas = FakeNas()
    service, clock, _ = make_service(tmp_path, settings=settings, detector=detector, nas_client=nas)
    frame = make_frame(7)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(3.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["end"] == "2026-01-02T03:04:08.000Z"


def test_caption_optional_missing_and_failure_still_posts(tmp_path):
    settings = make_settings(tmp_path, events={"other_person_confirm_frames": 1, "end_grace_seconds": 1.0, "cooldown_seconds": 0.0})
    frame = make_frame(8)

    # 1) Caption API not configured -> no caption keys, event still posted.
    nas = FakeNas()
    detector = FakeDetector([])
    service, clock, _ = make_service(tmp_path, settings=settings, detector=detector, nas_client=nas)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    _start_other_person_event(service, clock, frame)
    assert len(nas.payloads) == 1
    assert "caption" not in nas.payloads[0]
    assert "caption_json" not in nas.payloads[0]

    # 2) Caption API raises a message containing a fake secret -> event still posted, no leak.
    nas2 = FakeNas()
    detector2 = FakeDetector([])
    caption2 = FakeCaptionClient(error=RuntimeError("secret-api-key-123"))
    service2, clock2, _ = make_service(
        tmp_path / "second",
        settings=settings,
        detector=detector2,
        caption_client=caption2,
        nas_client=nas2,
    )
    service2.process_frame(frame, now=clock2.monotonic(), wall=clock2.wall())
    service2.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service2))
    _start_other_person_event(service2, clock2, frame)
    assert len(nas2.payloads) == 1
    assert "caption" not in nas2.payloads[0]
    assert "secret-api-key-123" not in json.dumps(service2.get_status())
    assert "secret-api-key-123" not in json.dumps(nas2.payloads[0])


def test_event_caption_empty_or_nas_failure_is_safe(tmp_path):
    settings = make_settings(tmp_path, events={"other_person_confirm_frames": 1, "end_grace_seconds": 1.0})
    frame = make_frame(9)
    nas = FakeNas(error=RuntimeError("NAS token secret"))
    caption = FakeCaptionClient("")
    detector = FakeDetector([])
    service, clock, _ = make_service(
        tmp_path,
        settings=settings,
        detector=detector,
        caption_client=caption,
        nas_client=nas,
    )
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    _start_other_person_event(service, clock, frame)
    assert len(nas.payloads) == 1
    assert "caption" not in nas.payloads[0]
    status = service.get_status()
    assert status["last_error"] == "NAS event post failed"
    assert "NAS token secret" not in json.dumps(status)


def test_nas_unconfigured_or_failing_does_not_crash(tmp_path):
    settings = make_settings(tmp_path, events={"other_person_confirm_frames": 1, "end_grace_seconds": 1.0})
    frame = make_frame(12)
    detector = FakeDetector([])
    service, clock, _ = make_service(tmp_path, settings=settings, detector=detector, nas_client=None)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    _start_other_person_event(service, clock, frame)
    status = service.get_status()
    assert status["nas_event_posting"] is False

    detector_false = FakeDetector([])
    nas_false = FakeNas(result=False)
    service2, clock2, _ = make_service(
        tmp_path / "second", settings=settings, detector=detector_false, nas_client=nas_false
    )
    service2.process_frame(frame, now=clock2.monotonic(), wall=clock2.wall())
    service2.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service2))
    _start_other_person_event(service2, clock2, frame)
    assert len(nas_false.payloads) == 1
    assert service2.get_status()["last_error"] == "NAS event post failed"


def test_propose_api_requires_vision_and_frame_and_never_touches_current(tmp_path):
    settings = make_settings(tmp_path)
    detector = FakeDetector([])
    service, clock, store = make_service(tmp_path, settings=settings, detector=detector)
    service.process_frame(make_frame(13), now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    with pytest.raises(UnavailableError):
        service.propose_api("web")

    proposal_json = json.dumps(
        {
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": OTHER,
            "confidence": 0.77,
        }
    )
    caption = FakeCaptionClient(proposal_json)
    settings2 = make_settings(tmp_path / "second")
    service2, clock2, store2 = make_service(
        tmp_path / "second",
        settings=settings2,
        detector=detector,
        caption_client=caption,
        shift_detector_factory=lambda ref: (lambda frame: False),
    )
    with pytest.raises(UnavailableError):
        service2.propose_api("web")  # no frame yet
    service2.process_frame(make_frame(13), now=clock2.monotonic(), wall=clock2.wall())
    service2.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service2))
    assert store2.current["version"] == 1
    result = service2.propose_api("web")
    assert result["pending"]["source"] == "api"
    assert result["pending"]["confidence"] == 0.77
    assert result["pending"]["confirmed_by"] is None
    assert result["current"]["version"] == 1
    assert store2.current["version"] == 1
    assert store2.pending is not None
    confirmed = service2.confirm("webuser", result["pending"]["proposal_id"])
    assert confirmed["current"]["version"] == 2
    assert confirmed["current"]["source"] == "api"
    assert confirmed["current"]["confirmed_by"] == "webuser"
    assert store2.pending is None
    with pytest.raises(ConflictError):
        service2.confirm("webuser", result["pending"]["proposal_id"])


def test_propose_api_errors_are_sanitized(tmp_path):
    settings = make_settings(tmp_path)
    detector = FakeDetector([])
    frame = make_frame(14)
    # Vision call failure.
    caption = FakeCaptionClient(error=RuntimeError("Bearer secret-token-xyz"))
    service, clock, store = make_service(
        tmp_path, settings=settings, detector=detector, caption_client=caption
    )
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    with pytest.raises(UnavailableError):
        service.propose_api("web")
    status_text = json.dumps(service.get_status())
    assert "secret-token-xyz" not in status_text
    assert store.pending is None

    # Invalid model JSON / invalid geometry.
    for bad in ("not json", json.dumps({"bed_roi": BED, "person_roi": [0, 0, 0, 0]})):
        caption_bad = FakeCaptionClient(bad)
        service_bad, clock_bad, store_bad = make_service(
            tmp_path / f"bad-{abs(hash(bad))}",
            settings=settings,
            detector=detector,
            caption_client=caption_bad,
        )
        service_bad.process_frame(frame, now=clock_bad.monotonic(), wall=clock_bad.wall())
        with pytest.raises(UpstreamError):
            service_bad.propose_api("web")
        assert store_bad.pending is None


def test_auto_recalibration_shift_creates_pending_only_and_confirm_applies(tmp_path):
    settings = make_settings(tmp_path, events={"cooldown_seconds": 5.0})
    detector = FakeDetector([])
    proposal_json = json.dumps(
        {
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": None,
            "confidence": 0.8,
        }
    )
    caption = FakeCaptionClient(proposal_json)
    shifted_flag = {"value": False}
    service, clock, store = make_service(
        tmp_path,
        settings=settings,
        detector=detector,
        caption_client=caption,
        shift_detector_factory=lambda ref: (lambda frame: shifted_flag["value"]),
    )
    frame = make_frame(15)
    # First provide a frame so manual calibration saves a reference baseline.
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    manual = service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    assert manual["current"]["version"] == 1
    assert store.auto_recalibrate is False

    # Displacement with auto off: no API call, no pending.
    shifted_flag["value"] = True
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert caption.calls == []
    assert store.pending is None
    assert service.get_status()["camera_shifted"] is True

    # Enable auto: displacement creates a pending auto proposal only.
    service.set_auto_recalibrate(True)
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(caption.calls) == 1
    pending = store.pending
    assert pending is not None
    assert pending["source"] == "auto"
    assert pending["proposal_id"]
    assert pending["confirmed_by"] is None
    assert store.current["version"] == 1
    assert store.current["source"] == "manual"

    # Another displaced frame with pending present does not call the API again.
    clock.advance(10.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(caption.calls) == 1

    confirmed = service.confirm("web", pending["proposal_id"])
    assert confirmed["current"]["version"] == 2
    assert confirmed["current"]["source"] == "auto"
    assert confirmed["pending"] is None
    assert service.get_status()["camera_shifted"] is False

    # Disable auto: displacement alone no longer triggers a proposal.
    shifted_flag["value"] = True
    service.set_auto_recalibrate(False)
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(caption.calls) == 1


def test_manual_requires_a_leased_frame_and_preview_requires_frame(tmp_path):
    settings = make_settings(tmp_path)
    service, clock, _ = make_service(tmp_path, settings=settings)
    with pytest.raises(UnavailableError):
        service.get_preview()
    with pytest.raises(ValidationError):
        service.apply_manual(BED, PERSON, OTHER, actor="web", frame_id=None)
    frame = make_frame(20)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    lease_id = lease_current(service)
    result = service.apply_manual(
        BED, PERSON, OTHER, actor="web", frame_id=lease_id
    )
    assert result["current"]["reference"] is not None
    assert result["current"]["other_person_roi"] == OTHER
    # A successful manual apply consumes its lease: no silent reuse/swap.
    with pytest.raises(ConflictError):
        service.apply_manual(BED, PERSON, OTHER, actor="web", frame_id=lease_id)
    # Missing, malformed or unknown ids are rejected even though a latest
    # frame exists; malformed/wrong-type IDs are 422 (ValidationError).
    with pytest.raises(ValidationError):
        service.apply_manual(BED, PERSON, OTHER, actor="web", frame_id=None)
    with pytest.raises(ValidationError):
        service.apply_manual(BED, PERSON, OTHER, actor="web", frame_id=999999)
    with pytest.raises(ValidationError):
        service.apply_manual(BED, PERSON, OTHER, actor="web", frame_id="not-a-lease")
    with pytest.raises(ConflictError):
        service.apply_manual(
            BED,
            PERSON,
            OTHER,
            actor="web",
            frame_id="lease:000000000000000000000000:999",
        )
    # Expired leases are gone.
    expired_id = lease_current(service, seconds=1.0)
    clock.advance(2.0)
    with pytest.raises(GoneError):
        service.apply_manual(BED, PERSON, OTHER, actor="web", frame_id=expired_id)
    # A stream gap invalidates all outstanding leases.
    gap_id = lease_current(service)
    service.process_frame_gap()
    with pytest.raises(ConflictError):
        service.apply_manual(BED, PERSON, OTHER, actor="web", frame_id=gap_id)


def test_old_lease_survives_new_frames_and_saves_its_own_image(tmp_path):
    settings = make_settings(tmp_path)
    service, clock, store = make_service(tmp_path, settings=settings)
    dark = np.full((120, 160, 3), 10, dtype=np.uint8)
    bright = np.full((120, 160, 3), 220, dtype=np.uint8)
    service.process_frame(dark, now=clock.monotonic(), wall=clock.wall())
    old_id = lease_current(service)
    for _ in range(4):
        clock.advance(0.2)
        service.process_frame(bright, now=clock.monotonic(), wall=clock.wall())
    # Latest frame is bright, but the old lease must still use the dark frame.
    result = service.apply_manual(
        BED, PERSON, None, actor="web", frame_id=old_id
    )
    reference = store.load_reference_bytes(result["current"]["reference"])
    decoded = cv2.imdecode(np.frombuffer(reference, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert float(decoded.mean()) < 60.0


def test_two_leases_do_not_cross_frames(tmp_path):
    settings = make_settings(tmp_path)
    service, clock, store = make_service(tmp_path, settings=settings)
    first = np.full((120, 160, 3), 30, dtype=np.uint8)
    second = np.full((120, 160, 3), 210, dtype=np.uint8)
    service.process_frame(first, now=clock.monotonic(), wall=clock.wall())
    first_id = lease_current(service)
    clock.advance(0.2)
    service.process_frame(second, now=clock.monotonic(), wall=clock.wall())
    second_id = lease_current(service)
    assert first_id != second_id
    current1 = service.apply_manual(
        BED, PERSON, None, actor="web", frame_id=first_id
    )["current"]
    image1 = cv2.imdecode(
        np.frombuffer(store.load_reference_bytes(current1["reference"]), dtype=np.uint8),
        cv2.IMREAD_COLOR,
    )
    assert float(image1.mean()) < 80.0
    current2 = service.apply_manual(
        BED, PERSON, None, actor="web", frame_id=second_id
    )["current"]
    image2 = cv2.imdecode(
        np.frombuffer(store.load_reference_bytes(current2["reference"]), dtype=np.uint8),
        cv2.IMREAD_COLOR,
    )
    assert float(image2.mean()) > 150.0


def test_lease_count_and_ttl_are_bounded(tmp_path):
    settings = make_settings(
        tmp_path,
        camera={"frame_lease_max_count": 2, "frame_lease_max_ttl_seconds": 5.0},
    )
    service, clock, _ = make_service(tmp_path, settings=settings)
    for index in range(3):
        service.process_frame(
            make_frame(60 + index), now=clock.monotonic(), wall=clock.wall()
        )
        service.get_preview_with_frame("current", lease_seconds=30.0)
        clock.advance(0.1)
    status = service.get_status()
    assert status["frame_lease_count"] == 2
    assert status["frame_lease_max_count"] == 2
    assert status["frame_lease_max_ttl_seconds"] == 5.0
    assert status["leases_created"] == 3
    assert status["leases_evicted"] >= 1
    # TTL was clamped to the configured maximum (5 s), not 30 s.
    clock.advance(5.5)
    service.process_frame(make_frame(70), now=clock.monotonic(), wall=clock.wall())
    assert service.get_status()["frame_lease_count"] == 0


def test_preview_lease_headers_and_normal_current_preview_creates_no_lease(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from test_yolo_helpers import make_settings as _make_settings
    from tools.yolo_monitor.app import create_app

    monkeypatch.setenv("YOLO_SERVICE_TOKEN", "lease-test-token")
    settings = _make_settings(tmp_path)
    service, clock, _ = make_service(tmp_path, settings=settings)
    service.process_frame(make_frame(71), now=clock.monotonic(), wall=clock.wall())
    client = TestClient(create_app(settings, service), raise_server_exceptions=False)
    headers = {"Authorization": "Bearer lease-test-token"}
    normal = client.get("/preview?variant=current", headers=headers)
    assert normal.status_code == 200
    assert normal.headers["x-yolo-frame-id"].startswith("lease:")
    assert "x-yolo-frame-lease" not in normal.headers
    assert service.get_status()["frame_lease_count"] == 0
    leased = client.get("/preview?variant=current&lease_seconds=30", headers=headers)
    assert leased.status_code == 200
    assert leased.headers["x-yolo-frame-lease"] == "1"
    assert leased.headers["x-yolo-frame-lease-ttl"] == "30"
    lease_id = leased.headers["x-yolo-frame-id"]
    assert lease_id != normal.headers["x-yolo-frame-id"]
    assert service.get_status()["frame_lease_count"] == 1
    manual = client.post(
        "/calibration/manual",
        headers=headers,
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": None,
            "actor": "web",
            "frame_id": leased.headers["x-yolo-frame-id"],
        },
    )
    assert manual.status_code == 200
    assert service.get_status()["frame_lease_count"] == 0
    # Missing frame_id is a validation error, not a latest-frame fallback.
    missing = client.post(
        "/calibration/manual",
        headers=headers,
        json={"bed_roi": BED, "person_roi": PERSON, "actor": "web"},
    )
    assert missing.status_code == 422
    assert missing.json() == {"detail": "invalid request"}
    # Another frame arrives but no lease is requested: lease table stays empty.
    service.process_frame(make_frame(72), now=clock.monotonic(), wall=clock.wall())
    assert service.get_status()["frame_lease_count"] == 0


def test_preview_variants_return_jpeg_without_opening_camera(tmp_path):
    settings = make_settings(tmp_path)
    source = FakeSource([make_frame(16)])
    detector = FakeDetector([detection(PERSON, 0.9)])
    caption = FakeCaptionClient(
        json.dumps({"bed_roi": BED, "person_roi": PERSON, "other_person_roi": None, "confidence": 0.9})
    )
    service, clock, store = make_service(
        tmp_path, settings=settings, detector=detector, frame_source=source, caption_client=caption
    )
    service.process_frame(make_frame(16), now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service.propose_api("web")
    raw = service.get_preview("raw")
    current = service.get_preview("current")
    pending = service.get_preview("pending")
    for data in (raw, current, pending):
        assert data[:2] == b"\xff\xd8"
        assert len(data) > 100
    assert source.open_calls == 0
    assert source.read_calls == 0
    with pytest.raises(ValidationError):
        service.get_preview("bogus")


def test_background_loop_uses_single_camera_connection(tmp_path):
    settings = make_settings(tmp_path)
    source = FakeSource([make_frame(17)])
    service, _, _ = make_service(tmp_path, settings=settings, frame_source=source)
    service.auto_start = True
    service.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if service.get_status()["camera_connected"]:
                break
            time.sleep(0.01)
        assert service.get_status()["camera_connected"] is True
        for _ in range(3):
            assert service.get_preview("raw")[:2] == b"\xff\xd8"
        assert source.open_calls == 1
        assert source.read_calls >= 1
    finally:
        service.stop()
    assert source.close_calls >= 1
    assert service.get_status()["camera_connected"] is False


def test_detector_errors_do_not_crash_or_leak(tmp_path):
    settings = make_settings(tmp_path)
    detector = FakeDetector([])
    detector.error = RuntimeError("rtsp://user:secret@camera/stream2")
    service, clock, _ = make_service(tmp_path, settings=settings, detector=detector)
    service.process_frame(make_frame(18), now=clock.monotonic(), wall=clock.wall())
    status = service.get_status()
    assert status["last_error"] == "detector failed"
    assert "secret" not in json.dumps(status)
    assert status["camera_connected"] is True


def test_clip_sampling_and_caption_flow(tmp_path):
    settings = make_settings(tmp_path)
    state = {"calls": 0}

    def respond():
        state["calls"] += 1
        return f"clip description {state['calls']}"

    caption = FakeCaptionClient(respond)
    sampled: list[tuple] = []

    def sampler(data, start, end, max_frames):
        sampled.append((data, start, end, max_frames))
        return [b"frame-one", b"frame-two", b"frame-three", b"frame-four"]

    service, _, _ = make_service(
        tmp_path,
        settings=settings,
        caption_client=caption,
        clip_sampler=sampler,
    )
    result = service.caption_clip(b"video-bytes", 100, 900)
    assert sampled == [(b"video-bytes", 100, 900, 3)]
    assert result["frames"] == 3
    assert result["caption"] == "clip description 1 clip description 2 clip description 3"
    assert len(caption.calls) == 3

    with pytest.raises(ValidationError):
        service.caption_clip(b"video-bytes", 900, 100)
    with pytest.raises(ValidationError):
        service.caption_clip(b"")
    with pytest.raises(ValidationError):
        service.caption_clip(b"video-bytes", -1, None)

    no_caption, _, _ = make_service(tmp_path / "nocap", settings=settings)
    with pytest.raises(UnavailableError):
        no_caption.caption_clip(b"video")


def test_clip_errors_and_caption_failure_are_safe(tmp_path):
    settings = make_settings(tmp_path, vision={"max_clip_bytes": 1024})
    caption = FakeCaptionClient(error=RuntimeError("secret-caption-key"))
    service, _, _ = make_service(
        tmp_path,
        settings=settings,
        caption_client=caption,
        clip_sampler=lambda data, start, end, frames: [b"frame"],
    )
    with pytest.raises(PayloadTooLargeError):
        service.caption_clip(b"x" * 2048)
    with pytest.raises(UpstreamError):
        service.caption_clip(b"clip")
    assert "secret-caption-key" not in json.dumps(service.get_status())

    def raise_clip(*args):
        raise ClipError("clip could not be decoded")

    service2, _, _ = make_service(
        tmp_path / "second",
        settings=settings,
        caption_client=FakeCaptionClient("ok"),
        clip_sampler=raise_clip,
    )
    with pytest.raises(ValidationError):
        service2.caption_clip(b"clip")

    def raise_large(*args):
        raise ClipTooLargeError("clip exceeds the size limit")

    service3, _, _ = make_service(
        tmp_path / "third",
        settings=settings,
        caption_client=FakeCaptionClient("ok"),
        clip_sampler=raise_large,
    )
    with pytest.raises(PayloadTooLargeError):
        service3.caption_clip(b"clip")


def test_timestamp_sampler_returns_one_to_three_valid_positions():
    assert sample_timestamps_ms(2000, None, None) == [333, 1000, 1667]
    assert len(sample_timestamps_ms(1000, None, None)) == 2
    assert len(sample_timestamps_ms(300, None, None)) == 1
    assert sample_timestamps_ms(5000, 1000, 2000, max_frames=3) == [1250, 1750]
    with pytest.raises(ClipError):
        sample_timestamps_ms(1000, 800, 700)
    with pytest.raises(ClipError):
        sample_timestamps_ms(1000, 0, 2000)
    with pytest.raises(ClipError):
        sample_timestamps_ms(0)


def test_real_clip_decoder_rejects_garbage_without_saving(tmp_path):
    settings = make_settings(tmp_path)
    service, _, _ = make_service(
        tmp_path, settings=settings, caption_client=FakeCaptionClient("ok")
    )
    with pytest.raises(ValidationError):
        service.caption_clip(b"this is not a video file")

class _BlockingCaption:
    def __init__(self, response: str = "blocked caption") -> None:
        self.response = response
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    def chat(self, prompt: str, image_jpeg_bytes: bytes) -> str:
        del prompt, image_jpeg_bytes
        self.calls += 1
        self.started.set()
        self.release.wait(5.0)
        return self.response


def test_single_frame_event_has_millisecond_positive_duration(tmp_path):
    settings = make_settings(
        tmp_path,
        events={"other_person_confirm_frames": 1, "end_grace_seconds": 1.0, "cooldown_seconds": 0.0},
    )
    nas = FakeNas()
    service, clock, _ = make_service(tmp_path, settings=settings, detector=FakeDetector([]), nas_client=nas)
    frame = make_frame(30)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service._detector.detections = []
    clock.advance(2.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    payload = nas.payloads[0]
    assert payload["start"].endswith("Z") and payload["end"].endswith("Z")
    assert payload["start"].count(".000Z") == 1
    assert payload["end"] == "2026-01-02T03:04:05.001Z"
    assert payload["start"] < payload["end"]


def test_large_peak_frame_is_compressed_below_nas_limit(tmp_path):
    settings = make_settings(
        tmp_path,
        events={"other_person_confirm_frames": 1, "end_grace_seconds": 1.0, "cooldown_seconds": 0.0},
    )
    nas = FakeNas()
    service, clock, _ = make_service(tmp_path, settings=settings, detector=FakeDetector([]), nas_client=nas)
    frame = make_frame(31, shape=(1200, 1600))
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service._detector.detections = []
    clock.advance(2.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    payload = nas.payloads[0]
    raw = base64.b64decode(payload["thumbnail_base64"])
    assert len(raw) <= 2 * 1024 * 1024
    assert raw[:2] == b"\xff\xd8"


def test_peak_frame_over_small_limit_is_omitted_but_event_still_posts(tmp_path):
    settings = make_settings(
        tmp_path,
        events={
            "other_person_confirm_frames": 1,
            "end_grace_seconds": 1.0,
            "cooldown_seconds": 0.0,
            "max_thumbnail_bytes": 1024,
        },
    )
    nas = FakeNas()
    service, clock, _ = make_service(tmp_path, settings=settings, detector=FakeDetector([]), nas_client=nas)
    frame = make_frame(32)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service._detector.detections = []
    clock.advance(2.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    assert "thumbnail_base64" not in nas.payloads[0]
    assert "peak frame" in (service.get_status()["last_error"] or "")


def test_pending_preview_uses_proposal_reference_without_any_latest_frame(tmp_path):
    settings = make_settings(tmp_path)
    service, clock, store = make_service(tmp_path, settings=settings)
    frame = make_frame(33)
    ok, encoded = cv2.imencode(".jpg", frame)
    assert ok
    reference = store.save_reference(encoded.tobytes())
    pending = store.propose(
        BED, PERSON, None, confidence=0.7, source="api", actor="api",
        reference=reference, expected_base_version=0, expected_auto_generation=0,
    )
    jpeg, frame_id = service.get_preview_with_frame("pending", pending["proposal_id"])
    assert jpeg[:2] == b"\xff\xd8"
    assert frame_id is None
    with pytest.raises(ConflictError):
        service.get_preview("pending", "wrong-id")
    assert service._latest_frame is None


def test_auto_late_result_is_discarded_after_switch_off_or_manual_change(tmp_path):
    proposal_json = json.dumps(
        {"bed_roi": BED, "person_roi": PERSON, "other_person_roi": None, "confidence": 0.8}
    )
    for mode in ("switch", "manual"):
        root = tmp_path / mode
        caption = _BlockingCaption(proposal_json)
        shifted_flag = {"value": False}
        service, clock, store = make_service(
            root,
            settings=make_settings(root, events={"cooldown_seconds": 5.0}),
            detector=FakeDetector([]),
            caption_client=caption,
            shift_detector_factory=lambda ref: (lambda frame: shifted_flag["value"]),
        )
        frame = make_frame(34)
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
        service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
        service.set_auto_recalibrate(True)
        shifted_flag["value"] = True
        clock.advance(1.0)
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
        assert caption.started.wait(2.0)
        if mode == "switch":
            service.set_auto_recalibrate(False)
        else:
            service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
        caption.release.set()
        assert service.wait_idle(3.0)
        assert store.pending is None
        assert store.current["version"] == (1 if mode == "switch" else 2)
        assert store.current["source"] == "manual"
        status = service.get_status()
        assert status["auto_proposals_rejected"] >= 1
        assert "auto calibration proposal was discarded" in (status["last_error"] or "")


def test_caption_blocking_does_not_stop_new_frames_or_preview(tmp_path):
    settings = make_settings(
        tmp_path,
        events={"other_person_confirm_frames": 1, "end_grace_seconds": 1.0, "cooldown_seconds": 0.0},
    )
    caption = _BlockingCaption("event caption")
    nas = FakeNas()
    service, clock, _ = make_service(
        tmp_path, settings=settings, detector=FakeDetector([]), caption_client=caption, nas_client=nas
    )
    frame = make_frame(35)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service._detector.detections = []
    clock.advance(2.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert caption.started.wait(2.0)
    first_id = service.get_status()["latest_frame_id"]
    clock.advance(0.1)
    service.process_frame(make_frame(36), now=clock.monotonic(), wall=clock.wall())
    second_id = service.get_status()["latest_frame_id"]
    assert isinstance(first_id, str) and isinstance(second_id, str)
    assert second_id != first_id
    assert service.get_preview("raw")[:2] == b"\xff\xd8"
    caption.release.set()
    assert service.wait_idle(3.0)
    assert nas.payloads[0]["caption"] == "event caption"


def test_no_nas_skips_caption_and_counts_dropped_event(tmp_path):
    settings = make_settings(
        tmp_path,
        events={"other_person_confirm_frames": 1, "end_grace_seconds": 1.0, "cooldown_seconds": 0.0},
    )
    caption = FakeCaptionClient("must not be called")
    service, clock, _ = make_service(
        tmp_path, settings=settings, detector=FakeDetector([]), caption_client=caption, nas_client=None
    )
    frame = make_frame(37)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    _start_other_person_event(service, clock, frame)
    status = service.get_status()
    assert caption.calls == []
    assert status["events_dropped_nas_unconfigured"] >= 1
    assert status["events_queued"] == 0


def test_bounded_event_queue_drops_when_full(tmp_path):
    from tools.yolo_monitor.service import _EventEmission

    settings = make_settings(tmp_path, events={"event_queue_maxsize": 1})
    caption = _BlockingCaption("queued")
    nas = FakeNas()
    service, clock, _ = make_service(
        tmp_path, settings=settings, detector=FakeDetector([]), caption_client=caption, nas_client=nas
    )
    now = clock.wall()
    emissions = [
        _EventEmission(
            external_id=f"evt-{index}",
            start_wall=now,
            end_wall=now + timedelta(milliseconds=10),
            types=["other_person"],
            person_count=1,
            confidence=0.9,
            peak_jpeg=b"jpeg-bytes",
        )
        for index in range(3)
    ]
    service._queue_emission(emissions[0])
    assert caption.started.wait(2.0)
    service._queue_emission(emissions[1])
    service._queue_emission(emissions[2])
    status = service.get_status()
    assert status["events_dropped_queue_full"] == 1
    assert status["event_queue_capacity"] == 1
    caption.release.set()
    assert service.wait_idle(3.0)
    assert len(nas.payloads) == 2


def test_stream_gap_finalizes_active_event_at_last_evidence(tmp_path):
    settings = make_settings(
        tmp_path,
        events={
            "other_person_confirm_frames": 1,
            "end_grace_seconds": 1.0,
            "cooldown_seconds": 0.0,
            "max_duration_seconds": 100.0,
        },
    )
    nas = FakeNas()
    service, clock, _ = make_service(tmp_path, settings=settings, detector=FakeDetector([]), nas_client=nas)
    frame = make_frame(38)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(3.0)
    service.process_frame_gap(now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert len(nas.payloads) == 1
    assert nas.payloads[0]["start"] < nas.payloads[0]["end"]
    assert service.get_status()["capture_generation"] >= 1


def test_stop_finalizes_active_event_and_drains_queue(tmp_path):
    settings = make_settings(
        tmp_path,
        events={
            "other_person_confirm_frames": 1,
            "end_grace_seconds": 100.0,
            "cooldown_seconds": 0.0,
            "shutdown_flush_seconds": 2.0,
        },
    )
    nas = FakeNas()
    service, clock, _ = make_service(tmp_path, settings=settings, detector=FakeDetector([]), nas_client=nas)
    frame = make_frame(39)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert nas.payloads == []
    service.stop()
    assert len(nas.payloads) == 1
    assert service.running is False


def test_camera_id_status_reports_mismatch_without_silent_mapping(tmp_path):
    settings = make_settings(tmp_path)
    service, _, _ = make_service(tmp_path, settings=settings, nas_camera_id="camera2")
    status = service.get_status()
    assert status["event_camera_id"] == "camera1"
    assert status["stream_id"] == "camera2"
    assert status["nas_camera_id"] == "camera2"
    assert status["event_camera_id_matches_nas"] is False
    assert status["camera_id_warning"]

def test_clock_rollback_does_not_invert_event_interval(tmp_path):
    settings = make_settings(
        tmp_path,
        events={
            "other_person_confirm_frames": 1,
            "end_grace_seconds": 100.0,
            "max_duration_seconds": 3.0,
            "cooldown_seconds": 0.0,
        },
    )
    nas = FakeNas()
    service, clock, _ = make_service(tmp_path, settings=settings, detector=FakeDetector([]), nas_client=nas)
    frame = make_frame(42)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease_current(service))
    service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    start_wall = clock.wall()
    service.process_frame(frame, now=clock.monotonic(), wall=start_wall)
    # Monotonic clock advances three seconds, but the wall clock jumps back an hour.
    rolled_back = start_wall - timedelta(hours=1)
    service.process_frame(frame, now=clock.monotonic() + 3.0, wall=rolled_back)
    assert service.wait_idle(2.0)
    payload = nas.payloads[0]
    assert payload["start"] == "2026-01-02T03:04:05.000Z"
    assert payload["end"] == "2026-01-02T03:04:08.000Z"
    assert payload["start"] < payload["end"]

def test_lease_request_is_rejected_when_no_frame_and_when_stopped(tmp_path):
    settings = make_settings(tmp_path)
    service, clock, _ = make_service(tmp_path, settings=settings)
    with pytest.raises(UnavailableError):
        service.get_preview_with_lease("current", lease_seconds=5.0)
    service.process_frame(make_frame(75), now=clock.monotonic(), wall=clock.wall())
    lease = service.get_preview_with_lease("current", lease_seconds=5.0)[1]
    assert lease is not None
    service.stop()
    assert service.get_status()["frame_lease_count"] == 0
    with pytest.raises(UnavailableError):
        service.get_preview_with_lease("current", lease_seconds=5.0)
    with pytest.raises(ConflictError):
        service.apply_manual(BED, PERSON, None, actor="web", frame_id=lease)


def test_gap_rejects_re_lease_until_a_new_frame_arrives(tmp_path):
    settings = make_settings(tmp_path)
    service, clock, _ = make_service(tmp_path, settings=settings)
    service.process_frame(make_frame(80), now=clock.monotonic(), wall=clock.wall())
    clock.advance(31.0)
    service.process_frame_gap()
    with pytest.raises(ConflictError) as excinfo:
        service.get_preview_with_lease("current", lease_seconds=10.0)
    assert "stale" in str(excinfo.value) or "disconnected" in str(excinfo.value)
    assert service.get_status()["frame_lease_count"] == 0
    # Ordinary (non-lease) preview may still show the stale cached frame.
    jpeg, frame_id, ttl, stale = service.get_preview_with_lease("current")
    assert jpeg[:2] == b"\xff\xd8"
    assert ttl is None
    assert stale is True
    assert service.get_status()["frame_lease_count"] == 0
    # The first frame of the new capture generation restores leasing.
    service.process_frame(make_frame(81), now=clock.monotonic(), wall=clock.wall())
    jpeg, frame_id, ttl, stale = service.get_preview_with_lease(
        "current", lease_seconds=10.0
    )
    assert stale is False
    assert ttl == 10.0
    assert frame_id is not None
    assert service.get_status()["frame_lease_count"] == 1


def test_lease_freshness_is_enforced_without_gap(tmp_path):
    settings = make_settings(
        tmp_path, camera={"manual_frame_max_age_seconds": 2.0}
    )
    service, clock, _ = make_service(tmp_path, settings=settings)
    service.process_frame(make_frame(82), now=clock.monotonic(), wall=clock.wall())
    clock.advance(2.5)
    with pytest.raises(ConflictError):
        service.get_preview_with_lease("current", lease_seconds=5.0)
    # A new frame restores a lease; aged-out source frames never re-lease.
    service.process_frame(make_frame(83), now=clock.monotonic(), wall=clock.wall())
    lease_id = lease_current(service)
    assert isinstance(lease_id, str) and lease_id.startswith("lease:")


def test_same_source_frame_can_have_independent_unique_leases(tmp_path):
    settings = make_settings(tmp_path)
    service, clock, store = make_service(tmp_path, settings=settings)
    service.process_frame(make_frame(84), now=clock.monotonic(), wall=clock.wall())
    first_id = lease_current(service)
    second_id = lease_current(service)
    assert first_id != second_id
    status = service.get_status()
    assert status["frame_lease_count"] == 2
    # Consuming the first does not invalidate the second.
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=first_id)
    assert service.get_status()["frame_lease_count"] == 1
    service.apply_manual(BED, PERSON, None, actor="web", frame_id=second_id)
    assert service.get_status()["frame_lease_count"] == 0
    with pytest.raises(ConflictError):
        service.apply_manual(BED, PERSON, None, actor="web", frame_id=first_id)


def test_gap_blocks_old_frame_even_if_cached_and_connected_flag_was_stale(tmp_path):
    settings = make_settings(tmp_path)
    service, clock, _ = make_service(tmp_path, settings=settings)
    service.process_frame(make_frame(85), now=clock.monotonic(), wall=clock.wall())
    old = lease_current(service)
    service.process_frame_gap()
    assert service.get_status()["camera_connected"] is False
    assert service.get_status()["stream_generation"] >= 1
    with pytest.raises(ConflictError):
        service.apply_manual(BED, PERSON, None, actor="web", frame_id=old)
    with pytest.raises(ConflictError):
        service.get_preview_with_lease("current", lease_seconds=5.0)
    service.process_frame(make_frame(86), now=clock.monotonic(), wall=clock.wall())
    assert service.get_status()["camera_connected"] is True
    assert service.get_preview_with_lease("current", lease_seconds=5.0)[1] is not None

def test_lease_identity_is_epoch_scoped_and_not_reused_across_service_instances(tmp_path):
    """Old-browser lease from a previous process cannot apply to a new instance."""
    settings = make_settings(tmp_path)
    # Both services share the same store path (restart scenario).
    first, clock1, store1 = make_service(tmp_path, settings=settings)
    first.process_frame(make_frame(90), now=clock1.monotonic(), wall=clock1.wall())
    old_lease = lease_current(first)
    old_epoch = first.get_status()["lease_epoch"]
    assert old_lease.startswith(f"lease:{old_epoch}:")
    assert first.get_status()["service_instance_id"] == old_epoch

    # A new service process opens the same store with a fresh random epoch.
    second, clock2, store2 = make_service(tmp_path, settings=settings)
    second.process_frame(make_frame(91), now=clock2.monotonic(), wall=clock2.wall())
    new_epoch = second.get_status()["lease_epoch"]
    assert new_epoch != old_epoch
    with pytest.raises(ConflictError):
        second.apply_manual(BED, PERSON, None, actor="old-browser", frame_id=old_lease)
    assert store2.current is None
    # Same-epoch lease from first is also unknown in second (separate instance).
    fresh_lease = lease_current(second)
    assert fresh_lease.startswith(f"lease:{new_epoch}:")
    assert fresh_lease != old_lease
    result = second.apply_manual(BED, PERSON, None, actor="new-client", frame_id=fresh_lease)
    assert result["current"]["version"] == 1

    # Old browser lease is also invalid on a fresh service after another restart.
    third, clock3, store3 = make_service(tmp_path, settings=settings)
    third.process_frame(make_frame(92), now=clock3.monotonic(), wall=clock3.wall())
    with pytest.raises(ConflictError):
        third.apply_manual(BED, PERSON, None, actor="old-browser", frame_id=fresh_lease)
    assert store3.current["version"] == 1


def test_lease_ids_are_safe_strings_and_malformed_ids_are_422(tmp_path):
    settings = make_settings(tmp_path)
    service, clock, _ = make_service(tmp_path, settings=settings)
    service.process_frame(make_frame(93), now=clock.monotonic(), wall=clock.wall())
    first = lease_current(service)
    second = lease_current(service)
    pattern = re.compile(r"^lease:[0-9a-f]{24}:[1-9][0-9]{0,8}$")
    assert pattern.fullmatch(first)
    assert pattern.fullmatch(second)
    assert first != second
    for bad in ("", "lease", "lease:abc:1", "lease:000000000000000000000000:0", "x" * 129):
        with pytest.raises(ValidationError):
            service.apply_manual(BED, PERSON, None, actor="web", frame_id=bad)
    with pytest.raises(ValidationError):
        service.apply_manual(BED, PERSON, None, actor="web", frame_id=123)

# ---- sofa / bed effective-area semantics ---------------------------------


def _counting_detector(service):
    """Wrap the fake detector to expose the bbox of the tracked main person."""

    class _Recording(FakeDetector):
        def __init__(self, inner):
            super().__init__(inner.detections)
            self._inner = inner
            self._service = service

        def detect(self, frame):
            result = super().detect(frame)
            return result

    return _Recording(service._detector)


def test_sofa_effective_calibration_tracks_motion_without_detection(tmp_path):
    """Sofa is the effective area when person_roi lies on the sofa (bed absent)."""

    settings = make_settings(
        tmp_path, events={"bed_motion_confirm_frames": 1, "end_grace_seconds": 0.5}
    )
    nas = FakeNas()
    service, clock, store = make_service(
        tmp_path,
        settings=settings,
        detector=FakeDetector([detection(SOFA_PERSON, 0.9)]),
        pose=FakePose([]),
        nas_client=nas,
    )
    service.process_frame(make_frame(30), now=clock.monotonic(), wall=clock.wall())
    current = service.apply_manual(
        None,
        SOFA_PERSON,
        None,
        actor="web",
        frame_id=lease_current(service),
        sofa_roi=SOFA,
    )["current"]
    assert current["bed_roi"] is None
    assert current["sofa_roi"] == SOFA
    assert current["effective_area"] == "sofa"

    # Person in the sofa ROI: main person is tracked, no other_person, no bed_motion.
    service.process_frame(make_frame(30), now=clock.monotonic(), wall=clock.wall())
    service.process_frame(make_frame(30), now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert nas.payloads == []
    assert service._other_streak == 0
    assert service._motion_streak == 0

    # No person detected, image changes: the frame-diff fallback uses the sofa
    # area (not the always-None bed_roi) and still drives bed_motion.
    service._detector.detections = []
    clock.advance(1.0)
    service.process_frame(make_frame(45), now=clock.monotonic(), wall=clock.wall())
    clock.advance(1.0)
    service.process_frame(make_frame(46), now=clock.monotonic(), wall=clock.wall())
    clock.advance(1.0)
    service.process_frame(make_frame(46), now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    assert [p["event_types"] for p in nas.payloads] == [["bed_motion"]]


def test_person_roi_has_priority_over_the_effective_area(tmp_path):
    """A detection inside person_roi outranks one that is only in the area."""

    settings = make_settings(
        tmp_path, events={"bed_motion_confirm_frames": 1, "end_grace_seconds": 1.0}
    )
    detector = FakeDetector([detection([0.0, 0.0, 0.05, 0.05], 0.9)])
    service, clock, _ = make_service(tmp_path, settings=settings, detector=detector)
    service.process_frame(make_frame(31), now=clock.monotonic(), wall=clock.wall())
    # Sofa calibration whose person_roi is a small region inside the sofa.
    small_person = [0.45, 0.45, 0.65, 0.6]
    service.apply_manual(
        None,
        small_person,
        None,
        actor="web",
        frame_id=lease_current(service),
        sofa_roi=SOFA,
    )
    # A person whose centre is in the sofa area but outside person_roi is only
    # the fallback: without another candidate it is still the main person.
    outside = [0.8, 0.5, 0.95, 0.85]
    detector.detections = [detection(outside, 0.9)]
    service.process_frame(make_frame(31), now=clock.monotonic(), wall=clock.wall())
    assert service._prev_main_bbox == pytest.approx(outside, abs=1e-9)
    assert service._other_streak == 0

    # When a person inside person_roi exists, it wins even with a lower
    # confidence because person_roi has the first priority.
    inside = [0.5, 0.47, 0.55, 0.55]
    detector.detections = [detection(outside, 0.95), detection(inside, 0.5)]
    service.process_frame(make_frame(31), now=clock.monotonic(), wall=clock.wall())
    assert service._prev_main_bbox == pytest.approx(inside, abs=1e-9)


def test_bed_and_sofa_together_use_the_area_holding_the_person(tmp_path):
    """Legacy/combined entries: the person's area is the effective one."""

    settings = make_settings(
        tmp_path, events={"bed_motion_confirm_frames": 1, "end_grace_seconds": 1.0}
    )
    service, clock, _ = make_service(tmp_path, settings=settings)
    service.process_frame(make_frame(32), now=clock.monotonic(), wall=clock.wall())
    current = service.apply_manual(
        BED,
        SOFA_PERSON,
        None,
        actor="web",
        frame_id=lease_current(service),
        sofa_roi=SOFA,
    )["current"]
    assert current["effective_area"] == "sofa"
    assert current["bed_roi"] == BED and current["sofa_roi"] == SOFA

    # Explicit override wins over the derived area.
    service.process_frame(make_frame(32), now=clock.monotonic(), wall=clock.wall())
    overridden = service.apply_manual(
        BED,
        SOFA_PERSON,
        None,
        actor="web",
        frame_id=lease_current(service),
        sofa_roi=SOFA,
        effective_area="bed",
    )["current"]
    assert overridden["effective_area"] == "bed"


def test_sofa_area_only_proposal_becomes_pending_with_sofa_effective(tmp_path):
    proposal_json = json.dumps(
        {
            "bed_roi": None,
            "sofa_roi": SOFA,
            "person_roi": SOFA_PERSON,
            "other_person_roi": None,
            "confidence": 0.8,
        }
    )
    caption = FakeCaptionClient(proposal_json)
    service, clock, store = make_service(
        tmp_path, settings=make_settings(tmp_path), caption_client=caption
    )
    service.process_frame(make_frame(33), now=clock.monotonic(), wall=clock.wall())
    result = service.propose_api("web")
    pending = result["pending"]
    assert pending["bed_roi"] is None
    assert pending["sofa_roi"] == SOFA
    assert pending["effective_area"] == "sofa"
    assert store.current is None
    confirmed = service.confirm("web", pending["proposal_id"])
    assert confirmed["current"]["bed_roi"] is None
    assert confirmed["current"]["effective_area"] == "sofa"


def test_proposal_with_both_areas_keeps_only_the_persons_area(tmp_path):
    # Model returns the bed and the sofa plus a person on the sofa: the sofa
    # is the effective area and the bed is dropped from the proposal.
    on_sofa = json.dumps(
        {
            "bed_roi": BED,
            "sofa_roi": SOFA,
            "person_roi": SOFA_PERSON,
            "confidence": 0.8,
        }
    )
    caption = FakeCaptionClient(on_sofa)
    service, clock, store = make_service(
        tmp_path, settings=make_settings(tmp_path), caption_client=caption
    )
    service.process_frame(make_frame(34), now=clock.monotonic(), wall=clock.wall())
    pending = service.propose_api("web")["pending"]
    assert pending["bed_roi"] is None and pending["sofa_roi"] == SOFA
    assert pending["effective_area"] == "sofa"

    # A person on the bed keeps the bed and drops the sofa.
    on_bed = json.dumps(
        {
            "bed_roi": BED,
            "sofa_roi": SOFA,
            "person_roi": PERSON,
            "confidence": 0.8,
        }
    )
    caption2 = FakeCaptionClient(on_bed)
    service2, clock2, store2 = make_service(
        tmp_path / "bed", settings=make_settings(tmp_path / "bed"), caption_client=caption2
    )
    service2.process_frame(make_frame(34), now=clock2.monotonic(), wall=clock2.wall())
    pending2 = service2.propose_api("web")["pending"]
    assert pending2["bed_roi"] == BED and pending2["sofa_roi"] is None
    assert pending2["effective_area"] == "bed"


def test_proposal_requires_ten_percent_person_coverage(tmp_path):
    caption = FakeCaptionClient(
        json.dumps(
            {
                "bed_roi": BED,
                "person_roi": [0.0, 0.0, 0.1, 0.1],
                "confidence": 0.8,
            }
        )
    )
    service, clock, store = make_service(
        tmp_path, settings=make_settings(tmp_path), caption_client=caption
    )
    service.process_frame(make_frame(35), now=clock.monotonic(), wall=clock.wall())
    with pytest.raises(UpstreamError):
        service.propose_api("web")
    assert store.pending is None


def test_auto_proposal_with_sofa_area_keeps_effective_area(tmp_path):
    settings = make_settings(tmp_path, events={"cooldown_seconds": 5.0})
    proposal_json = json.dumps(
        {
            "bed_roi": None,
            "sofa_roi": SOFA,
            "person_roi": SOFA_PERSON,
            "confidence": 0.8,
        }
    )
    caption = FakeCaptionClient(proposal_json)
    shifted_flag = {"value": False}
    service, clock, store = make_service(
        tmp_path,
        settings=settings,
        detector=FakeDetector([]),
        caption_client=caption,
        shift_detector_factory=lambda ref: (lambda frame: shifted_flag["value"]),
    )
    frame = make_frame(36)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service.apply_manual(
        None, SOFA_PERSON, None, actor="web", frame_id=lease_current(service), sofa_roi=SOFA
    )
    service.set_auto_recalibrate(True)
    shifted_flag["value"] = True
    clock.advance(1.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(2.0)
    pending = store.pending
    assert pending is not None and pending["source"] == "auto"
    assert pending["bed_roi"] is None and pending["sofa_roi"] == SOFA
    assert pending["effective_area"] == "sofa"
    assert store.current["version"] == 1


def test_manual_requires_an_area_and_ten_percent_within_it(tmp_path):
    service, clock, store = make_service(tmp_path, settings=make_settings(tmp_path))
    service.process_frame(make_frame(37), now=clock.monotonic(), wall=clock.wall())
    lease = lease_current(service)
    with pytest.raises(ValidationError) as excinfo:
        service.apply_manual(None, PERSON, None, actor="web", frame_id=lease)
    assert "bed_roi or sofa_roi is required" in str(excinfo.value)
    with pytest.raises(ValidationError) as excinfo:
        service.apply_manual(None, [0.0, 0.0, 0.3, 0.3], None, actor="web", frame_id=lease, sofa_roi=SOFA)
    assert "covered by sofa_roi" in str(excinfo.value)
    with pytest.raises(ValidationError) as excinfo:
        service.apply_manual(BED, [0.0, 0.0, 0.1, 0.1], None, actor="web", frame_id=lease)
    assert "covered by bed_roi" in str(excinfo.value)
    assert store.current is None
def test_proposal_prompt_mentions_sofa_and_the_priority(tmp_path):
    caption = FakeCaptionClient("{}")
    service, clock, _ = make_service(
        tmp_path, settings=make_settings(tmp_path), caption_client=caption
    )
    service.process_frame(make_frame(38), now=clock.monotonic(), wall=clock.wall())
    with pytest.raises(UpstreamError):
        service.propose_api("web")
    prompt = caption.calls[0][0]
    assert "sofa_roi" in prompt and "bed_roi" in prompt
    assert "first priority" in prompt
    assert "10%" in prompt
