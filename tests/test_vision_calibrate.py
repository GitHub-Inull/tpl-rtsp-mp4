"""Tests for grid calibration, API client, parsing and multi-frame consensus.

All API calls are mocked: no network, no real camera and no real credentials.
"""

from __future__ import annotations

import base64
import io
import json
import socket
import threading
import time
import types
import urllib.error
import urllib.request

import cv2
import numpy as np
import pytest

from tools.camera_watch import api_client as api_client_module
from tools.camera_watch import calibrate as calibrate_module
from tools.camera_watch.api_client import (
    ApiConfigError,
    ApiHttpError,
    ApiInFlightLimitError,
    ApiProtocolError,
    ApiResponseTooLargeError,
    ApiTimeoutError,
    ApiTransportError,
    MissingApiKeyError,
    VisionApiClient,
    VisionApiConfig,
    build_vision_request_body,
)
from tools.camera_watch.calibrate import (
    CalibrationConfig,
    CalibrationError,
    CalibrationFrame,
    CalibrationInputError,
    CalibrationObservation,
    CalibrationParseError,
    GridSpec,
    build_calibration_prompt,
    calibrate_and_save,
    calibrate_images,
    cell_to_roi,
    cells_to_roi,
    encode_grid_jpeg,
    extract_json_object,
    find_consensus,
    load_image_file,
    main,
    parse_calibration_response,
    render_grid,
)
from tools.camera_watch.roi_store import (
    ConfigWriteError,
    ReferenceFrameError,
    RoiStore,
)


def make_image(seed=1, shape=(180, 320)):
    rng = np.random.default_rng(seed)
    image = rng.integers(0, 255, (shape[0], shape[1], 3), dtype=np.uint8)
    image = cv2.GaussianBlur(image, (5, 5), 1.0)
    for _ in range(5):
        x = int(rng.integers(0, shape[1] - 40))
        y = int(rng.integers(0, shape[0] - 30))
        color = tuple(int(v) for v in rng.integers(0, 255, 3))
        cv2.rectangle(image, (x, y), (x + 30, y + 20), color, -1)
    return image


def monochrome_image(shape=(120, 160, 3), seed=5):
    rng = np.random.default_rng(seed)
    gray = rng.integers(20, 235, shape[:2], dtype=np.uint8)
    gray = cv2.GaussianBlur(gray, (5, 5), 1.0)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


def frame_variant(seed=1, shape=(180, 320)):
    """Distinct (non-duplicate) synthetic calibration frames."""

    return make_image(seed=seed, shape=shape)


GOOD_JSON = '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9, "notes": "ok"}'


class FakeClient:
    def __init__(self, responses=(), model="mock-vision"):
        self.responses = list(responses)
        self.calls: list[tuple[str, bytes]] = []
        self.config = types.SimpleNamespace(model=model)

    def chat(self, prompt: str, image_bytes: bytes) -> str:
        self.calls.append((prompt, bytes(image_bytes)))
        if not self.responses:
            raise AssertionError("unexpected API call")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, timeout, max_bytes):
        self.requests.append((request, timeout, max_bytes))
        if not self.responses:
            raise AssertionError("unexpected HTTP call")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def envelope(content: str) -> bytes:
    return json.dumps(
        {"choices": [{"message": {"content": content}}]}
    ).encode("utf-8")


def readiness(**overrides):
    values = {
        "url": "https://example.test/v1/chat/completions",
        "model": "vision-test",
        "api_key_env": "TEST_CAMERA_WATCH_KEY",
        "max_retries": 2,
        "timeout": 5.0,
        "max_response_bytes": 4096,
    }
    values.update(overrides)
    return VisionApiConfig(**values)


# ----------------------------------------------------------------------- grid
def test_grid_labels_and_cell_mapping_for_4x4():
    assert GridSpec.from_value(4).labels() == [
        "A1", "A2", "A3", "A4",
        "B1", "B2", "B3", "B4",
        "C1", "C2", "C3", "C4",
        "D1", "D2", "D3", "D4",
    ]
    assert cell_to_roi("A1") == pytest.approx([0.0, 0.0, 0.25, 0.25])
    assert cell_to_roi("D4") == pytest.approx([0.75, 0.75, 1.0, 1.0])
    assert cell_to_roi("C2") == pytest.approx([0.25, 0.5, 0.5, 0.75])
    assert cell_to_roi("a1") == pytest.approx([0.0, 0.0, 0.25, 0.25])
    # Union takes the bounding box of the cells.
    assert cells_to_roi(["C2", "C3"]) == pytest.approx([0.25, 0.5, 0.75, 0.75])
    assert cells_to_roi(["C2", "D3"]) == pytest.approx([0.25, 0.5, 0.75, 1.0])
    assert cells_to_roi(["A1", "A1"]) == pytest.approx([0.0, 0.0, 0.25, 0.25])


def test_grid_supports_5x5_and_rejects_bad_sizes_or_labels():
    assert GridSpec.from_value("5x5").labels()[-1] == "E5"
    assert GridSpec.from_value(5).rows == 5
    assert cell_to_roi("E5", 5) == pytest.approx([0.8, 0.8, 1.0, 1.0])
    for bad in ("A0", "A6", "E1", "1A", "A-1", "", "A1B", 3, None):
        with pytest.raises(CalibrationError):
            cell_to_roi(bad)
    for bad_grid in (1, 9, 0, "1x1", "9x9", "x", None, True):
        with pytest.raises(CalibrationError):
            GridSpec.from_value(bad_grid)
    with pytest.raises(CalibrationError):
        cells_to_roi([])
    with pytest.raises(CalibrationError):
        cells_to_roi("C2")  # string is not a list of cells


def test_render_grid_copy_labels_and_gray_support():
    image = make_image()
    original = image.copy()
    rendered = render_grid(image, 4)
    assert rendered.shape == image.shape
    assert rendered is not image
    assert np.array_equal(image, original)
    assert not np.array_equal(rendered, image)
    # Grid lines add strong green pixels to a normally balanced image.
    green = (
        (rendered[:, :, 1].astype(int) - rendered[:, :, 0].astype(int) > 60)
        & (rendered[:, :, 1].astype(int) - rendered[:, :, 2].astype(int) > 60)
    )
    assert int(green.sum()) > 100

    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    rendered_gray = render_grid(gray, 5)
    assert rendered_gray.shape == (gray.shape[0], gray.shape[1], 3)


