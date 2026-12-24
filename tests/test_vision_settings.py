"""Tests for YAML settings loading, validation, path resolution and CLI use."""

from __future__ import annotations

import http.client
import io
import json
import traceback
import types
import urllib.request
from pathlib import Path

import cv2
import numpy as np
import pytest
import yaml

from tools.camera_watch import api_client as api_client_module
from tools.camera_watch import calibrate as calibrate_module
from tools.camera_watch import camera_watch as camera_watch_module
from tools.camera_watch import settings as settings_module
from tools.camera_watch.api_client import (
    DEFAULT_API_URL,
    DEFAULT_MODEL,
    ApiConfigError,
    ApiTransportError,
    VisionApiClient,
    VisionApiConfig,
    build_vision_request_body,
)
from tools.camera_watch.calibrate import CalibrationRunResult, GridSpec
from tools.camera_watch.models import MotionThresholds
from tools.camera_watch.settings import (
    CalibrationConfig,
    Settings,
    SettingsError,
    WatchConfig,
    load_settings,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "tools" / "camera_watch" / "config.example.yaml"


def write_config(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def write_image(path, seed=1, shape=(48, 64)):
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    image = rng.integers(0, 255, (shape[0], shape[1], 3), dtype=np.uint8)
    ok, encoded = cv2.imencode(".jpg", image)
    assert ok
    path.write_bytes(encoded.tobytes())
    return path


# ------------------------------------------------------------------- example/default
def test_example_config_loads_and_covers_all_sections():
    env = {"CAMERA_WATCH_SOURCE": "rtsp://example.invalid/live"}
    settings = load_settings(EXAMPLE, environ=env)
    base = EXAMPLE.parent.resolve()
    assert settings.camera_id == "camera2"
    assert Path(settings.store) == (base / "data" / "camera.json").resolve()
    assert Path(settings.reference_dir) == (base / "data" / "refs").resolve()
    assert settings.references == []
    assert Path(settings.images[0]) == (base / "images" / "ref_day.jpg").resolve()
    assert settings.lighting == ["day", "night"]
    assert settings.source == env["CAMERA_WATCH_SOURCE"]
    assert settings.interval == 1.0
    assert settings.once is False
    assert settings.dry_run is False
    assert settings.reconnect_attempts == 2
    assert settings.operator == "manual"
    assert isinstance(settings.watch, WatchConfig)
    assert isinstance(settings.calibration, CalibrationConfig)
    assert settings.watch.calibration is settings.calibration
    assert settings.watch.dry_run is settings.dry_run
    assert settings.watch.thresholds.max_features == 1000
    assert settings.calibration.limits.max_bed_door_iou == 0.2
    assert settings.api.url == "https://api.xiaomimimo.com/v1/chat/completions"
    assert settings.api.model == "mimo-v2.6-flash"
    assert settings.api.api_key_env == "CAMERA_WATCH_API_KEY"
    assert settings.api.max_in_flight_requests == 1
    assert settings.api.timeout == 90.0
    assert settings.api.max_output_tokens == 1600
    assert settings.api.reasoning_effort == "none"
    # No real key or credential is stored in the example.
    text = EXAMPLE.read_text(encoding="utf-8")
    assert "sk-" not in text
    assert "rtsp://" not in text.split("source:")[0]


def test_no_config_returns_defaults_and_reexports_are_compatible():
    settings = load_settings(None, environ={})
    assert settings.camera_id == "camera-1"
    assert settings.store is None
    assert settings.reference_dir is None
    assert settings.references == []
    assert settings.images == []
    assert settings.source is None
    assert settings.interval == 1.0
    assert settings.once is False
    assert settings.dry_run is False
    assert settings.reconnect_attempts == 2
    assert settings.operator == "manual"
    assert settings.notes == ""
    assert settings.watch.suspect_confirmations == 3
    assert settings.watch.min_calibration_frames == 3
    assert settings.watch.thresholds.max_features == 1000
    assert settings.calibration.min_confidence == 0.7
    assert settings.watch.calibration is settings.calibration
    assert settings.watch.dry_run is False
    assert settings.api == VisionApiConfig()
    assert settings.api.url == DEFAULT_API_URL
    assert settings.api.model == DEFAULT_MODEL
    # Existing import locations remain valid after moving the classes.
    from tools.camera_watch.camera_watch import WatchConfig as WatchFromCli
    from tools.camera_watch.calibrate import (
        CalibrationConfig as CalibrationFromCli,
    )

    assert WatchFromCli is WatchConfig
    assert CalibrationFromCli is CalibrationConfig
    assert isinstance(Settings(), Settings)


# ------------------------------------------------------------------- strictness
def test_api_environment_defaults_are_preserved_and_config_wins(tmp_path):
    env = {
        "CAMERA_WATCH_API_URL": "https://env.example.test/v1/chat/completions",
        "CAMERA_WATCH_MODEL": "env-model",
        "CAMERA_WATCH_API_KEY_ENV": "ENV_KEY_NAME",
    }
    defaults = load_settings(None, environ=env)
    assert defaults.api.url == env["CAMERA_WATCH_API_URL"]
    assert defaults.api.model == "env-model"
    assert defaults.api.api_key_env == "ENV_KEY_NAME"

    path = write_config(tmp_path / "api-override.yaml", {"api": {"model": "cfg-model"}})
    settings = load_settings(path, environ=env)
    assert settings.api.url == env["CAMERA_WATCH_API_URL"]
    assert settings.api.model == "cfg-model"
    assert settings.api.api_key_env == "ENV_KEY_NAME"


def test_unknown_sections_keys_and_managed_fields_are_rejected(tmp_path):
    cases = [
        {"unknown_section": {"value": 1}},
        {"unknown_top": 1},
        {"watch": {"unknown_key": 1}},
        {"watch": {"thresholds": {"typo": 1}}},
        {"watch": {"calibration": {}}},
        {"watch": {"dry_run": True}},
        {"calibration": {"limits": {"typo": 1}}},
        {"api": {"api_key": "sk-super-secret-value"}},
    ]
    for index, data in enumerate(cases):
        path = write_config(tmp_path / f"unknown-{index}.yaml", data)
        with pytest.raises(SettingsError) as error:
            load_settings(path, environ={})
        message = str(error.value)
        assert "sk-super-secret-value" not in message
        assert "value" not in message or "unknown" in message


def test_type_errors_are_rejected_without_echoing_values(tmp_path):
    cases = [
        {"interval": "1.0"},
        {"interval": "sk-secret-token"},
        {"once": 1},
        {"dry_run": "false"},
        {"reconnect_attempts": 1.5},
        {"camera_id": 5},
        {"references": "ref.jpg"},
        {"images": [1]},
        {"store": 5},
        {"source": 5},
        {"watch": {"suspect_confirmations": "3"}},
        {"watch": {"thresholds": {"max_features": "1000"}}},
        {"watch": {"thresholds": {"ratio_test": True}}},
        {"calibration": {"min_confidence": "0.7"}},
        {"calibration": {"grid": True}},
        {"calibration": {"limits": {"bed_min_area": "0.02"}}},
        {"api": {"timeout": "30"}},
        {"api": {"max_retries": 1.5}},
        {"api": {"max_in_flight_requests": True}},
        {"api": {"url": 5}},
    ]
    for index, data in enumerate(cases):
        path = write_config(tmp_path / f"type-{index}.yaml", data)
        with pytest.raises(SettingsError) as error:
            load_settings(path, environ={})
        assert "sk-secret-token" not in str(error.value)


def test_yaml_duplicate_or_non_string_keys_and_size_are_rejected(tmp_path, monkeypatch):
    duplicate = tmp_path / "duplicate.yaml"
    duplicate.write_text(
        "api:\n  model: first\n  model: second\n", encoding="utf-8"
    )
    with pytest.raises(SettingsError) as error:
        load_settings(duplicate, environ={})
    assert "first" not in str(error.value)
    assert "second" not in str(error.value)

    non_string = tmp_path / "non-string.yaml"
    non_string.write_text("1: value\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_settings(non_string, environ={})

    large = tmp_path / "large.yaml"
    large.write_text("interval: 1.0\n" + ("# padding\n" * 100), encoding="utf-8")
    monkeypatch.setattr(settings_module, "MAX_CONFIG_BYTES", 10)
    with pytest.raises(SettingsError):
        load_settings(large, environ={})


def test_out_of_range_and_nonfinite_values_are_rejected(tmp_path):
    cases = [
        {"interval": -1},
        {"interval": float("nan")},
        {"interval": float("inf")},
        {"reconnect_attempts": 11},
        {"watch": {"calibration_cooldown_seconds": -1}},
        {"watch": {"calibration_cooldown_seconds": float("nan")}},
        {"watch": {"min_frame_std": 300}},
        {"watch": {"thresholds": {"ratio_test": 1.0}}},
        {"watch": {"thresholds": {"min_inlier_x_span": 0}}},
        {"watch": {"thresholds": {"max_features": 0}}},
        {"calibration": {"min_confidence": 1.5}},
        {"calibration": {"min_iou": 0}},
        {"calibration": {"min_consensus": 0}},
        {"calibration": {"max_frames": 11}},
        {"calibration": {"grid": 1}},
        {"calibration": {"grid": "9x9"}},
        {"calibration": {"limits": {"bed_min_area": 1.5}}},
        {"calibration": {"limits": {"max_bed_door_iou": 1.5}}},
        {"api": {"max_in_flight_requests": 0}},
        {"api": {"max_retries": -1}},
        {"api": {"url": "http://example.test/v1/chat/completions"}},
    ]
    for index, data in enumerate(cases):
        path = write_config(tmp_path / f"range-{index}.yaml", data)
        with pytest.raises(SettingsError):
            load_settings(path, environ={})


# ------------------------------------------------------------------ path/source
def test_relative_paths_resolve_against_config_directory(tmp_path):
    config_dir = tmp_path / "cfg"
    path = write_config(
        config_dir / "config.yaml",
        {
            "store": "data/camera.json",
            "reference_dir": "refs",
            "references": ["refs/day.jpg", "refs/night.jpg"],
            "images": ["images/a.jpg", "images/b.jpg"],
            "source": "videos/camera.mp4",
        },
    )
    settings = load_settings(path, environ={})
    base = config_dir.resolve()
    assert Path(settings.store) == (base / "data" / "camera.json").resolve()
    assert Path(settings.reference_dir) == (base / "refs").resolve()
    assert [Path(item) for item in settings.references] == [
        (base / "refs" / "day.jpg").resolve(),
        (base / "refs" / "night.jpg").resolve(),
    ]
    assert [Path(item) for item in settings.images] == [
        (base / "images" / "a.jpg").resolve(),
        (base / "images" / "b.jpg").resolve(),
    ]
    assert Path(settings.source) == (base / "videos" / "camera.mp4").resolve()


def test_source_urls_are_not_treated_as_paths(tmp_path):
    path = write_config(
        tmp_path / "url.yaml",
        {"source": "rtsp://user:secret@camera.local:554/live"},
    )
    settings = load_settings(path, environ={})
    assert settings.source == "rtsp://user:secret@camera.local:554/live"


def test_source_env_expansion_and_missing_variable_errors(tmp_path):
    config_dir = tmp_path / "cfg"
    path = write_config(
        config_dir / "env.yaml", {"source": "env:CAMERA_WATCH_SOURCE"}
    )
    settings = load_settings(
        path, environ={"CAMERA_WATCH_SOURCE": "videos/camera.mp4"}
    )
    assert Path(settings.source) == (
        config_dir.resolve() / "videos" / "camera.mp4"
    ).resolve()

    path2 = write_config(
        config_dir / "env-embedded.yaml",
        {"source": "${CAMERA_WATCH_HOST}/live"},
    )
    settings = load_settings(
        path2,
        environ={"CAMERA_WATCH_HOST": "rtsp://user:secret@camera.local"},
    )
    assert settings.source == "rtsp://user:secret@camera.local/live"

    with pytest.raises(SettingsError) as error:
        load_settings(path, environ={})
    assert "CAMERA_WATCH_SOURCE" in str(error.value)
    assert "rtsp://" not in str(error.value)


def test_missing_source_env_does_not_echo_other_secret_values(tmp_path):
    path = write_config(
        tmp_path / "missing-env.yaml",
        {"source": "env:MISSING_SOURCE", "notes": "notes-are-not-the-secret"},
    )
    with pytest.raises(SettingsError) as error:
        load_settings(path, environ={})
    assert "MISSING_SOURCE" in str(error.value)
    assert "notes-are-not-the-secret" not in str(error.value)


# -------------------------------------------------------------------- security
def test_api_key_is_only_an_environment_variable_name(tmp_path):
    env = {"CAMERA_WATCH_API_KEY": "sk-real-secret-not-to-read"}
    path = write_config(
        tmp_path / "api.yaml",
        {
            "api": {
                "url": "https://example.test/v1/chat/completions",
                "model": "vision-test",
                "api_key_env": "CAMERA_WATCH_API_KEY",
            }
        },
    )
    settings = load_settings(path, environ=env)
    assert settings.api.api_key_env == "CAMERA_WATCH_API_KEY"
    assert "sk-real-secret-not-to-read" not in repr(settings)


def test_errors_and_parse_failures_do_not_echo_sensitive_yaml(tmp_path):
    bad_key = write_config(
        tmp_path / "bad-key.yaml", {"api": {"api_key": "sk-leak-value"}}
    )
    with pytest.raises(SettingsError) as error:
        load_settings(bad_key, environ={})
    assert "sk-leak-value" not in str(error.value)

    bad_url = write_config(
        tmp_path / "bad-url.yaml",
        {"api": {"url": "http://example.test/v1?token=LEAKVALUE"}},
    )
    with pytest.raises(SettingsError) as error:
        load_settings(bad_url, environ={})
    assert "LEAKVALUE" not in str(error.value)

    raw = tmp_path / "broken.yaml"
    raw.write_text(
        "api:\n  url: [unclosed\nsecret-value: LEAKME\n", encoding="utf-8"
    )
    with pytest.raises(SettingsError) as error:
        load_settings(raw, environ={})
    assert "LEAKME" not in str(error.value)

    bad_type = write_config(
        tmp_path / "bad-type.yaml", {"interval": "sk-leak-again"}
    )
    with pytest.raises(SettingsError) as error:
        load_settings(bad_type, environ={})
    assert "sk-leak-again" not in str(error.value)


# ------------------------------------------------------------------------- CLI
class FakeCapture:
    def __init__(self, frames):
        self.frames = list(frames)

    def isOpened(self):
        return True

    def read(self):
        if not self.frames:
            return False, None
        return True, self.frames.pop(0)

    def release(self):
        return None


class RecordingClient:
    def __init__(self, config):
        self.config = config


def shared_config(tmp_path, *, dry_run=True, once=True):
    config_dir = tmp_path / "cfg"
    write_image(config_dir / "images" / "a.jpg", seed=1)
    write_image(config_dir / "images" / "b.jpg", seed=2)
    reference = write_image(config_dir / "refs" / "ref.jpg", seed=3)
    data = {
        "camera_id": "shared-camera",
        "store": "./data/camera.json",
        "reference_dir": "./data/refs",
        "references": ["./refs/ref.jpg"],
        "source": "./videos/camera.mp4",
        "images": ["./images/a.jpg", "./images/b.jpg"],
        "interval": 0.0,
        "once": once,
        "dry_run": dry_run,
        "reconnect_attempts": 0,
        "operator": "config-operator",
        "notes": "config-notes",
        "watch": {"suspect_confirmations": 2},
        "calibration": {"grid": 4, "min_confidence": 0.6, "min_consensus": 2},
        "api": {
            "url": "https://example.test/v1/chat/completions",
            "model": "config-model",
            "api_key_env": "CONFIG_KEY",
            "timeout": 5.0,
            "max_retries": 0,
            "max_in_flight_requests": 1,
        },
    }
    path = write_config(config_dir / "config.yaml", data)
    return path, reference


def test_both_clis_use_the_same_config(tmp_path, monkeypatch, capsys):
    config_path, reference = shared_config(tmp_path, dry_run=True, once=True)

    # calibrate uses config.images and top-level dry_run.
    exit_code = calibrate_module.main(["--config", str(config_path)])
    captured = capsys.readouterr()
    summary = json.loads(captured.out.strip())
    assert exit_code == 2
    assert summary["status"] == "pending"
    assert summary["reason"] == "dry_run"

    # watch uses config.source/references, once and dry_run; no network.
    capture = FakeCapture([cv2.imdecode(np.frombuffer(reference.read_bytes(), np.uint8), cv2.IMREAD_COLOR)])
    monkeypatch.setattr(
        camera_watch_module, "open_capture", lambda source: capture
    )
    exit_code = camera_watch_module.main(["--config", str(config_path)])
    captured = capsys.readouterr()
    lines = [json.loads(line) for line in captured.out.strip().splitlines()]
    assert exit_code == 0
    assert len(lines) == 1
    assert lines[0]["source"] == "camera.mp4"
    assert lines[0]["calibration_attempted"] is False


def test_calibrate_cli_overrides_config_values(tmp_path, monkeypatch, capsys):
    config_path, _reference = shared_config(tmp_path, dry_run=True, once=True)
    captured: dict[str, object] = {}

    class FakeClient(RecordingClient):
        pass

    def fake_calibrate(frames, client, **kwargs):
        captured["frames"] = frames
        captured["client_config"] = client.config
        captured.update(kwargs)
        return CalibrationRunResult(status="pending", reason="fake")

    monkeypatch.setattr(calibrate_module, "VisionApiClient", FakeClient)
    monkeypatch.setattr(calibrate_module, "calibrate_and_save", fake_calibrate)
    exit_code = calibrate_module.main(
        [
            "--config", str(config_path),
            "--min-confidence", "0.9",
            "--grid", "5",
            "--model", "cli-model",
            "--max-in-flight", "2",
            "--timeout", "4.0",
            "--operator", "cli-operator",
            "--notes", "cli-notes",
        ]
    )
    capsys.readouterr()
    assert exit_code == 2
    assert len(captured["frames"]) == 2
    assert captured["config"].min_confidence == 0.9
    assert str(captured["config"].grid) == "5"
    assert captured["operator"] == "cli-operator"
    assert captured["notes"] == "cli-notes"
    assert captured["dry_run"] is True
    assert captured["client_config"].model == "cli-model"
    assert captured["client_config"].max_in_flight_requests == 2
    assert captured["client_config"].timeout == 4.0


def test_calibrate_cli_images_override_config_list(tmp_path, monkeypatch, capsys):
    config_path, reference = shared_config(tmp_path, dry_run=True, once=True)
    # Point config.images at nonexistent files; the CLI list must win.
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    data["images"] = ["./images/missing-a.jpg", "./images/missing-b.jpg"]
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    other1 = write_image(tmp_path / "other" / "one.jpg", seed=8)
    other2 = write_image(tmp_path / "other" / "two.jpg", seed=9)
    exit_code = calibrate_module.main(
        [
            "--config", str(config_path),
            "--images", str(other1), str(other2),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert json.loads(captured.out.strip())["reason"] == "dry_run"


def test_watch_cli_source_and_reference_overrides(tmp_path, monkeypatch, capsys):
    config_path, reference = shared_config(tmp_path, dry_run=True, once=True)
    seen = []

    class RecordingWatcher:
        def __init__(self, *, references, store, client, config):
            self.references = references
            self.config = config

        def process_frame(self, frame):
            return types.SimpleNamespace(
                to_dict=lambda **kwargs: {
                    "state": "VALID",
                    "action": "none",
                    "reason": "recorded",
                    "calibration_attempted": False,
                }
            )

        def note_capture_interruption(self, reason="capture_interrupted"):
            return None

    cli_reference = write_image(tmp_path / "cli-ref.jpg", seed=12)
    monkeypatch.setattr(camera_watch_module, "CameraWatcher", RecordingWatcher)
    monkeypatch.setattr(
        camera_watch_module,
        "open_capture",
        lambda source: (seen.append(source) or FakeCapture([np.zeros((4, 4, 3), np.uint8)])),
    )
    exit_code = camera_watch_module.main(
        [
            "--config", str(config_path),
            "--source", "cli-video.mp4",
            "--reference", str(cli_reference),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert seen == ["cli-video.mp4"]
    summary = json.loads(captured.out.strip().splitlines()[-1])
    assert summary["source"] == "cli-video.mp4"


def test_watch_cli_overrides_watch_config_fields(tmp_path, monkeypatch, capsys):
    config_path, _reference = shared_config(tmp_path, dry_run=True, once=True)
    recorded = {}

    class RecordingWatcher:
        def __init__(self, *, references, store, client, config):
            recorded["config"] = config

        def process_frame(self, frame):
            return types.SimpleNamespace(
                to_dict=lambda **kwargs: {
                    "state": "VALID",
                    "action": "none",
                    "reason": "recorded",
                    "calibration_attempted": False,
                }
            )

        def note_capture_interruption(self, reason="capture_interrupted"):
            return None

    monkeypatch.setattr(camera_watch_module, "CameraWatcher", RecordingWatcher)
    monkeypatch.setattr(
        camera_watch_module,
        "open_capture",
        lambda source: FakeCapture([np.zeros((4, 4, 3), np.uint8)]),
    )
    exit_code = camera_watch_module.main(
        [
            "--config", str(config_path),
            "--suspect-confirmations", "5",
            "--min-calibration-frames", "4",
            "--min-confidence", "0.8",
        ]
    )
    capsys.readouterr()
    assert exit_code == 0
    config = recorded["config"]
    assert config.suspect_confirmations == 5
    assert config.min_calibration_frames == 4
    assert config.frame_buffer_size >= 4
    assert config.calibration.min_confidence == 0.8


def test_unavailable_config_source_env_does_not_break_calibrate_or_cli_override(
    tmp_path, monkeypatch, capsys
):
    config_path, _reference = shared_config(tmp_path, dry_run=True, once=True)
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    data["source"] = "env:WATCH_SOURCE_NOT_SET"
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    # calibrate does not need source; it must not fail on the missing variable.
    exit_code = calibrate_module.main(["--config", str(config_path)])
    captured = capsys.readouterr()
    assert exit_code == 2
    assert json.loads(captured.out.strip())["reason"] == "dry_run"

    # watch resolves config sources only when no --source override is given.
    monkeypatch.setattr(
        camera_watch_module,
        "open_capture",
        lambda source: FakeCapture([np.zeros((64, 48, 3), np.uint8)]),
    )
    exit_code = camera_watch_module.main(
        ["--config", str(config_path), "--source", "cli-source.mp4"]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert json.loads(captured.out.strip().splitlines()[-1])["source"] == "cli-source.mp4"


def test_cli_config_errors_do_not_echo_secrets(tmp_path, capsys):
    config = write_config(
        tmp_path / "secret.yaml", {"api": {"api_key": "sk-cli-secret"}}
    )
    exit_code = camera_watch_module.main(["--config", str(config)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "sk-cli-secret" not in captured.out
    assert "sk-cli-secret" not in captured.err
    assert json.loads(captured.out.strip())["reason"] == "config_error"


def test_yaml_paths_are_trusted_operator_paths_not_sandboxed(tmp_path):
    config_dir = tmp_path / "cfg"
    path = write_config(
        config_dir / "config.yaml", {"store": "../outside/camera.json"}
    )
    settings = load_settings(path, environ={})
    assert Path(settings.store) == (
        tmp_path / "outside" / "camera.json"
    ).resolve()


# --------------------------------------------------- H8: margin and lighting
def test_watcher_forwards_configured_background_mask_margin(tmp_path, monkeypatch):
    config_path = write_config(
        tmp_path / "margin.yaml", {"watch": {"background_mask_margin": 0.4}}
    )
    settings = load_settings(config_path, environ={})
    assert settings.watch.background_mask_margin == 0.4
    rng = np.random.default_rng(7)
    image = rng.integers(0, 255, (180, 240, 3), dtype=np.uint8)
    reference = camera_watch_module.ReferenceFrame(
        image=image, path="ref.jpg", sha256=None
    )
    margins = []
    original = camera_watch_module._feature_mask

    def capture(shape, exclude_rois, margin):
        margins.append(margin)
        return original(shape, exclude_rois, margin)

    monkeypatch.setattr(camera_watch_module, "_feature_mask", capture)
    watcher = camera_watch_module.CameraWatcher(
        references=[reference], store=None, config=settings.watch
    )
    watcher.process_frame(image.copy())
    assert margins
    assert set(margins) == {0.4}


def test_lighting_must_be_nonempty_and_match_images(tmp_path):
    with pytest.raises(SettingsError):
        load_settings(
            write_config(
                tmp_path / "mismatch.yaml",
                {"images": ["a.jpg", "b.jpg"], "lighting": ["day"]},
            ),
            environ={},
            validate_lighting_pair=True,
        )
    with pytest.raises(SettingsError):
        load_settings(
            write_config(
                tmp_path / "empty-label.yaml",
                {"images": ["a.jpg"], "lighting": [""]},
            ),
            environ={},
        )


def test_calibrate_lighting_from_config_and_cli_override(
    tmp_path, monkeypatch, capsys
):
    config_path, _reference = shared_config(tmp_path, dry_run=True, once=True)
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    data["lighting"] = ["day", "night"]
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    seen = []

    class FakeClient(RecordingClient):
        pass

    def fake_calibrate(frames, client, **kwargs):
        seen.append([frame.lighting for frame in frames])
        return CalibrationRunResult(status="pending", reason="fake")

    monkeypatch.setattr(calibrate_module, "VisionApiClient", FakeClient)
    monkeypatch.setattr(calibrate_module, "calibrate_and_save", fake_calibrate)

    assert calibrate_module.main(["--config", str(config_path)]) == 2
    capsys.readouterr()
    assert seen[-1] == ["day", "night"]

    assert (
        calibrate_module.main(
            ["--config", str(config_path), "--lighting", "dawn", "dusk"]
        )
        == 2
    )
    capsys.readouterr()
    assert seen[-1] == ["dawn", "dusk"]

    # A malformed config pair can still be repaired by explicit CLI lists.
    data["lighting"] = ["day"]
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    assert (
        calibrate_module.main(
            ["--config", str(config_path), "--lighting", "day", "night"]
        )
        == 2
    )
    capsys.readouterr()
    assert seen[-1] == ["day", "night"]


# ------------------------------------------------------------- H9: API timing
def _clear_api_env(monkeypatch):
    for name in (
        "CAMERA_WATCH_API_URL",
        "CAMERA_WATCH_MODEL",
        "CAMERA_WATCH_API_KEY_ENV",
    ):
        monkeypatch.delenv(name, raising=False)


def test_no_api_watch_ignores_invalid_api_env(tmp_path, monkeypatch, capsys):
    _clear_api_env(monkeypatch)
    monkeypatch.setenv("CAMERA_WATCH_API_URL", "http://bad-env.test/v1")
    reference = write_image(tmp_path / "ref.jpg")
    monkeypatch.setattr(
        camera_watch_module,
        "open_capture",
        lambda source: FakeCapture([np.zeros((16, 16, 3), np.uint8)]),
    )
    exit_code = camera_watch_module.main(
        [
            "--source", "fake.mp4",
            "--reference", str(reference),
            "--once", "--dry-run",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "config_error" not in captured.out


def test_api_env_can_be_repaired_by_cli_for_both_clis(
    tmp_path, monkeypatch, capsys
):
    _clear_api_env(monkeypatch)
    monkeypatch.setenv("CAMERA_WATCH_API_URL", "http://bad-env.test/v1")
    reference = write_image(tmp_path / "ref.jpg", seed=21)

    # watch auto-calibrate uses the API and builds the final client only after
    # merging the valid CLI override.
    monkeypatch.setattr(
        camera_watch_module,
        "open_capture",
        lambda source: FakeCapture([np.zeros((16, 16, 3), np.uint8)]),
    )
    store = tmp_path / "store.json"
    exit_code = camera_watch_module.main(
        [
            "--source", "fake.mp4",
            "--reference", str(reference),
            "--store", str(store),
            "--auto-calibrate", "--once",
            "--api-url", "https://good.example.test/v1",
        ]
    )
    capsys.readouterr()
    assert exit_code == 0

    # calibrate always uses the API; the config has no API section, so the
    # bad environment default must be repaired by --api-url.
    config_path, _reference = shared_config(tmp_path, dry_run=True, once=True)
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    data.pop("api", None)
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    exit_code = calibrate_module.main(
        ["--config", str(config_path), "--api-url", "https://good.example.test/v1"]
    )
    capsys.readouterr()
    assert exit_code == 2


def test_invalid_config_api_url_can_be_repaired_by_cli(tmp_path, monkeypatch, capsys):
    _clear_api_env(monkeypatch)
    config_path, _reference = shared_config(tmp_path, dry_run=True, once=True)
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    data["api"]["url"] = "http://bad-config.example.test/v1"
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    exit_code = calibrate_module.main(
        ["--config", str(config_path), "--api-url", "https://good.example.test/v1"]
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "bad-config" not in captured.out

    # No repair: final effective API is clearly rejected.
    exit_code = calibrate_module.main(["--config", str(config_path)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["reason"] == "config_error"
    assert "bad-config" not in captured.out


# ------------------------------------------------------- H10: bounds and security
def test_num_thresholds_physical_bounds_and_relations():
    with pytest.raises(ValueError):
        MotionThresholds(min_inlier_ratio=2.0).validate()
    with pytest.raises(ValueError):
        MotionThresholds(max_features=0).validate()
    with pytest.raises(ValueError):
        MotionThresholds(min_occupied_cells=10).validate()
    for bad in (
        MotionThresholds(small_max_translation=0.2),
        MotionThresholds(small_max_rotation_deg=9.0),
        MotionThresholds(small_min_scale=0.8),
        MotionThresholds(small_max_scale=1.2),
        MotionThresholds(aspect_ratio_tolerance=0.0),
    ):
        with pytest.raises(ValueError):
            bad.validate()
    MotionThresholds(min_inlier_ratio=1.0, min_occupied_cells=9).validate()


def test_frame_quality_bounds_are_rejected():
    for config in (
        WatchConfig(min_frame_mean=300.0, max_frame_mean=400.0),
        WatchConfig(min_frame_mean=10.0, max_frame_mean=10.0),
        WatchConfig(min_frame_std=300.0),
        WatchConfig(min_frame_sharpness=2_000_000.0),
    ):
        with pytest.raises(ValueError):
            config.validate()


def test_api_url_port_and_env_identifier_validation_no_echo(tmp_path):
    good = {"url": "https://example.test/v1/chat/completions", "model": "m"}
    for bad_env in ("bad-name", "1BAD", "with space", "sk-super-secret"):
        path = write_config(
            tmp_path / f"env-{abs(hash(bad_env))}.yaml",
            {"api": {**good, "api_key_env": bad_env}},
        )
        with pytest.raises(SettingsError) as error:
            load_settings(path, environ={})
        assert bad_env not in str(error.value)
    path = write_config(
        tmp_path / "env-good.yaml",
        {"api": {**good, "api_key_env": "GOOD_KEY_1"}},
    )
    assert load_settings(path, environ={}).api.api_key_env == "GOOD_KEY_1"

    for bad_url, sentinel in (
        ("https://example.test:notaport/v1?token=URLSECRET", "notaport"),
        ("https://example.test:99999/v1?token=URLSECRET", "URLSECRET"),
        ("https://user:pass@example.test/v1", "pass"),
    ):
        path = write_config(
            tmp_path / f"url-{abs(hash(bad_url))}.yaml",
            {"api": {"url": bad_url, "model": "m"}},
        )
        with pytest.raises(SettingsError) as error:
            load_settings(path, environ={})
        assert sentinel not in str(error.value)


def test_yaml_aliases_depth_nodes_null_sections_and_huge_ints(tmp_path, monkeypatch):
    raw = tmp_path / "alias.yaml"
    raw.write_text("camera_id: &id ALIASSECRET\nnotes: *id\n", encoding="utf-8")
    with pytest.raises(SettingsError) as error:
        load_settings(raw, environ={})
    assert "ALIASSECRET" not in str(error.value)

    depth = tmp_path / "depth.yaml"
    depth.write_text("notes: " + "[" * 40 + "]" * 40 + "\n", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_settings(depth, environ={})

    monkeypatch.setattr(settings_module, "MAX_YAML_NODES", 12)
    nodes = write_config(
        tmp_path / "nodes.yaml", {"images": ["a.jpg"] * 20}
    )
    with pytest.raises(SettingsError):
        load_settings(nodes, environ={})
    monkeypatch.setattr(settings_module, "MAX_YAML_NODES", 10_000)

    for name, data in (
        ("watch-null.yaml", {"watch": None}),
        ("api-null.yaml", {"api": None}),
        ("calibration-null.yaml", {"calibration": None}),
        ("thresholds-null.yaml", {"watch": {"thresholds": None}}),
        ("limits-null.yaml", {"calibration": {"limits": None}}),
    ):
        path = write_config(tmp_path / name, data)
        with pytest.raises(SettingsError):
            load_settings(path, environ={})

    huge = tmp_path / "huge-int.yaml"
    huge.write_text("interval: 1" + "9" * 399 + "\n", encoding="utf-8")
    with pytest.raises(SettingsError) as error:
        load_settings(huge, environ={})
    assert not isinstance(error.value, OverflowError)
    assert "999" not in str(error.value)
    huge_api = tmp_path / "huge-api.yaml"
    huge_api.write_text("api:\n  timeout: 1" + "9" * 399 + "\n", encoding="utf-8")
    with pytest.raises(SettingsError) as error:
        load_settings(huge_api, environ={})
    assert not isinstance(error.value, OverflowError)


def test_public_errors_do_not_retain_yaml_exception_text(tmp_path):
    malformed = tmp_path / "malformed.yaml"
    malformed.write_text(
        "api:\n  url: [unclosed\nSENTINEL_MALFORMED: value\n", encoding="utf-8"
    )
    with pytest.raises(SettingsError) as error:
        load_settings(malformed, environ={})
    formatted = "".join(
        traceback.format_exception(
            type(error.value), error.value, error.value.__traceback__
        )
    )
    assert "SENTINEL_MALFORMED" not in formatted
    assert error.value.__cause__ is None

   # 注意：第三个用例使用非法 env 标识符，使最终 API 校验失败且不回显值。
    for text, sentinel in (
        ("camera_id: &x SENTINEL_ALIAS\nnotes: *x\n", "SENTINEL_ALIAS"),
        ("images: [SENTINEL_TYPE, 1]\n", "SENTINEL_TYPE"),
        (
            "api:\n  api_key_env: SENTINEL-KEY\n",
            "SENTINEL-KEY",
        ),
    ):
        path = tmp_path / f"public-{abs(hash(text))}.yaml"
        path.write_text(text, encoding="utf-8")
        with pytest.raises(SettingsError) as error:
            load_settings(path, environ={})
        formatted = "".join(
            traceback.format_exception(
                type(error.value), error.value, error.value.__traceback__
            )
        )
        assert sentinel not in formatted
        assert sentinel not in str(error.value)


def test_invalid_source_interpolation_nul_and_cli_empty_values(
    tmp_path, monkeypatch, capsys
):
    for index, source in enumerate(
        ["${not-valid-SECRET}", "env:not-valid-SECRET", "rtsp://host/\x00SECRET"]
    ):
        path = write_config(tmp_path / f"bad-source-{index}.yaml", {"source": source})
        with pytest.raises(SettingsError) as error:
            load_settings(path, environ={})
        assert "SECRET" not in str(error.value)
        assert "\x00" not in str(error.value)

    _clear_api_env(monkeypatch)
    reference = write_image(tmp_path / "ref.jpg", seed=30)
    exit_code = camera_watch_module.main(
        [
            "--source", "",
            "--reference", str(reference),
            "--once", "--dry-run",
        ]
    )
    capsys.readouterr()
    assert exit_code == 1

    image = write_image(tmp_path / "img.jpg", seed=31)
    exit_code = calibrate_module.main(
        ["--images", str(image), "--dry-run", "--store", ""]
    )
    capsys.readouterr()
    assert exit_code == 1
    exit_code = calibrate_module.main(
        ["--images", str(image), "--dry-run", "--operator", ""]
    )
    capsys.readouterr()
    assert exit_code == 1


def test_watch_rejects_final_invalid_api_when_auto_calibration_uses_it(
    tmp_path, monkeypatch, capsys
):
    _clear_api_env(monkeypatch)
    monkeypatch.setenv("CAMERA_WATCH_API_URL", "http://bad-env.test/v1")
    reference = write_image(tmp_path / "ref.jpg", seed=41)
    exit_code = camera_watch_module.main(
        [
            "--source", "fake.mp4",
            "--reference", str(reference),
            "--store", str(tmp_path / "store.json"),
            "--auto-calibrate", "--once",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "bad-env" not in captured.out


def test_cli_config_key_placeholder_and_malformed_yaml_no_echo(
    tmp_path, monkeypatch, capsys
):
    _clear_api_env(monkeypatch)
    key_config = write_config(
        tmp_path / "key-placeholder.yaml", {"api": {"api_key_env": "SENTINEL-KEY"}}
    )
    exit_code = calibrate_module.main(["--config", str(key_config)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "SENTINEL-KEY" not in captured.out

    malformed = tmp_path / "malformed.yaml"
    malformed.write_text(
        "api:\n  url: [unclosed\nCLI_SENTINEL: value\n", encoding="utf-8"
    )
    exit_code = camera_watch_module.main(["--config", str(malformed)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "CLI_SENTINEL" not in captured.out
    assert json.loads(captured.out.strip())["reason"] == "config_error"


# --------------------------------------------------- H9b: semantic merge timing
def _shared_config_with(tmp_path, **sections):
    config_path, reference = shared_config(tmp_path, dry_run=True, once=True)
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    for key, value in sections.items():
        data[key] = value
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return config_path, reference


def test_loader_defers_cross_field_semantics_until_effective_validation(tmp_path):
    path, _reference = _shared_config_with(
        tmp_path,
        calibration={
            "min_consensus": 3,
            "max_frames": 2,
            "limits": {"bed_min_area": 0.9, "bed_max_area": 0.1},
        },
        watch={
            "frame_buffer_size": 2,
            "min_calibration_frames": 3,
            "thresholds": {"min_occupied_cells": 10},
        },
    )
    settings = load_settings(path, environ={})
    assert settings.calibration.min_consensus == 3
    assert settings.calibration.max_frames == 2
    assert settings.watch.frame_buffer_size == 2
    assert settings.watch.min_calibration_frames == 3
    with pytest.raises(ValueError):
        settings.calibration.validate()
    with pytest.raises(ValueError):
        settings.watch.validate()
    with pytest.raises(ValueError):
        settings.watch.thresholds.validate()
    with pytest.raises(ValueError):
        settings.watch.calibration.limits.validate()


def test_shared_calibration_cross_invalid_is_fixed_by_cli_for_both_clis(
    tmp_path, monkeypatch, capsys
):
    config_path, _reference = _shared_config_with(
        tmp_path, calibration={"min_consensus": 3, "max_frames": 2}
    )
    load_settings(config_path, environ={})

    assert calibrate_module.main(
        ["--config", str(config_path), "--max-frames", "3"]
    ) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out.strip())["reason"] == "dry_run"

    monkeypatch.setattr(
        camera_watch_module,
        "open_capture",
        lambda source: FakeCapture([np.zeros((16, 16, 3), np.uint8)]),
    )
    exit_code = camera_watch_module.main(
        ["--config", str(config_path), "--max-frames", "3"]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "config_error" not in captured.out


def test_watch_min_frames_cross_fixed_by_cli_and_calibrate_ignores_watch(
    tmp_path, monkeypatch, capsys
):
    config_path, _reference = _shared_config_with(
        tmp_path,
        watch={"min_calibration_frames": 2},
        calibration={"min_consensus": 3},
    )

    # calibrate does not use the watch section, so its final calibration is
    # valid and runnable even while the watch-only combination is invalid.
    assert calibrate_module.main(["--config", str(config_path)]) == 2
    capsys.readouterr()
    assert calibrate_module.main(
        ["--config", str(config_path), "--min-consensus", "2"]
    ) == 2
    capsys.readouterr()

    # watch must reject the invalid effective combination.
    exit_code = camera_watch_module.main(["--config", str(config_path)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["reason"] == "config_error"

    # and the explicit CLI override repairs the final watch combination.
    monkeypatch.setattr(
        camera_watch_module,
        "open_capture",
        lambda source: FakeCapture([np.zeros((16, 16, 3), np.uint8)]),
    )
    exit_code = camera_watch_module.main(
        ["--config", str(config_path), "--min-consensus", "2"]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "config_error" not in captured.out


def test_final_merged_invalid_semantics_are_rejected_for_both_clis(
    tmp_path, capsys
):
    config_path, _reference = _shared_config_with(
        tmp_path, calibration={"min_consensus": 3, "max_frames": 2}
    )
    exit_code = calibrate_module.main(["--config", str(config_path)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["reason"] == "config_error"
    exit_code = camera_watch_module.main(["--config", str(config_path)])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert json.loads(captured.out.strip())["reason"] == "config_error"

    for index, sections in enumerate(
        (
            {"watch": {"min_calibration_frames": 6}},
            {"watch": {"min_frame_mean": 100.0, "max_frame_mean": 50.0}},
            {"watch": {"thresholds": {"min_occupied_cells": 10}}},
            {"calibration": {"limits": {"bed_min_area": 0.9, "bed_max_area": 0.1}}},
        )
    ):
        # Build each case from the shared prefix in its own temp directory.
        prefix_dir = tmp_path / f"case-{index}"
        path, _ref = _shared_config_with(prefix_dir, **sections)
        exit_code = camera_watch_module.main(["--config", str(path)])
        captured = capsys.readouterr()
        assert exit_code == 1
        assert json.loads(captured.out.strip())["reason"] == "config_error"


def test_reasoning_effort_is_optional_and_validated():
    body = build_vision_request_body(
        model="vision-test",
        prompt="prompt",
        image_jpeg_bytes=b"\xff\xd8img",
        max_tokens=64,
    )
    assert "reasoning_effort" not in body
    for value in ("none", "low", "medium", "high"):
        body = build_vision_request_body(
            model="vision-test",
            prompt="prompt",
            image_jpeg_bytes=b"\xff\xd8img",
            max_tokens=64,
            reasoning_effort=value,
        )
        assert body["reasoning_effort"] == value
    for bad in ("bad-SECRET", "", 1):
        with pytest.raises(ApiConfigError) as error:
            build_vision_request_body(
                model="vision-test",
                prompt="prompt",
                image_jpeg_bytes=b"\xff\xd8img",
                max_tokens=64,
                reasoning_effort=bad,
            )
        assert "bad-SECRET" not in str(error.value)
        with pytest.raises(ApiConfigError) as error:
            VisionApiClient(VisionApiConfig(reasoning_effort=bad))
        assert "bad-SECRET" not in str(error.value)


def test_chat_request_body_includes_configured_reasoning_effort(monkeypatch):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    sent = []

    def transport(request, timeout, max_bytes):
        sent.append(json.loads(request.data.decode("utf-8")))
        return (
            200,
            {},
            json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode("utf-8"),
        )

    client = VisionApiClient(
        VisionApiConfig(
            api_key_env="TEST_CAMERA_WATCH_KEY",
            reasoning_effort="none",
            max_retries=0,
            max_response_bytes=4096,
        ),
        transport=transport,
    )
    assert client.chat("prompt", b"\xff\xd8img") == "ok"
    assert sent[0]["reasoning_effort"] == "none"


def test_reasoning_effort_yaml_and_cli_override(tmp_path, monkeypatch, capsys):
    config_path, _reference = shared_config(tmp_path, dry_run=True, once=True)
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    data["api"]["reasoning_effort"] = "none"
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    settings = load_settings(config_path, environ={})
    assert settings.api.reasoning_effort == "none"

    bad_path = write_config(
        tmp_path / "bad-reasoning.yaml",
        {"api": {"reasoning_effort": "BAD-REASONING-SECRET"}},
    )
    with pytest.raises(SettingsError) as error:
        load_settings(bad_path, environ={})
    assert "BAD-REASONING-SECRET" not in str(error.value)

    captured: dict[str, object] = {}

    class FakeClient(RecordingClient):
        pass

    def fake_calibrate(frames, client, **kwargs):
        captured["client_config"] = client.config
        return CalibrationRunResult(status="pending", reason="fake")

    monkeypatch.setattr(calibrate_module, "VisionApiClient", FakeClient)
    monkeypatch.setattr(calibrate_module, "calibrate_and_save", fake_calibrate)
    exit_code = calibrate_module.main(
        ["--config", str(config_path), "--reasoning-effort", "high"]
    )
    capsys.readouterr()
    assert exit_code == 2
    assert captured["client_config"].reasoning_effort == "high"

    exit_code = calibrate_module.main(
        ["--config", str(config_path), "--reasoning-effort", "BAD-CLI-SECRET"]
    )
    captured_out = capsys.readouterr()
    assert exit_code == 1
    assert "BAD-CLI-SECRET" not in captured_out.out
    assert json.loads(captured_out.out.strip())["reason"] == "config_error"


def test_watch_cli_reasoning_effort_override_is_forwarded(
    tmp_path, monkeypatch, capsys
):
    config_path, _reference = shared_config(tmp_path, dry_run=False, once=True)
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    data["api"]["reasoning_effort"] = "low"
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    captured: dict[str, object] = {}

    class FakeClient(RecordingClient):
        def __init__(self, config):
            captured["config"] = config

        def chat(self, prompt, image):
            raise AssertionError("one frame must not call the API")

    monkeypatch.setattr(camera_watch_module, "VisionApiClient", FakeClient)
    monkeypatch.setattr(
        camera_watch_module,
        "open_capture",
        lambda source: FakeCapture([np.zeros((32, 32, 3), np.uint8)]),
    )
    exit_code = camera_watch_module.main(
        [
            "--config", str(config_path),
            "--auto-calibrate", "--once",
            "--reasoning-effort", "high",
        ]
    )
    capsys.readouterr()
    assert exit_code == 0
    assert captured["config"].reasoning_effort == "high"


class _ReadFakeResponse:
    def __init__(self, body=b"", *, error=None, status=200):
        self._stream = io.BytesIO(body)
        self._error = error
        self.status = status
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def read(self, size=-1):
        if self._error is not None:
            raise self._error
        return self._stream.read(size)

    def close(self):
        return None


class _ReadFakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def open(self, request, timeout=None):
        self.calls.append((request, timeout))
        return self.responses.pop(0)


@pytest.mark.parametrize(
    "read_error",
    [
        AttributeError("'NoneType' object has no attribute 'read'"),
        http.client.IncompleteRead(b"partial"),
        OSError("connection reset"),
    ],
)
def test_default_transport_maps_read_exceptions_and_retries(
    monkeypatch, read_error
):
    monkeypatch.setenv("TEST_CAMERA_WATCH_KEY", "secret")
    envelope = json.dumps(
        {"choices": [{"message": {"content": "ok"}}]}
    ).encode("utf-8")
    opener = _ReadFakeOpener(
        [_ReadFakeResponse(error=read_error), _ReadFakeResponse(body=envelope)]
    )
    monkeypatch.setattr(api_client_module, "_HTTP_OPENER", opener)
    sleeps = []
    client = VisionApiClient(
        VisionApiConfig(
            api_key_env="TEST_CAMERA_WATCH_KEY",
            timeout=5.0,
            max_retries=1,
            max_response_bytes=4096,
        ),
        sleep=sleeps.append,
    )
    assert client.chat("prompt", b"\xff\xd8img") == "ok"
    assert len(opener.calls) == 2
    assert len(sleeps) == 1


def test_default_transport_read_attribute_error_is_sanitised(monkeypatch):
    opener = _ReadFakeOpener(
        [
            _ReadFakeResponse(
                error=AttributeError("'NoneType' object has no attribute 'read'")
            )
        ]
    )
    monkeypatch.setattr(api_client_module, "_HTTP_OPENER", opener)
    request = urllib.request.Request(
        "https://example.test/v1/chat/completions",
        data=b"{}",
        method="POST",
    )
    with pytest.raises(ApiTransportError) as error:
        api_client_module._urlopen_transport(request, 1.0, 4096)
    assert "NoneType" not in str(error.value)


def test_grid_spec_remains_accepted_by_calibration_config():
    config = CalibrationConfig(grid=GridSpec(4, 4))
    config.validate()
    assert isinstance(config.grid, GridSpec)
