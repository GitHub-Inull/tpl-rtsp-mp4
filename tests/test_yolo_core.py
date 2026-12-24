"""Config, vision proposal parsing, lazy detector and camera source tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest
import yaml

from test_yolo_helpers import BED, EXAMPLE, OTHER, PERSON, make_settings
from tools.yolo_monitor.camera import OpenCvFrameSource, build_frame_source
from tools.yolo_monitor.config import (
    ConfigError,
    load_config,
    redact_source,
    resolve_source,
    service_token,
)
from tools.yolo_monitor.detector import (
    Detection,
    UltralyticsPersonDetector,
    UltralyticsPoseEstimator,
    build_detectors,
    parse_person_detections,
    parse_pose_observations,
    resolve_device,
)
from tools.yolo_monitor.rois import RoiValidationError, validate_calibration_rois
from tools.yolo_monitor.vision import (
    ProposalParseError,
    build_proposal_prompt,
    build_vision_client,
    event_caption_prompt,
    parse_proposal_response,
)


def _write_yaml(path, data):
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_example_config_loads_with_placeholders_and_no_door_schema(tmp_path):
    settings = load_config(EXAMPLE)
    text = EXAMPLE.read_text(encoding="utf-8")
    raw = yaml.safe_load(text)
    assert "door_roi" not in text
    assert "stream2" in text
    assert "YOLO_SERVICE_TOKEN" in text
    assert "NAS_API_URL" in text
    assert "API_TOKEN" in text
    assert "reasoning_effort" in raw["vision"]
    assert "ultralytics==" not in text.lower()
    assert settings.camera_id == "camera2"
    assert settings.stream_id == "camera2"
    assert settings.event_camera_id == "camera1"
    assert settings.source == "env:YOLO_CAMERA_SOURCE"
    assert settings.events.min_event_duration_ms == 1
    assert settings.events.max_thumbnail_bytes == 2 * 1024 * 1024
    assert settings.events.event_queue_maxsize > 1
    assert settings.camera.frame_lease_max_count == 8
    assert settings.camera.frame_lease_max_ttl_seconds == 30.0
    assert settings.camera.loop_interval_seconds > 0
    assert settings.events.cooldown_seconds > 0
    assert settings.models.device == "auto"
    assert settings.vision.max_clip_frames == 3
    assert Path(settings.store) == (EXAMPLE.parent / "data" / "calibration.json").resolve()
    assert Path(settings.reference_dir) == (EXAMPLE.parent / "data" / "refs").resolve()
    # The fake token/key never belongs in the config object.
    assert "service_token" not in settings.__dict__
    assert not hasattr(settings, "api_key")


def test_config_rejects_unknown_keys_duplicates_and_invalid_values(tmp_path):
    base = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    bad_cases = [
        {**base, "unknown_section": {}},
        {**base, "models": {**base["models"], "device": "tpu:0"}},
        {**base, "models": {**base["models"], "confidence": 2}},
        {**base, "vision": {**base["vision"], "reasoning_effort": "extreme"}},
        {**base, "vision": {**base["vision"], "url": "http://example.invalid/v1"}},
        {**base, "vision": {**base["vision"], "grid": 9}},
        {**base, "events": {**base["events"], "cooldown_seconds": -1}},
        {**base, "roi_limits": {**base["roi_limits"], "bed_min_area": 0.9, "bed_max_area": 0.1}},
        {**base, "service_token_env": "not a var!"},
        {**base, "camera_id": "bad camera id"},
        {**base, "source": "rtsp://user:pass@host/stream2 with space"},
    ]
    for index, data in enumerate(bad_cases):
        path = _write_yaml(tmp_path / f"bad_{index}.yaml", data)
        with pytest.raises(ConfigError):
            load_config(path)
    duplicate = tmp_path / "duplicate.yaml"
    duplicate.write_text("camera_id: camera2\ncamera_id: camera3\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(duplicate)


def test_config_resolves_relative_paths_and_source_env(tmp_path):
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["store"] = "./state/cal.json"
    data["reference_dir"] = "./state/refs"
    data["source"] = "env:CAMERA_SOURCE_TEST"
    path = _write_yaml(tmp_path / "config.yaml", data)
    settings = load_config(path)
    assert settings.store == str((tmp_path / "state" / "cal.json").resolve())
    assert settings.reference_dir == str((tmp_path / "state" / "refs").resolve())
    assert resolve_source(settings, {"CAMERA_SOURCE_TEST": "rtsp://host/stream2"}) == "rtsp://host/stream2"
    assert resolve_source(settings, {}) is None
    assert service_token(settings, {"YOLO_SERVICE_TOKEN": "  abc  "}) == "abc"
    assert service_token(settings, {}) == ""
    redacted = redact_source("rtsp://user:secret@camera.local:554/live/stream2?key=leak")
    assert redacted == "rtsp://camera.local:554"
    assert "secret" not in redacted
    assert "leak" not in redacted


def test_roi_validation_has_no_door_and_enforces_geometry():
    rois = validate_calibration_rois(BED, PERSON, OTHER)
    assert rois.bed_roi == BED
    assert rois.person_roi == PERSON
    assert rois.other_person_roi == OTHER
    with pytest.raises(RoiValidationError):
        validate_calibration_rois([0, 0, 0, 0], PERSON, None)
    with pytest.raises(RoiValidationError):
        validate_calibration_rois(BED, PERSON, PERSON)
    assert "door_roi" not in json.dumps(rois.to_dict())


def test_vision_proposal_parsing_accepts_boxes_and_grid_cells():
    text = json.dumps(
        {
            "bed_roi": ["B2", "B3", "C2", "C3"],
            "person_roi": PERSON,
            "other_person_roi": None,
            "confidence": 0.9,
            "notes": "ok",
        }
    )
    proposal = parse_proposal_response(text, 4)
    assert proposal.bed_roi == [0.25, 0.25, 0.75, 0.75]
    assert proposal.person_roi == PERSON
    assert proposal.other_person_roi is None
    assert proposal.confidence == 0.9
    alias = parse_proposal_response(
        json.dumps({"bed": BED, "person": PERSON, "other_person": OTHER}), 4
    )
    assert alias.other_person_roi == OTHER
    assert alias.confidence == 0.5
    prompt = build_proposal_prompt(4)
    assert "bed_roi" in prompt and "person_roi" in prompt and "other_person_roi" in prompt
    assert "door_roi" not in prompt
    assert "bed_motion" in event_caption_prompt(["bed_motion"])
    assert "other_person" in event_caption_prompt(["other_person"])


@pytest.mark.parametrize(
    "payload",
    [
        {"person_roi": PERSON, "confidence": 0.5},
        {"bed_roi": BED, "confidence": 0.5},
        {"bed_roi": BED, "person_roi": PERSON, "door_roi": [0, 0, 1, 1], "confidence": 0.5},
        {"bed_roi": BED, "person_roi": PERSON, "confidence": 1.5},
        {"bed_roi": BED, "person_roi": PERSON, "confidence": True},
        {"bed_roi": [0, 0, 0, 0], "person_roi": PERSON, "confidence": 0.5},
        {"bed_roi": BED, "person_roi": [0.0, 0.0, 0.1, 0.1], "confidence": 0.5},
        {"bed_roi": BED, "person_roi": PERSON, "other_person_roi": PERSON, "confidence": 0.5},
    ],
)
def test_vision_proposal_parsing_rejects_invalid_responses(payload):
    with pytest.raises(ProposalParseError):
        parse_proposal_response(json.dumps(payload), 4)
    with pytest.raises(ProposalParseError):
        parse_proposal_response("not json", 4)


def test_vision_client_is_optional_and_uses_reasoning_effort(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    assert build_vision_client(settings, {"YOLO_VISION_API_KEY": ""}) is None
    assert build_vision_client(settings, {}) is None
    client = build_vision_client(settings, {"YOLO_VISION_API_KEY": "dummy"})
    assert client is not None
    assert client.config.reasoning_effort == settings.vision.reasoning_effort
    assert client.config.model == settings.vision.model
    assert client.config.api_key_env == "YOLO_VISION_API_KEY"


def test_resolve_device_auto_cpu_and_cuda_fallback():
    assert resolve_device("cpu", cuda_available=lambda: True) == ("cpu", False, "")
    assert resolve_device("auto", cuda_available=lambda: True) == ("cuda:0", False, "")
    device, degraded, note = resolve_device("auto", cuda_available=lambda: False)
    assert (device, degraded) == ("cpu", False)
    assert "CPU" in note
    device, degraded, note = resolve_device("cuda:0", cuda_available=lambda: False)
    assert (device, degraded) == ("cpu", True)
    assert "falling back" in note
    assert resolve_device("cuda:0", cuda_available=lambda: True) == ("cuda:0", False, "")


def test_real_detector_wrappers_are_lazy_and_do_not_import_ultralytics():
    assert "ultralytics" not in sys.modules
    # Importing the service modules must not pull in ultralytics/torch.
    import tools.yolo_monitor.app  # noqa: F401
    import tools.yolo_monitor.service  # noqa: F401

    assert "ultralytics" not in sys.modules
    assert "torch" not in sys.modules
    detector = UltralyticsPersonDetector("yolov8n.pt", device="cpu")
    pose = UltralyticsPoseEstimator("yolov8n-pose.pt", device="cpu")
    assert detector._model is None and pose._model is None
    assert "ultralytics" not in sys.modules


class _FakeTensor:
    def __init__(self, data):
        self._data = data

    def cpu(self):
        return self

    def numpy(self):
        return np.asarray(self._data)

    def tolist(self):
        return self._data


class _FakeBoxes:
    def __init__(self, boxes, confs, classes):
        self.xyxy = _FakeTensor(boxes)
        self.conf = _FakeTensor(confs)
        self.cls = _FakeTensor(classes)


class _FakeResult:
    def __init__(self, boxes=None, keypoints=None, names=None):
        self.boxes = boxes
        self.keypoints = keypoints
        self.names = names


def test_parse_person_detections_normalizes_and_filters():
    boxes = _FakeBoxes(
        [[20, 30, 80, 85], [0, 0, 10, 10], [90, 90, 80, 80]],
        [0.9, 0.8, 0.7],
        [0.0, 1.0, 0.0],
    )
    results = [_FakeResult(boxes=boxes, names={0: "person", 1: "car"})]
    detections = parse_person_detections(results, 100, 100)
    assert len(detections) == 1
    assert isinstance(detections[0], Detection)
    assert detections[0].bbox == pytest.approx((0.2, 0.3, 0.8, 0.85))
    assert detections[0].confidence == 0.9
    # Without names, class 0 is treated as person and class 1 is ignored.
    detections2 = parse_person_detections([_FakeResult(boxes=boxes)], 100, 100)
    assert len(detections2) == 1
    assert parse_person_detections([], 100, 100) == []
    assert parse_person_detections([_FakeResult(boxes=None)], 100, 100) == []


def test_parse_pose_observations_normalizes_keypoints_and_bbox():
    class _KP:
        xy = _FakeTensor([[[20, 30], [40, 50], [60, 70]]])
        conf = _FakeTensor([[0.9, 0.8, 0.1]])

    boxes = _FakeBoxes([[10, 20, 80, 90]], [0.85], [0.0])
    results = [_FakeResult(boxes=boxes, keypoints=_KP())]
    poses = parse_pose_observations(results, 100, 100)
    assert len(poses) == 1
    assert poses[0].bbox == pytest.approx((0.1, 0.2, 0.8, 0.9))
    assert poses[0].confidence == 0.85
    assert poses[0].keypoints[0] == pytest.approx((0.2, 0.3, 0.9))
    assert len(poses[0].keypoints) == 3
    # Pose without boxes derives the bbox from visible keypoints.
    poses2 = parse_pose_observations([_FakeResult(boxes=None, keypoints=_KP())], 100, 100)
    assert len(poses2) == 1
    assert poses2[0].bbox == pytest.approx((0.2, 0.3, 0.6, 0.7))


def test_build_detectors_respects_device_without_loading_models(tmp_path):
    settings = make_settings(tmp_path, models={"device": "cuda:0"})
    detector, pose, device, degraded, note = build_detectors(
        settings, cuda_available=lambda: False
    )
    assert device == "cpu" and degraded is True and "falling back" in note
    assert detector._model is None and pose._model is None
    detector2, pose2, device2, degraded2, _ = build_detectors(
        settings, cuda_available=lambda: True
    )
    assert device2 == "cuda:0" and degraded2 is False
    assert detector2.device == "cuda:0" and pose2.device == "cuda:0"


def test_camera_source_builds_from_env_without_connecting(tmp_path):
    settings = make_settings(tmp_path)
    assert build_frame_source(settings, {}) is None
    source = build_frame_source(
        settings, {"YOLO_CAMERA_SOURCE": "rtsp://user:secret@host:554/live/stream2"}
    )
    assert isinstance(source, OpenCvFrameSource)
    assert source.open_count == 0
    assert source.source.endswith("/stream2")