def test_encode_grid_jpeg_is_a_jpeg_with_grid():
    image = monochrome_image()
    payload = encode_grid_jpeg(image, 4)
    assert payload.startswith(b"\xff\xd8")
    decoded = cv2.imdecode(np.frombuffer(payload, np.uint8), cv2.IMREAD_COLOR)
    assert decoded.shape == image.shape
    green = (
        (decoded[:, :, 1].astype(int) - decoded[:, :, 0].astype(int) > 50)
        & (decoded[:, :, 1].astype(int) - decoded[:, :, 2].astype(int) > 50)
    )
    assert int(green.sum()) > 50


def test_prompt_names_grid_and_json_only_output():
    prompt = build_calibration_prompt(4)
    assert "A1" in prompt and "D4" in prompt
    assert "JSON" in prompt
    assert "confidence" in prompt and "bed" in prompt and "door" in prompt
    prompt5 = build_calibration_prompt(5)
    assert "E5" in prompt5


# ---------------------------------------------------------------------- parsing
def test_parse_code_fenced_cells_and_plain_boxes():
    observation = parse_calibration_response("```json\n" + GOOD_JSON + "\n```")
    assert observation.bed_roi == pytest.approx([0.25, 0.5, 0.75, 0.75])
    assert observation.door_roi is None
    assert observation.confidence == pytest.approx(0.9)

    text = (
        "Here is the result:\n"
        '{"bed": [0.2, 0.3, 0.8, 0.9], "door": [0.8, 0.0, 1.0, 0.3], '
        '"confidence": 0.8, "notes": "day"}'
    )
    observation = parse_calibration_response(text)
    assert observation.bed_roi == pytest.approx([0.2, 0.3, 0.8, 0.9])
    assert observation.door_roi == pytest.approx([0.8, 0.0, 1.0, 0.3])
    assert observation.confidence == pytest.approx(0.8)

    empty_door = parse_calibration_response(
        '{"bed": ["C2"], "door": [], "confidence": 1}'
    )
    assert empty_door.door_roi is None
    assert empty_door.bed_roi == pytest.approx([0.25, 0.5, 0.5, 0.75])


def test_extract_first_json_object_and_reject_non_json():
    assert extract_json_object('prefix {"a": 1} suffix') == {"a": 1}
    assert extract_json_object("```json\n{\"a\": 1}\n```") == {"a": 1}
    with pytest.raises(CalibrationParseError):
        extract_json_object("no object here")
    with pytest.raises(CalibrationParseError):
        extract_json_object("")
    with pytest.raises(CalibrationParseError):
        extract_json_object("[" * 1000 + "]" * 1000)
    with pytest.raises(CalibrationParseError):
        extract_json_object("{" + " " * (1_048_576 + 1))
    with pytest.raises(CalibrationParseError):
        extract_json_object(123)


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "{}",
        '{"bed": [], "confidence": 0.9}',
        '{"bed": null, "confidence": 0.9}',
        '{"bed": ["E5"], "confidence": 0.9}',
        '{"bed": [0.1, 0.2, 0.3], "confidence": 0.9}',
        '{"bed": [0.1, 0.2, 0.3, 0.4, 0.5], "confidence": 0.9}',
        '{"bed": [0.9, 0.2, 0.8, 0.4], "confidence": 0.9}',
        '{"bed": [-0.1, 0.2, 0.5, 0.5], "confidence": 0.9}',
        '{"bed": [0.0, 0.0, 0.1, 0.1], "confidence": 0.9}',  # bed area too small
        '{"bed": [0.1, 0.2, 0.6, 0.7], "confidence": 1.2}',
        '{"bed": [0.1, 0.2, 0.6, 0.7], "confidence": -0.1}',
        '{"bed": [0.1, 0.2, 0.6, 0.7], "confidence": "0.9"}',
        '{"bed": [0.1, 0.2, 0.6, 0.7], "confidence": true}',
        '{"bed": [0.1, 0.2, 0.6, 0.7]}',
        '{"bed": "C2", "confidence": 0.9}',
        '{"bed": [0.1, 0.2, 0.6, 0.7], "confidence": 0.9, "notes": 5}',
        # door overlaps the bed too much
        '{"bed": [0.0, 0.0, 0.5, 0.5], "door": [0.1, 0.1, 0.6, 0.6], '
        '"confidence": 0.9}',
        # door area too large
        '{"bed": [0.0, 0.0, 0.3, 0.3], "door": [0.0, 0.0, 0.8, 0.8], '
        '"confidence": 0.9}',
    ],
)
def test_parse_rejects_invalid_model_output(text):
    with pytest.raises(CalibrationParseError):
        parse_calibration_response(text)


def test_parse_allows_relaxed_overlap_only_via_explicit_limits():
    from tools.camera_watch.models import RoiLimits

    text = (
        '{"bed": [0.0, 0.0, 0.5, 0.5], "door": [0.1, 0.1, 0.6, 0.6], '
        '"confidence": 0.9}'
    )
    with pytest.raises(CalibrationParseError):
        parse_calibration_response(text)
    observation = parse_calibration_response(
        text, limits=RoiLimits(max_bed_door_iou=0.6)
    )
    assert observation.door_roi == pytest.approx([0.1, 0.1, 0.6, 0.6])


# -------------------------------------------------------------------- consensus
def observation(bed, door=None, confidence=0.9):
    return CalibrationObservation(
        bed_roi=list(bed), door_roi=list(door) if door is not None else None,
        confidence=confidence,
    )


def test_consensus_requires_minimum_frames_and_pairwise_agreement():
    bed = [0.1, 0.2, 0.5, 0.8]
    door = [0.7, 0.1, 0.9, 0.4]
    result = find_consensus([observation(bed, door)], min_consensus=2)
    assert result.ok is False and result.reason == "insufficient_frames"

    result = find_consensus(
        [observation(bed, door, 0.9), observation(bed, door, 0.8)],
        min_consensus=2,
    )
    assert result.ok is True
    assert result.consensus_count == 2
    assert result.confidence == pytest.approx(0.85)
    assert result.lowest_confidence == pytest.approx(0.8)
    assert result.representative_index == 0
    assert result.bed_roi == bed
    assert result.door_roi == door


def test_consensus_uses_largest_agreeing_group_and_breaks_door_ties():
    bed = [0.1, 0.2, 0.5, 0.8]
    other = [0.55, 0.2, 0.95, 0.8]  # disjoint from the bed, still a valid bed ROI
    door_a = [0.7, 0.1, 0.9, 0.4]
    door_b = [0.7, 0.6, 0.9, 0.8]
    result = find_consensus(
        [
            observation(bed, door_a, 0.9),
            observation(bed, door_a, 0.8),
            observation(bed, door_b, 0.95),
            observation(other, door_a, 0.99),
        ],
        min_consensus=2,
    )
    assert result.ok is True
    assert result.consensus_count == 2
    assert result.indices == [0, 1]
    assert result.representative_index == 0

    mismatch = find_consensus(
        [observation(bed, door_a, 0.9), observation(bed, door_b, 0.9)],
        min_consensus=2,
    )
    assert mismatch.ok is False and mismatch.reason == "no_consensus"


