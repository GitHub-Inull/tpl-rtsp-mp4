"""FastAPI internal API tests: auth, calibration, preview, caption clip, errors."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from test_yolo_helpers import (
    BED,
    OTHER,
    PERSON,
    FakeCaptionClient,
    FakeDetector,
    FakeNas,
    FakeSource,
    detection,
    make_frame,
    make_service,
    make_settings,
)
from tools.yolo_monitor.app import create_app
from tools.yolo_monitor.errors import ConfigError

TOKEN = "test-internal-token-abc123"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def lease_id(api, seconds: float = 30.0) -> str:
    response = api.client.get(
        "/preview",
        headers=AUTH,
        params={"variant": "current", "lease_seconds": seconds},
    )
    assert response.status_code == 200, response.text
    assert response.headers["x-yolo-frame-lease"] == "1"
    frame_id = response.headers["x-yolo-frame-id"]
    assert frame_id.startswith("lease:")
    return frame_id


def build_api(
    tmp_path,
    monkeypatch,
    *,
    settings=None,
    caption_client=None,
    nas_client=None,
    detector=None,
    pose=None,
    frame_source=None,
    clip_sampler=None,
    shift_detector_factory=None,
):
    monkeypatch.setenv("YOLO_SERVICE_TOKEN", TOKEN)
    settings = settings or make_settings(tmp_path)
    service, clock, store = make_service(
        tmp_path,
        settings=settings,
        detector=detector,
        pose=pose,
        frame_source=frame_source,
        caption_client=caption_client,
        nas_client=nas_client,
        clip_sampler=clip_sampler,
        shift_detector_factory=shift_detector_factory,
    )
    app = create_app(settings, service)
    return SimpleNamespace(
        client=TestClient(app, raise_server_exceptions=False),
        service=service,
        clock=clock,
        store=store,
        settings=settings,
        app=app,
    )


def test_app_creation_refuses_missing_service_token(tmp_path, monkeypatch):
    monkeypatch.delenv("YOLO_SERVICE_TOKEN", raising=False)
    settings = make_settings(tmp_path)
    service, _, _ = make_service(tmp_path, settings=settings)
    with pytest.raises(ConfigError):
        create_app(settings, service)


def test_auth_rejects_missing_wrong_and_deleted_token_without_echo(tmp_path, monkeypatch):
    api = build_api(tmp_path, monkeypatch)
    for headers in ({}, {"Authorization": "Bearer wrong-token"}, {"Authorization": "Basic x"}, {"Authorization": "Bearer "}):
        response = api.client.get("/health", headers=headers)
        assert response.status_code == 401
        assert TOKEN not in response.text
        assert "wrong-token" not in response.text
    assert api.client.get("/health", headers=AUTH).status_code == 200
    # Docs are disabled.
    assert api.client.get("/docs", headers=AUTH).status_code == 404
    assert api.client.get("/openapi.json", headers=AUTH).status_code == 404
    # Removing the environment token after startup rejects all requests safely.
    monkeypatch.delenv("YOLO_SERVICE_TOKEN")
    response = api.client.get("/status", headers=AUTH)
    assert response.status_code == 503
    assert TOKEN not in response.text


def test_health_and_status_shapes_are_safe_and_calibration_is_direct(tmp_path, monkeypatch):
    caption = FakeCaptionClient("unused")
    nas = FakeNas()
    api = build_api(tmp_path, monkeypatch, caption_client=caption, nas_client=nas)
    health = api.client.get("/health", headers=AUTH)
    assert health.status_code == 200
    health_data = health.json()
    assert health_data["status"] == "ok"
    assert health_data["calibration_configured"] is False
    assert TOKEN not in health.text

    status = api.client.get("/status", headers=AUTH)
    assert status.status_code == 200
    data = status.json()
    for key in (
        "running",
        "model",
        "pose_model",
        "device",
        "camera_connected",
        "last_frame_at",
        "current_calibration",
        "pending_proposal",
        "auto_recalibrate",
        "caption_configured",
        "nas_event_posting",
        "last_error",
    ):
        assert key in data, key
    assert data["caption_configured"] is True
    assert data["nas_event_posting"] is True
    assert data["auto_recalibrate"] is False
    assert TOKEN not in status.text
    assert "yolo-camera" not in status.text
    assert data["event_camera_id"] == "camera1"
    assert data["stream_id"] == "camera2"
    assert data["latest_frame_id"] is None

    api.service.process_frame(make_frame(1), now=api.clock.monotonic(), wall=api.clock.wall())
    manual = api.client.post(
        "/calibration/manual",
        headers=AUTH,
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": OTHER,
            "actor": "webuser",
            "frame_id": lease_id(api),
        },
    )
    assert manual.status_code == 200
    body = manual.json()
    assert body["current"]["bed_roi"] == BED
    assert body["current"]["person_roi"] == PERSON
    assert body["current"]["other_person_roi"] == OTHER
    assert body["current"]["confirmed_by"] == "webuser"
    assert body["pending"] is None

    status2 = api.client.get("/status", headers=AUTH).json()
    assert status2["current_calibration"]["person_roi"] == PERSON
    assert status2["pending_proposal"] is None
    calibration = api.client.get("/calibration", headers=AUTH).json()
    assert calibration["current"]["version"] == 1
    assert calibration["pending"] is None
    assert calibration["camera_id"] == "camera2"
    assert calibration["auto_recalibrate"] is False


def test_manual_rejects_door_unknown_actor_and_bad_roi_with_generic_errors(tmp_path, monkeypatch):
    api = build_api(tmp_path, monkeypatch)
    api.service.process_frame(make_frame(1), now=api.clock.monotonic(), wall=api.clock.wall())
    valid_lease = lease_id(api)
    secret = "super-secret-actor-value"
    cases = [
        {"bed_roi": BED, "person_roi": PERSON, "door_roi": [0, 0, 1, 1], "actor": secret, "frame_id": valid_lease},
        {"bed_roi": BED, "person_roi": PERSON, "actor": secret, "extra": "x", "frame_id": valid_lease},
        {"bed_roi": BED, "person_roi": PERSON, "other_person_roi": None, "actor": "bad actor!", "frame_id": valid_lease},
        {"bed_roi": [0, 0, 0, 1], "person_roi": PERSON, "actor": secret, "frame_id": valid_lease},
        {"bed_roi": [True, 0, 1, 1], "person_roi": PERSON, "actor": secret, "frame_id": valid_lease},
        {"bed_roi": BED, "person_roi": PERSON, "other_person_roi": PERSON, "actor": "web", "frame_id": valid_lease},
        {"bed_roi": "secret-bed-value", "person_roi": PERSON, "actor": secret, "frame_id": valid_lease},
        {"bed_roi": BED, "person_roi": PERSON, "actor": "web"},
    ]
    for payload in cases:
        response = api.client.post("/calibration/manual", headers=AUTH, json=payload)
        assert response.status_code == 422
        assert secret not in response.text
        assert "door_roi" not in response.text
        assert "secret-bed-value" not in response.text
    malformed = api.client.post(
        "/calibration/manual",
        headers={**AUTH, "Content-Type": "application/json"},
        content=json.dumps({"bed_roi": secret}).encode(),
    )
    assert malformed.status_code == 422
    assert secret not in malformed.text
    assert api.client.get("/calibration", headers=AUTH).json()["current"] is None


def test_propose_confirm_reject_flow_and_conflicts(tmp_path, monkeypatch):
    proposal_json = json.dumps(
        {"bed_roi": BED, "person_roi": PERSON, "other_person_roi": OTHER, "confidence": 0.8}
    )
    caption = FakeCaptionClient(proposal_json)
    api = build_api(tmp_path, monkeypatch, caption_client=caption, detector=FakeDetector([]))
    # No pending yet; proposal identity is required, so no-pending actions use
    # a syntactically valid id and still return 409.
    assert (
        api.client.post(
            "/calibration/confirm", headers=AUTH, json={"proposal_id": "missing"}
        ).status_code
        == 409
    )
    assert (
        api.client.post(
            "/calibration/reject", headers=AUTH, json={"proposal_id": "missing"}
        ).status_code
        == 409
    )
    assert api.client.post("/calibration/confirm", headers=AUTH, json={}).status_code == 422
    # No frame yet -> 503.
    assert api.client.post("/calibration/propose/api", headers=AUTH, json={}).status_code == 503
    api.service.process_frame(make_frame(1), now=api.clock.monotonic(), wall=api.clock.wall())
    manual = api.client.post(
        "/calibration/manual",
        headers=AUTH,
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "actor": "web",
            "frame_id": lease_id(api),
        },
    )
    assert manual.status_code == 200
    assert manual.json()["current"]["version"] == 1
    proposed = api.client.post("/calibration/propose/api", headers=AUTH, json={})
    assert proposed.status_code == 200
    pending = proposed.json()["pending"]
    assert pending["source"] == "api"
    assert pending["confirmed_by"] is None
    assert pending["confidence"] == 0.8
    assert pending["proposal_id"]
    assert proposed.json()["current"]["version"] == 1
    assert api.store.current["version"] == 1
    assert api.client.get("/status", headers=AUTH).json()["pending_proposal"]["source"] == "api"
    # A second API proposal does not overwrite the pending proposal.
    second = api.client.post("/calibration/propose/api", headers=AUTH, json={})
    assert second.status_code == 409
    assert api.store.pending["proposal_id"] == pending["proposal_id"]
    wrong = api.client.post(
        "/calibration/confirm", headers=AUTH, json={"proposal_id": "old-id", "actor": "webuser"}
    )
    assert wrong.status_code == 409
    assert api.store.current["version"] == 1
    confirmed = api.client.post(
        "/calibration/confirm",
        headers=AUTH,
        json={"proposal_id": pending["proposal_id"], "actor": "webuser"},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["current"]["version"] == 2
    assert confirmed.json()["current"]["confirmed_by"] == "webuser"
    assert confirmed.json()["pending"] is None
    assert confirmed.json()["current"]["proposal_id"] == pending["proposal_id"]
    assert (
        api.client.post(
            "/calibration/confirm", headers=AUTH, json={"proposal_id": pending["proposal_id"]}
        ).status_code
        == 409
    )

    proposal = api.client.post("/calibration/propose/api", headers=AUTH, json={"actor": "web"}).json()
    assert proposal["pending"]["version"] == 3
    rejected = api.client.post(
        "/calibration/reject",
        headers=AUTH,
        json={"proposal_id": proposal["pending"]["proposal_id"]},
    )
    assert rejected.status_code == 200
    assert rejected.json()["pending"] is None
    assert rejected.json()["current"]["version"] == 2
    assert (
        api.client.post(
            "/calibration/reject",
            headers=AUTH,
            json={"proposal_id": proposal["pending"]["proposal_id"]},
        ).status_code
        == 409
    )


def test_propose_without_vision_returns_503(tmp_path, monkeypatch):
    api = build_api(tmp_path, monkeypatch)
    api.service.process_frame(make_frame(1), now=api.clock.monotonic(), wall=api.clock.wall())
    response = api.client.post("/calibration/propose/api", headers=AUTH, json={})
    assert response.status_code == 503
    assert "vision" in response.json()["detail"]


def test_auto_recalibrate_endpoint_validates_body(tmp_path, monkeypatch):
    api = build_api(tmp_path, monkeypatch)
    assert api.client.get("/status", headers=AUTH).json()["auto_recalibrate"] is False
    on = api.client.post("/auto-recalibrate", headers=AUTH, json={"enabled": True})
    assert on.status_code == 200
    assert on.json() == {"auto_recalibrate": True, "auto_recalibrate_generation": 1}
    assert api.client.get("/calibration", headers=AUTH).json()["auto_recalibrate"] is True
    off = api.client.post("/auto-recalibrate", headers=AUTH, json={"enabled": False})
    assert off.status_code == 200
    assert api.client.get("/calibration", headers=AUTH).json()["auto_recalibrate"] is False
    for body in ({"enabled": "true"}, {"enabled": 1}, {"enabled": True, "x": 1}, {}):
        response = api.client.post("/auto-recalibrate", headers=AUTH, json=body)
        assert response.status_code == 422
        assert response.json() == {"detail": "invalid request"}


def test_preview_returns_jpeg_without_opening_camera_and_validates_variant(tmp_path, monkeypatch):
    source = FakeSource([make_frame(2)])
    caption = FakeCaptionClient(
        json.dumps({"bed_roi": BED, "person_roi": PERSON, "other_person_roi": None, "confidence": 0.9})
    )
    api = build_api(
        tmp_path,
        monkeypatch,
        frame_source=source,
        caption_client=caption,
        detector=FakeDetector([detection(PERSON)]),
    )
    no_frame = api.client.get("/preview", headers=AUTH)
    assert no_frame.status_code == 503
    api.service.process_frame(make_frame(2), now=api.clock.monotonic(), wall=api.clock.wall())
    api.client.post(
        "/calibration/manual",
        headers=AUTH,
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "actor": "web",
            "frame_id": lease_id(api),
        },
    )
    for variant in ("current", "raw"):
        response = api.client.get(f"/preview?variant={variant}", headers=AUTH)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("image/jpeg")
        assert "no-store" in response.headers["cache-control"]
        assert response.content[:2] == b"\xff\xd8"
        assert response.headers["x-yolo-frame-id"].startswith("lease:")
    # No pending yet -> pending preview is a conflict, never a silent current fallback.
    assert api.client.get("/preview?variant=pending", headers=AUTH).status_code == 409
    proposed = api.client.post("/calibration/propose/api", headers=AUTH, json={})
    assert proposed.status_code == 200
    pending = proposed.json()["pending"]
    pending_preview = api.client.get(
        "/preview",
        headers=AUTH,
        params={"variant": "pending", "proposal_id": pending["proposal_id"]},
    )
    assert pending_preview.status_code == 200
    assert pending_preview.content[:2] == b"\xff\xd8"
    # A proposal id that does not match the pending proposal is rejected.
    wrong = api.client.get(
        "/preview", headers=AUTH, params={"variant": "pending", "proposal_id": "wrong"}
    )
    assert wrong.status_code == 409
    bad = api.client.get("/preview?variant=secret", headers=AUTH)
    assert bad.status_code == 422
    assert source.open_calls == 0
    assert source.read_calls == 0


def test_caption_clip_multipart_flow_and_errors(tmp_path, monkeypatch):
    sampler_calls = []

    def sampler(data, start, end, max_frames):
        sampler_calls.append((data, start, end, max_frames))
        return [b"frame-a", b"frame-b"]

    caption = FakeCaptionClient("a person gets out of bed")
    api = build_api(tmp_path, monkeypatch, caption_client=caption, clip_sampler=sampler)
    response = api.client.post(
        "/caption/clip",
        headers=AUTH,
        files={"file": ("clip.mp4", b"video-bytes", "video/mp4")},
        data={"start_ms": "100", "end_ms": "900"},
    )
    assert response.status_code == 200
    assert response.json() == {"caption": "a person gets out of bed", "frames": 2}
    assert sampler_calls == [(b"video-bytes", 100, 900, 3)]
    assert len(caption.calls) == 2

    missing = api.client.post("/caption/clip", headers=AUTH, data={"start_ms": "0"})
    assert missing.status_code == 415
    no_file = api.client.post(
        "/caption/clip",
        headers=AUTH,
        files={"other": ("x.bin", b"x", "application/octet-stream")},
    )
    assert no_file.status_code == 422
    bad_start = api.client.post(
        "/caption/clip",
        headers=AUTH,
        files={"file": ("clip.mp4", b"video", "video/mp4")},
        data={"start_ms": "-1"},
    )
    assert bad_start.status_code == 422
    bad_range = api.client.post(
        "/caption/clip",
        headers=AUTH,
        files={"file": ("clip.mp4", b"video", "video/mp4")},
        data={"start_ms": "900", "end_ms": "100"},
    )
    assert bad_range.status_code == 422
    assert "900" not in bad_range.text


def test_empty_bodies_are_rejected_but_missing_key_caption_maps_to_503(tmp_path, monkeypatch):
    from tools.camera_watch.api_client import MissingApiKeyError

    api = build_api(
        tmp_path,
        monkeypatch,
        caption_client=FakeCaptionClient(error=MissingApiKeyError("API key environment variable is not set")),
        clip_sampler=lambda data, start, end, frames: [b"frame"],
    )
    # confirm/reject require proposal_id; a missing body is a validation error.
    assert api.client.post("/calibration/confirm", headers=AUTH).status_code == 422
    assert api.client.post("/calibration/reject", headers=AUTH).status_code == 422
    response = api.client.post(
        "/caption/clip",
        headers=AUTH,
        files={"file": ("clip.mp4", b"video", "video/mp4")},
    )
    assert response.status_code == 503
    assert "API key" not in response.text
    assert response.json() == {"detail": "caption API is not configured"}


def test_caption_clip_unconfigured_503_and_oversized_413(tmp_path, monkeypatch):
    api = build_api(tmp_path, monkeypatch)
    response = api.client.post(
        "/caption/clip",
        headers=AUTH,
        files={"file": ("clip.mp4", b"video", "video/mp4")},
    )
    assert response.status_code == 503

    settings = make_settings(tmp_path / "small", vision={"max_clip_bytes": 1024})
    api2 = build_api(
        tmp_path / "small",
        monkeypatch,
        settings=settings,
        caption_client=FakeCaptionClient("ok"),
        clip_sampler=lambda data, start, end, frames: [b"frame"],
    )
    too_big = api2.client.post(
        "/caption/clip",
        headers=AUTH,
        files={"file": ("clip.mp4", b"x" * 2048, "video/mp4")},
    )
    assert too_big.status_code == 413
    assert "clip" in too_big.json()["detail"]


def test_unexpected_errors_and_corrupt_store_are_sanitized(tmp_path, monkeypatch):
    api = build_api(tmp_path, monkeypatch)
    secret = "internal-secret-value"
    original = api.service.get_status

    def boom():
        raise RuntimeError(secret)

    api.service.get_status = boom
    response = api.client.get("/status", headers=AUTH)
    assert response.status_code == 500
    assert response.json() == {"detail": "internal service error"}
    assert secret not in response.text
    api.service.get_status = original

    from pathlib import Path

    path = Path(api.settings.store)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken", encoding="utf-8")
    corrupt = api.client.get("/calibration", headers=AUTH)
    assert corrupt.status_code == 500
    assert TOKEN not in corrupt.text
    assert response.status_code == 500
    # Corrupt file is not overwritten by a calibration mutation.
    mutation = api.client.post("/auto-recalibrate", headers=AUTH, json={"enabled": True})
    assert mutation.status_code == 500
    assert path.read_text(encoding="utf-8") == "{broken"