def test_consensus_requires_all_pairs_not_just_a_chain():
    a = observation([0.0, 0.0, 0.4, 0.4], confidence=0.9)
    b = observation([0.1, 0.0, 0.5, 0.4], confidence=0.9)
    c = observation([0.2, 0.0, 0.6, 0.4], confidence=0.9)
    # A-B and B-C overlap enough; A-C does not.  A 3-frame clique is impossible.
    assert find_consensus([a, b, c], min_consensus=2, min_iou=0.5).consensus_count == 2
    result = find_consensus([a, b, c], min_consensus=3, min_iou=0.5)
    assert result.ok is False
    assert result.reason == "no_consensus"
    result = find_consensus(
        [
            observation([0.0, 0.0, 0.5, 0.5], confidence=0.9),
            observation([0.1, 0.0, 0.6, 0.5], confidence=0.9),
            observation([0.2, 0.0, 0.7, 0.5], confidence=0.9),
        ],
        min_consensus=3,
        min_iou=0.5,
    )
    assert result.ok is False and result.reason == "no_consensus"


def test_consensus_low_confidence_is_pending_not_accepted():
    bed = [0.1, 0.2, 0.5, 0.8]
    result = find_consensus(
        [observation(bed, confidence=0.95), observation(bed, confidence=0.6)],
        min_consensus=2,
        min_confidence=0.7,
    )
    assert result.ok is False
    assert result.reason == "low_confidence"
    # A high-confidence agreeing subset can still be found when available.
    result = find_consensus(
        [
            observation(bed, confidence=0.95),
            observation(bed, confidence=0.9),
            observation(bed, confidence=0.4),
        ],
        min_consensus=2,
        min_confidence=0.7,
    )
    assert result.ok is True
    assert result.indices == [0, 1]


def test_consensus_rejects_invalid_thresholds():
    with pytest.raises(CalibrationInputError):
        find_consensus([], min_consensus=0)
    with pytest.raises(CalibrationInputError):
        find_consensus([], min_iou=0)
    with pytest.raises(CalibrationInputError):
        find_consensus([], min_confidence=2)


# ---------------------------------------------------------------- calibrate loop
def test_calibrate_images_calls_api_with_grid_and_returns_consensus():
    client = FakeClient(
        [
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.8}',
            '{"bed": ["A1"], "door": null, "confidence": 0.95}',
        ]
    )
    frames = [make_image(seed) for seed in (1, 2, 3)]
    result = calibrate_images(frames, client, CalibrationConfig(min_consensus=2))
    assert result.status == "accepted"
    assert result.reason == "ok"
    assert result.consensus_count == 2
    assert result.confidence == pytest.approx(0.85)
    assert result.bed_roi == pytest.approx([0.25, 0.5, 0.75, 0.75])
    assert result.door_roi is None
    assert result.representative_index == 0
    assert len(client.calls) == 3
    for prompt, payload in client.calls:
        assert "A1" in prompt and "D4" in prompt
        assert payload.startswith(b"\xff\xd8")
    # Raw model text (including notes) is not retained in the result.
    assert "Here is the result" not in json.dumps(result.to_dict())
    assert "response_text" not in result.to_dict()


def test_calibrate_images_handles_api_errors_and_invalid_responses():
    frames = [make_image(1), make_image(2)]
    api_errors = FakeClient([ApiTimeoutError("timed out"), ApiHttpError(500)])
    result = calibrate_images(frames, api_errors, CalibrationConfig())
    assert result.status == "pending"
    assert result.reason == "api_error"
    assert result.observations[0].error_type == "api_error"
    assert "timed out" in result.observations[0].error

    bad_json = FakeClient(["not json", "{}"])
    result = calibrate_images(frames, bad_json, CalibrationConfig())
    assert result.status == "pending"
    assert result.reason == "invalid_response"

    mixed = FakeClient([ApiHttpError(500), GOOD_JSON])
    result = calibrate_images(frames, mixed, CalibrationConfig(min_consensus=2))
    assert result.status == "pending"
    assert result.reason == "insufficient_frames"
    assert len([item for item in result.observations if item.ok]) == 1


def test_missing_api_key_is_not_swallowed_as_a_frame_error():
    class MissingKeyClient(FakeClient):
        def chat(self, prompt, image_bytes):
            raise MissingApiKeyError("environment variable X is not set")

    with pytest.raises(MissingApiKeyError):
        calibrate_images([make_image()], MissingKeyClient(), CalibrationConfig())


def test_max_frames_limits_api_calls():
    client = FakeClient(
        [
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9}',
        ]
    )
    result = calibrate_images(
        [make_image(index) for index in range(6)],
        client,
        CalibrationConfig(max_frames=3),
    )
    assert len(client.calls) == 3
    assert len(result.observations) == 3
    assert result.status == "accepted"


def test_min_confidence_gate_returns_pending_without_accepting():
    client = FakeClient(
        [
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.61}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.62}',
        ]
    )
    result = calibrate_images(
        [make_image(1), make_image(2)],
        client,
        CalibrationConfig(min_confidence=0.7),
    )
    assert result.status == "pending"
    assert result.reason == "low_confidence"
    assert result.consensus_count == 2


def test_old_roi_consistency_is_optional_and_camera_move_friendly():
    bed = [0.25, 0.5, 0.75, 0.75]
    client = FakeClient([GOOD_JSON, GOOD_JSON])
    result = calibrate_images(
        [make_image(1), make_image(2)],
        client,
        CalibrationConfig(),
        require_old_consistency=True,
        old_bed_roi=[0.6, 0.2, 0.95, 0.8],
    )
    assert result.status == "pending"
    assert result.reason == "old_roi_mismatch"
    # Auto-recalibration does not pass require_old_consistency, so the same
    # frames are accepted.
    client = FakeClient([GOOD_JSON, GOOD_JSON])
    result = calibrate_images(
        [make_image(1), make_image(2)],
        client,
        CalibrationConfig(),
        old_bed_roi=[0.6, 0.2, 0.95, 0.8],
    )
    assert result.status == "accepted"


def test_calibrate_and_save_persists_reference_and_version(tmp_path):
    client = FakeClient([GOOD_JSON, GOOD_JSON])
    store = RoiStore(tmp_path / "camera.json")
    result = calibrate_and_save(
        [CalibrationFrame(monochrome_image(seed=5), lighting="day"),
         CalibrationFrame(monochrome_image(seed=6), lighting="day")],
        client,
        store=store,
        config=CalibrationConfig(min_confidence=0.7, min_consensus=2),
        operator="auto",
        source="grid-api",
    )
    assert result.status == "accepted"
    assert result.saved is True
    assert result.version == 1
    assert result.reference is not None
    assert store.current_version == 1
    assert store.current["bed_roi"] == pytest.approx([0.25, 0.5, 0.75, 0.75])
    assert store.current["door_roi"] is None
    assert store.current["operator"] == "auto"
    assert store.current["source"] == "grid-api"
    reference_path = tmp_path / result.reference["path"]
    assert reference_path.is_file()
    import hashlib

    assert hashlib.sha256(reference_path.read_bytes()).hexdigest() == result.reference["sha256"]
    # The API received the grid-overlay image, but the saved reference is clean.
    grid_image = cv2.imdecode(
        np.frombuffer(client.calls[0][1], np.uint8), cv2.IMREAD_COLOR
    )
    clean_image = cv2.imdecode(
        np.frombuffer(reference_path.read_bytes(), np.uint8), cv2.IMREAD_COLOR
    )

    def green_pixels(image):
        return int(
            (
                (image[:, :, 1].astype(int) - image[:, :, 0].astype(int) > 40)
                & (image[:, :, 1].astype(int) - image[:, :, 2].astype(int) > 40)
            ).sum()
        )

    assert green_pixels(grid_image) > 30
    assert green_pixels(clean_image) == 0
    # The raw model text is not persisted in the config file.
    config_text = (tmp_path / "camera.json").read_text(encoding="utf-8")
    assert "notes" in config_text
    assert "ok" not in json.dumps(store.current["notes"])
    assert "Here is the result" not in config_text


def test_calibrate_and_save_dry_run_skips_api_and_all_writes(tmp_path):
    class NeverCalled(FakeClient):
        def chat(self, prompt, image_bytes):
            raise AssertionError("dry-run must not call the API")

    store = RoiStore(tmp_path / "camera.json")
    result = calibrate_and_save(
        [monochrome_image(), monochrome_image()],
        NeverCalled(),
        store=store,
        dry_run=True,
    )
    assert result.status == "pending"
    assert result.reason == "dry_run"
    assert result.saved is False
    assert result.dry_run is True
    assert not (tmp_path / "camera.json").exists()
    assert not (tmp_path / "refs").exists()


def test_calibrate_and_save_pending_and_failures_never_write_bad_config(tmp_path):
    store = RoiStore(tmp_path / "camera.json")
    low = FakeClient(
        [
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.5}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.5}',
        ]
    )
    result = calibrate_and_save(
        [monochrome_image(), monochrome_image()],
        low,
        store=store,
        config=CalibrationConfig(min_confidence=0.7),
    )
    assert result.status == "pending"
    assert result.saved is False
    assert not (tmp_path / "camera.json").exists()
    assert not (tmp_path / "refs").exists()

    # API failure -> pending, no writes.
    failing = FakeClient([ApiHttpError(500), ApiHttpError(500)])
    result = calibrate_and_save(
        [monochrome_image(), monochrome_image()], failing, store=store
    )
    assert result.status == "pending"
    assert result.reason == "api_error"
    assert not (tmp_path / "camera.json").exists()

    with pytest.raises(CalibrationInputError):
        calibrate_and_save(
            [monochrome_image()], FakeClient([GOOD_JSON]), store=None
        )


def test_reference_and_config_write_failures_are_reported(tmp_path, monkeypatch):
    client = FakeClient([GOOD_JSON, GOOD_JSON])
    store = RoiStore(tmp_path / "camera.json")

    def fail_reference(*args, **kwargs):
        raise ReferenceFrameError("disk full")

    monkeypatch.setattr(store, "save_reference_frame", fail_reference)
    result = calibrate_and_save(
        [monochrome_image(seed=5), monochrome_image(seed=6)], client, store=store
    )
    assert result.status == "error"
    assert result.reason == "reference_save_failed"
    assert result.saved is False
    assert not (tmp_path / "camera.json").exists()

    store2 = RoiStore(tmp_path / "camera2.json")

    def fail_config(*args, **kwargs):
        raise ConfigWriteError("replace failed")

    monkeypatch.setattr(store2, "save_calibration", fail_config)
    result = calibrate_and_save(
        [monochrome_image(seed=5), monochrome_image(seed=6)],
        FakeClient([GOOD_JSON, GOOD_JSON]),
        store=store2,
    )
    assert result.status == "error"
    assert result.reason == "config_save_failed"
    assert result.saved is False
    assert not (tmp_path / "camera2.json").exists()
    # The unreferenced reference created by this failed call is safely cleaned
    # up, and the result must not claim a saved reference.
    assert result.reference is None
    assert not list(tmp_path.glob("refs/ref_*"))


def test_newest_frames_are_used_and_original_indices_are_preserved():
    client = FakeClient(
        [
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9}',
        ]
    )
    frames = [make_image(index) for index in range(6)]
    result = calibrate_images(
        frames, client, CalibrationConfig(max_frames=3, min_consensus=2)
    )
    assert result.status == "accepted"
    # max_frames keeps the newest three original frames (indices 3,4,5).
    assert [item.index for item in result.observations] == [3, 4, 5]
    assert result.representative_index in {3, 4, 5}
    assert len(client.calls) == 3


def test_identical_frames_are_not_independent_consensus_votes():
    first = make_image(1)
    frames = [first, first.copy(), make_image(2)]
    client = FakeClient(
        [
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.8}',
        ]
    )
    result = calibrate_images(frames, client, CalibrationConfig(min_consensus=2))
    assert result.status == "accepted"
    assert len(client.calls) == 2
    assert result.observations[1].error_type == "duplicate_frame"
    assert result.consensus_count == 2

    client = FakeClient(
        [
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.8}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.7}',
        ]
    )
    result = calibrate_images(
        frames,
        client,
        CalibrationConfig(min_consensus=2, deduplicate_frames=False),
    )
    assert result.status == "accepted"
    assert len(client.calls) == 3


def test_partial_api_failure_keeps_original_frame_indices():
    frames = [make_image(1), make_image(2), make_image(3)]
    client = FakeClient(
        [
            ApiTimeoutError("timed out"),
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.95}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.8}',
        ]
    )
    result = calibrate_images(frames, client, CalibrationConfig(min_consensus=2))
    assert result.status == "accepted"
    assert [item.index for item in result.observations] == [0, 1, 2]
    assert [item.ok for item in result.observations] == [False, True, True]
    # The representative index must refer to the original frame list, not the
    # compact list of successful observations (H5).
    assert result.representative_index == 1
    assert result.consensus_count == 2


def test_calibrate_and_save_saves_the_mapped_representative_frame_and_lighting(tmp_path):
    frames = [
        CalibrationFrame(monochrome_image(seed=7), lighting="api-failure"),
        CalibrationFrame(monochrome_image(seed=5), lighting="night"),
        CalibrationFrame(monochrome_image(seed=6), lighting="day"),
    ]
    client = FakeClient(
        [
            ApiHttpError(500),
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.95}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.8}',
        ]
    )
    store = RoiStore(tmp_path / "camera.json")
    result = calibrate_and_save(
        frames, client, store=store, config=CalibrationConfig(min_consensus=2)
    )
    assert result.status == "accepted"
    assert result.representative_index == 1
    assert result.version == 1
    reference = store.current["reference"]
    assert reference["lighting"] == "night"
    reference_path = tmp_path / reference["path"]
    assert reference_path.is_file()
    import hashlib

    assert hashlib.sha256(reference_path.read_bytes()).hexdigest() == reference["sha256"]
    saved = cv2.imdecode(
        np.frombuffer(reference_path.read_bytes(), np.uint8), cv2.IMREAD_COLOR
    )
    # The saved pixels come from original frame 1, not frame 0 (the failed one)
    # and not the compressed successful-observation order.
    assert saved.shape == frames[1].image.shape
    assert float(
        np.mean(np.abs(saved.astype(int) - frames[1].image.astype(int)))
    ) < 12.0
    assert float(
        np.mean(np.abs(saved.astype(int) - frames[0].image.astype(int)))
    ) > 20.0


def test_extract_json_rejects_duplicate_keys_large_numbers_and_deep_nesting():
    with pytest.raises(CalibrationParseError):
        extract_json_object(
            '{"bed": ["C2"], "confidence": 0.9, "confidence": 0.8}'
        )
    with pytest.raises(CalibrationParseError):
        extract_json_object(
            '{"bed": ["C2"], "confidence": 0.9, "extra": '
            + "9" * 1000
            + "}"
        )
    with pytest.raises(CalibrationParseError):
        extract_json_object(
            '{"bed": ["C2"], "confidence": 0.9, "extra": 1e999}'
        )
    deep = "[" * 3000 + "]" * 3000
    with pytest.raises(CalibrationParseError):
        extract_json_object(
            '{"bed": ["C2"], "confidence": 0.9, "extra": ' + deep + "}"
        )


def test_parse_rejects_duplicate_confidence_key():
    with pytest.raises(CalibrationParseError):
        parse_calibration_response(
            '{"bed": ["C2"], "confidence": 0.9, "confidence": 0.8}'
        )


def test_config_rejects_non_finite_and_impossible_combinations():
    for bad in (
        CalibrationConfig(min_confidence=float("nan")),
        CalibrationConfig(min_confidence=float("inf")),
        CalibrationConfig(min_iou=float("nan")),
        CalibrationConfig(min_iou=0.0),
        CalibrationConfig(min_consensus=4, max_frames=3),
        CalibrationConfig(max_frames=0),
        CalibrationConfig(deduplicate_frames=True, duplicate_mean_abs_threshold=-1),
    ):
        with pytest.raises(CalibrationError):
            bad.validate()


def test_grid_drawing_rejects_tiny_images():
    tiny = np.zeros((2, 2, 3), np.uint8)
    with pytest.raises(CalibrationError):
        render_grid(tiny, 4)
    with pytest.raises(CalibrationError):
        encode_grid_jpeg(tiny, 4)


def test_load_image_limits_file_size_and_pixel_count(tmp_path, monkeypatch):
    image = write_image(tmp_path, "small.jpg")
    original = calibrate_module.MAX_INPUT_IMAGE_BYTES
    monkeypatch.setattr(calibrate_module, "MAX_INPUT_IMAGE_BYTES", 10)
    with pytest.raises(CalibrationInputError):
        load_image_file(image)
    monkeypatch.setattr(calibrate_module, "MAX_INPUT_IMAGE_BYTES", original)
    monkeypatch.setattr(calibrate_module, "MAX_INPUT_IMAGE_PIXELS", 10)
    with pytest.raises(CalibrationInputError):
        load_image_file(image)


# ------------------------------------------------------------------- API client
def test_api_config_requires_https_unless_explicitly_overridden():
    with pytest.raises(ApiConfigError):
        VisionApiClient(readiness(url="http://example.test/v1/chat/completions"))
    client = VisionApiClient(
        readiness(url="http://example.test/v1/chat/completions", allow_http=True)
    )
    assert client.config.allow_http is True
    with pytest.raises(ApiConfigError):
        VisionApiClient(readiness(url="ftp://example.test/x"))
    with pytest.raises(ApiConfigError):
        VisionApiClient(readiness(model=""))
    with pytest.raises(ApiConfigError):
        VisionApiClient(readiness(timeout=0))
    with pytest.raises(ApiConfigError):
        VisionApiClient(readiness(max_retries=-1))
    with pytest.raises(ApiConfigError):
        VisionApiClient(readiness(max_in_flight_requests=0))
    with pytest.raises(ApiConfigError):
        VisionApiClient(readiness(max_in_flight_requests=17))
    with pytest.raises(ApiConfigError):
        VisionApiClient(readiness(max_in_flight_requests=True))


def test_build_request_body_contains_model_prompt_image_and_limits():
    payload = build_vision_request_body(
        model="vision-test", prompt="hello", image_jpeg_bytes=b"\xff\xd8abc", max_tokens=123
    )
    assert payload["model"] == "vision-test"
    assert payload["max_tokens"] == 123
    content = payload["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "hello"}
    url = content[1]["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    assert base64.b64decode(url.split(",", 1)[1]) == b"\xff\xd8abc"


def test_chat_success_sends_auth_and_data_url_without_logging_secret(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "sk-super-secret-value")
    transport = FakeTransport([(200, {}, envelope('{"bed": ["C2"]}'))])
    client = VisionApiClient(readiness(), transport=transport, sleep=lambda _: None)
    content = client.chat("prompt", b"\xff\xd8image")
    assert content == '{"bed": ["C2"]}'
    assert len(transport.requests) == 1
    request, timeout, max_bytes = transport.requests[0]
    assert 0 < timeout <= 5.0 and max_bytes == 4096
    assert request.get_header("Authorization") == "Bearer sk-super-secret-value"
    assert request.get_header("Content-type") == "application/json"
    sent = json.loads(request.data.decode("utf-8"))
    assert sent["model"] == "vision-test"
    data_url = sent["messages"][0]["content"][1]["image_url"]["url"]
    assert data_url.startswith("data:image/jpeg;base64,")
    assert base64.b64decode(data_url.split(",", 1)[1]) == b"\xff\xd8image"

    with pytest.raises(MissingApiKeyError) as missing:
        monkeypatch.delenv("TEST_CAMERA_WATCH_KEY")
        client.chat("prompt", b"\xff\xd8image")
    assert "sk-super-secret-value" not in str(missing.value)
    assert "TEST_CAMERA_WATCH_KEY" not in str(missing.value)


def test_chat_retries_limited_transient_failures(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    sleeps: list[float] = []
    transport = FakeTransport(
        [(500, {}, b""), (429, {}, b""), (200, {}, envelope("ok"))]
    )
    client = VisionApiClient(
        readiness(max_retries=2), transport=transport, sleep=sleeps.append
    )
    assert client.chat("prompt", b"img") == "ok"
    assert len(transport.requests) == 3
    assert sleepless(sleeps) == [0.5, 1.0]


def sleepless(values):
    return [round(value, 6) for value in values]


def test_chat_does_not_retry_client_errors_and_reports_safe_error(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    transport = FakeTransport([(400, {}, b"")])
    client = VisionApiClient(readiness(max_retries=2), transport=transport, sleep=lambda _: None)
    with pytest.raises(ApiHttpError) as error:
        client.chat("prompt", b"img")
    assert error.value.status == 400
    assert len(transport.requests) == 1
    assert "secret" not in str(error.value)

    transport = FakeTransport([(500, {}, b""), (500, {}, b""), (500, {}, b"")])
    client = VisionApiClient(readiness(max_retries=2), transport=transport, sleep=lambda _: None)
    with pytest.raises(ApiHttpError) as error:
        client.chat("prompt", b"img")
    assert error.value.status == 500
    assert len(transport.requests) == 3
    assert "secret" not in str(error.value)


def test_chat_retries_timeouts_and_transport_failures(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    sleeps: list[float] = []
    transport = FakeTransport(
        [ApiTimeoutError("timed out"), ApiTransportError("offline"), (200, {}, envelope("ok"))]
    )
    client = VisionApiClient(
        readiness(max_retries=2), transport=transport, sleep=sleeps.append
    )
    assert client.chat("prompt", b"img") == "ok"
    assert len(transport.requests) == 3
    assert len(sleeps) == 2
    assert "secret" not in str(ApiTransportError("offline"))


def test_chat_enforces_response_size_limits_and_protocol_errors(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    too_large = FakeTransport([(200, {}, b"x" * 4097)])
    client = VisionApiClient(readiness(), transport=too_large, sleep=lambda _: None)
    with pytest.raises(ApiResponseTooLargeError):
        client.chat("prompt", b"img")
    assert len(too_large.requests) == 1  # not a transient failure

    bad_json = FakeTransport([(200, {}, b"not json")])
    client = VisionApiClient(readiness(), transport=bad_json, sleep=lambda _: None)
    with pytest.raises(ApiProtocolError):
        client.chat("prompt", b"img")

    missing_choices = FakeTransport([(200, {}, b'{"choices": []}')])
    client = VisionApiClient(readiness(), transport=missing_choices, sleep=lambda _: None)
    with pytest.raises(ApiProtocolError):
        client.chat("prompt", b"img")

    empty_content = FakeTransport(
        [(200, {}, envelope("   "))]
    )
    client = VisionApiClient(readiness(), transport=empty_content, sleep=lambda _: None)
    with pytest.raises(ApiProtocolError):
        client.chat("prompt", b"img")

    # The image is not sent when limits reject the request locally.
    transport = FakeTransport([])
    client = VisionApiClient(readiness(max_image_bytes=2), transport=transport)
    with pytest.raises(ApiConfigError):
        client.chat("prompt", b"x" * 3)
    assert transport.requests == []


class FakeHTTPResponse:
    def __init__(self, body=b"", status=200, headers=None, read_error=None):
        self._buffer = io.BytesIO(body)
        self.status = status
        self.headers = dict(headers or {})
        self.read_error = read_error
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def read(self, size=-1):
        if self.read_error is not None:
            raise self.read_error
        return self._buffer.read(size)

    def close(self):
        self.closed = True


class FakeOpener:
    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    def open(self, request, timeout=None):
        self.calls.append((request, timeout))
        if not self.results:
            raise AssertionError("unexpected opener call")
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_default_transport_never_follows_redirects(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    opener = FakeOpener(
        [
            urllib.error.HTTPError(
                "https://example.test/v1/chat/completions",
                302,
                "Found",
                {},
                None,
            )
        ]
    )
    monkeypatch.setattr(api_client_module, "_HTTP_OPENER", opener)
    client = VisionApiClient(readiness(max_retries=2), sleep=lambda _: None)
    with pytest.raises(ApiHttpError) as error:
        client.chat("prompt", b"img")
    assert error.value.status == 302
    # No second request was made to the redirect target (or downgraded URL).
    assert len(opener.calls) == 1


def test_redirect_handler_refuses_cross_origin_and_downgrade_targets():
    handler = api_client_module._NoRedirectHandler()
    request = urllib.request.Request(
        "https://example.test/v1/chat/completions", data=b"{}", method="POST"
    )
    for code, target in (
        (301, "http://evil.test/steal"),
        (302, "https://evil.test/steal"),
        (307, "http://example.test/downgrade"),
        (308, "https://other.example/steal"),
    ):
        with pytest.raises(urllib.error.HTTPError) as error:
            handler.redirect_request(request, None, code, "redirect", {}, target)
        assert error.value.code == code


def test_default_transport_read_timeout_is_retried_as_timeout(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    opener = FakeOpener(
        [
            FakeHTTPResponse(read_error=socket.timeout("read timed out")),
            FakeHTTPResponse(body=envelope("ok")),
        ]
    )
    monkeypatch.setattr(api_client_module, "_HTTP_OPENER", opener)
    sleeps = []
    client = VisionApiClient(
        readiness(max_retries=2), sleep=sleeps.append
    )
    assert client.chat("prompt", b"img") == "ok"
    assert len(opener.calls) == 2
    assert len(sleeps) == 1


def test_default_transport_does_not_read_or_echo_error_body(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")

    class ExplodingBody:
        def read(self, *args, **kwargs):
            raise AssertionError("error response body must not be read")

        def close(self):
            return None

    error = urllib.error.HTTPError(
        "https://example.test/v1/chat/completions",
        500,
        "server error",
        {},
        ExplodingBody(),
    )
    opener = FakeOpener([error])
    monkeypatch.setattr(api_client_module, "_HTTP_OPENER", opener)
    client = VisionApiClient(readiness(max_retries=0), sleep=lambda _: None)
    with pytest.raises(ApiHttpError) as caught:
        client.chat("prompt", b"img")
    assert caught.value.status == 500
    assert "secret" not in str(caught.value)


def test_chat_uses_one_end_to_end_timeout_budget(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    calls = []
    now = [0.0]

    def transport(request, timeout, max_bytes):
        calls.append(timeout)
        raise ApiTimeoutError("timed out")

    def sleep(delay):
        now[0] += 0.75

    client = VisionApiClient(
        readiness(timeout=1.0, max_retries=5),
        transport=transport,
        sleep=sleep,
        monotonic=lambda: now[0],
    )
    with pytest.raises(ApiTimeoutError):
        client.chat("prompt", b"img")
    # The second retry sleep consumes the remaining budget, so the third
    # attempt is not sent at all.
    assert len(calls) == 2


class SlowChunkResponse(FakeHTTPResponse):
    """Segmented response that keeps producing chunks until closed."""

    def __init__(self, *, chunks=500, delay=0.02, chunk_size=512):
        super().__init__(body=b"")
        self.chunks = chunks
        self.delay = delay
        self.chunk_size = chunk_size
        self.read_calls = 0

    def read(self, size=-1):
        if self.closed:
            raise ValueError("read of closed file")
        time.sleep(self.delay)
        self.read_calls += 1
        if self.read_calls > self.chunks:
            return b""
        return b"x" * self.chunk_size


def test_default_transport_stops_a_slow_segmented_body_at_the_deadline(monkeypatch):
    monotonic = time.monotonic
    slow = SlowChunkResponse(chunks=500, delay=0.02)
    opener = FakeOpener([slow])
    monkeypatch.setattr(api_client_module, "_HTTP_OPENER", opener)
    request = urllib.request.Request(
        "https://example.test/v1/chat/completions", data=b"{}", method="POST"
    )
    started = monotonic()
    with pytest.raises(ApiTimeoutError):
        api_client_module._urlopen_transport(request, 0.08, 10_000_000)
    elapsed = monotonic() - started
    assert elapsed < 1.0
    # The loop must stop reading near the deadline, not drain all 500 chunks
    # and only then report that the budget was exceeded.
    assert slow.read_calls < 50


def test_client_returns_at_hard_deadline_while_transport_is_still_blocked(
    monkeypatch,
):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    started = threading.Event()
    release = threading.Event()
    calls = []

    def blocked_transport(request, timeout, max_bytes):
        calls.append(timeout)
        started.set()
        release.wait(2.0)
        return 200, {}, envelope("late")

    client = VisionApiClient(
        readiness(timeout=0.05, max_retries=0),
        transport=blocked_transport,
        sleep=lambda _: None,
    )
    try:
        begin = time.monotonic()
        with pytest.raises(ApiTimeoutError):
            client.chat("prompt", b"img")
        elapsed = time.monotonic() - begin
    finally:
        release.set()
    assert started.is_set()
    assert len(calls) == 1
    assert elapsed < 0.5


def test_inflight_quota_bounds_workers_and_recovers_after_late_completion(
    monkeypatch,
):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    started = threading.Event()
    release = threading.Event()
    calls = []

    def transport(request, timeout, max_bytes):
        calls.append(timeout)
        if len(calls) == 1:
            started.set()
            release.wait(2.0)
            return 200, {}, envelope("LATE")
        return 200, {}, envelope("FRESH")

    client = VisionApiClient(
        readiness(timeout=0.05, max_retries=0, max_in_flight_requests=1),
        transport=transport,
        sleep=lambda _: None,
    )
    with pytest.raises(ApiTimeoutError):
        client.chat("prompt", b"img")
    assert started.wait(1.0)
    assert client.active_in_flight == 1
    assert len(calls) == 1

    begin = time.monotonic()
    with pytest.raises(ApiInFlightLimitError):
        client.chat("prompt", b"img")
    # Fast, safe failure: no new worker, no retry storm, quota still held.
    assert time.monotonic() - begin < 0.5
    assert client.active_in_flight == 1
    assert len(calls) == 1

    release.set()
    for _ in range(200):
        if client.active_in_flight == 0:
            break
        time.sleep(0.01)
    assert client.active_in_flight == 0

    # The timed-out call's late "LATE" result cannot leak into this new call.
    assert client.chat("prompt", b"img") == "FRESH"
    assert len(calls) == 2
    assert client.active_in_flight == 0


def test_blocked_connect_workers_are_bounded_and_quota_recovers(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    release = threading.Event()
    calls = []

    class BlockingOpener:
        def open(self, request, timeout=None):
            calls.append(timeout)
            if len(calls) == 1:
                release.wait(2.0)
                return FakeHTTPResponse(body=envelope("LATE"))
            return FakeHTTPResponse(body=envelope("FRESH"))

    monkeypatch.setattr(api_client_module, "_HTTP_OPENER", BlockingOpener())
    client = VisionApiClient(
        readiness(timeout=0.05, max_retries=0, max_in_flight_requests=1),
        sleep=lambda _: None,
    )
    with pytest.raises(ApiTimeoutError):
        client.chat("prompt", b"img")
    assert client.active_in_flight == 1
    assert len(calls) == 1

    begin = time.monotonic()
    with pytest.raises(ApiInFlightLimitError):
        client.chat("prompt", b"img")
    assert time.monotonic() - begin < 0.5
    assert client.active_in_flight == 1
    assert len(calls) == 1

    release.set()
    for _ in range(200):
        if client.active_in_flight == 0:
            break
        time.sleep(0.01)
    assert client.active_in_flight == 0
    assert client.chat("prompt", b"img") == "FRESH"
    assert len(calls) == 2
    assert client.active_in_flight == 0


def test_inflight_quota_is_released_when_worker_start_fails(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")

    class FailingThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("thread start denied")

    monkeypatch.setattr(api_client_module.threading, "Thread", FailingThread)
    client = VisionApiClient(
        readiness(max_retries=0, max_in_flight_requests=1),
        transport=lambda request, timeout, max_bytes: (200, {}, envelope("unused")),
        sleep=lambda _: None,
    )
    with pytest.raises(ApiTransportError):
        client.chat("prompt", b"img")
    assert client.active_in_flight == 0


def test_client_returns_at_hard_deadline_when_connect_or_headers_block(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    release = threading.Event()
    calls = []

    class BlockingOpener:
        def open(self, request, timeout=None):
            calls.append(timeout)
            release.wait(2.0)
            return FakeHTTPResponse(body=envelope("late"))

    monkeypatch.setattr(api_client_module, "_HTTP_OPENER", BlockingOpener())
    client = VisionApiClient(
        readiness(timeout=0.05, max_retries=0), sleep=lambda _: None
    )
    try:
        begin = time.monotonic()
        with pytest.raises(ApiTimeoutError):
            client.chat("prompt", b"img")
        elapsed = time.monotonic() - begin
    finally:
        release.set()
    assert calls
    assert elapsed < 0.5


def test_default_transport_hard_deadline_stops_segmented_reads_via_client(
    monkeypatch,
):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    slow = SlowChunkResponse(chunks=500, delay=0.02)
    monkeypatch.setattr(api_client_module, "_HTTP_OPENER", FakeOpener([slow]))
    client = VisionApiClient(
        readiness(timeout=0.08, max_retries=0), sleep=lambda _: None
    )
    started = time.monotonic()
    with pytest.raises(ApiTimeoutError):
        client.chat("prompt", b"img")
    assert time.monotonic() - started < 1.0
    assert slow.read_calls < 50


# -------------------------------------------------------------------------- CLI
def write_image(tmp_path, name="ref.jpg", seed=5):
    path = tmp_path / name
    ok, encoded = cv2.imencode(".jpg", monochrome_image(seed=seed))
    assert ok
    path.write_bytes(encoded.tobytes())
    return path


def test_cli_dry_run_validates_without_calling_api_or_write(tmp_path, monkeypatch):
    image = write_image(tmp_path)
    store = tmp_path / "camera.json"
    calls = []

    class NeverCalledClient:
        def __init__(self, config):
            self.config = config

        def chat(self, prompt, image_bytes):
            calls.append(1)
            raise AssertionError("dry-run must not call the API")

    monkeypatch.setattr(calibrate_module, "VisionApiClient", NeverCalledClient)
    exit_code = main(
        [
            "--images", str(image),
            "--store", str(store),
            "--api-url", "https://example.test/v1/chat/completions",
            "--model", "vision-test",
            "--dry-run",
        ]
    )
    assert exit_code == 2
    assert calls == []
    assert not store.exists()
    assert not (tmp_path / "refs").exists()


def test_cli_dry_run_validates_existing_store_and_api_configuration(tmp_path, monkeypatch, capsys):
    image = write_image(tmp_path)
    store = tmp_path / "camera.json"
    store.write_text("{broken", encoding="utf-8")
    calls = []

    class NeverCalledClient:
        def __init__(self, config):
            self.config = config

        def chat(self, prompt, image_bytes):
            calls.append(1)
            raise AssertionError("dry-run must not call the API")

    monkeypatch.setattr(calibrate_module, "VisionApiClient", NeverCalledClient)
    exit_code = main(
        [
            "--images", str(image),
            "--store", str(store),
            "--api-url", "https://example.test/v1/chat/completions",
            "--model", "vision-test",
            "--dry-run",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["status"] == "error"
    assert calls == []
    assert store.read_text(encoding="utf-8") == "{broken"

    # A dry run also validates endpoint parameters without any network access.
    monkeypatch.setattr(calibrate_module, "VisionApiClient", VisionApiClient)
    exit_code = main(
        [
            "--images", str(image),
            "--api-url", "http://example.test/v1/chat/completions",
            "--model", "vision-test",
            "--dry-run",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "HTTPS" in json.loads(captured.out.strip())["error"]


def test_cli_success_writes_store_and_never_prints_secret_or_raw_text(
    tmp_path, monkeypatch, capsys
):
    image1 = write_image(tmp_path, "one.jpg", seed=5)
    image2 = write_image(tmp_path, "two.jpg", seed=6)
    store = tmp_path / "camera.json"
    raw_marker = "RAW-MODEL-TEXT-MARKER"
    responses = [
        '{"bed": ["C2", "C3"], "door": null, "confidence": 0.9, '
        f'"notes": "{raw_marker}"}}',
        '{"bed": ["C2", "C3"], "door": null, "confidence": 0.8, '
        f'"notes": "{raw_marker}"}}',
    ]
    fake = FakeClient(responses)
    monkeypatch.setattr(calibrate_module, "VisionApiClient", lambda config: fake)
    exit_code = main(
        [
            "--images", str(image1), str(image2),
            "--store", str(store),
            "--reference-dir", str(tmp_path / "refs"),
            "--api-url", "https://example.test/v1/chat/completions",
            "--model", "vision-test",
            "--api-key-env", "TEST_CAMERA_WATCH_KEY",
            "--grid", "4",
            "--min-confidence", "0.7",
            "--min-consensus", "2",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert store.is_file()
    assert (tmp_path / "refs").is_dir()
    summary = json.loads(captured.out.strip().splitlines()[-1])
    assert summary["status"] == "accepted"
    assert summary["saved"] is True
    assert summary["version"] == 1
    assert summary["bed_roi"] == pytest.approx([0.25, 0.5, 0.75, 0.75])
    assert raw_marker not in captured.out
    assert "sk-" not in captured.out
    assert "TEST_CAMERA_WATCH_KEY" not in captured.out


def test_cli_pending_and_error_exit_codes(tmp_path, monkeypatch, capsys):
    image1 = write_image(tmp_path, "one.jpg")
    image2 = write_image(tmp_path, "two.jpg")
    store = tmp_path / "camera.json"
    low = FakeClient(
        [
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.4}',
            '{"bed": ["C2", "C3"], "door": null, "confidence": 0.4}',
        ]
    )
    monkeypatch.setattr(calibrate_module, "VisionApiClient", lambda config: low)
    exit_code = main(
        [
            "--images", str(image1), str(image2),
            "--store", str(store),
            "--api-url", "https://example.test/v1/chat/completions",
            "--model", "vision-test",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert json.loads(captured.out.strip())["status"] == "pending"
    assert not store.exists()

    exit_code = main(["--images", str(tmp_path / "missing.jpg"), "--store", str(store)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["status"] == "error"


def test_cli_argparse_errors_do_not_echo_unknown_credentials(capsys):
    with pytest.raises(SystemExit) as error:
        main(
            [
                "--images", "x.jpg",
                "--unknown-option", "rtsp://admin:super-secret@camera.local/live",
            ]
        )
    captured = capsys.readouterr()
    assert error.value.code == 1
    assert "super-secret" not in captured.err
    assert "admin" not in captured.err
    assert "invalid arguments" in captured.err


def test_cli_requires_store_unless_dry_run(tmp_path, capsys):
    image = write_image(tmp_path)
    exit_code = main(["--images", str(image)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["reason"] == "missing_store"
