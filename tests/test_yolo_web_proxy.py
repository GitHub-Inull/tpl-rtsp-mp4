"""Web-side YOLO proxy tests with a fake internal HTTP service.

No socket is opened: ``app.web._yolo_http_request`` is patched per test.  The
tests exercise the NAS session/CSRF guards, audit rows and safe failure paths.
"""
import json
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from _api_helpers import anon_client, client, raw_client, web

FAKE_URL = "http://yolo.internal:9000"
FAKE_TOKEN = "test-only-yolo-service-token"
LEASE_FRAME_ID = "lease:000000000000000000000000:7"
FRAME_ID = "lease:000000000000000000000000:frame:3"
LEASE_ID_RE = r"^lease:[0-9a-f]{24}:[1-9][0-9]{0,8}$"
BED = [0.10, 0.20, 0.80, 0.90]
PERSON = [0.25, 0.45, 0.65, 0.85]
OTHER = [0.70, 0.50, 0.95, 0.90]
CURRENT = {
    "version": 3,
    "bed_roi": BED,
    "person_roi": PERSON,
    "other_person_roi": None,
    "confidence": 0.88,
    "source": "manual",
    "reference": {
        "path": "/srv/yolo/data/refs/private-reference.jpg",
        "sha256": "abc123",
        "lighting": "unknown",
    },
    "confirmed_by": "test-admin",
    "confirmed_at": "2026-01-01T00:00:00Z",
    "created_at": "2026-01-01T00:00:00Z",
}
PENDING = {
    **CURRENT,
    "version": 4,
    "source": "api",
    "confidence": 0.72,
    "confirmed_by": None,
    "confirmed_at": None,
    "proposal_id": "proposal-abc-123",
    "base_version": 3,
    "auto_generation": 0,
}


def configure_yolo(web, monkeypatch, *, url=FAKE_URL, token=FAKE_TOKEN):
    monkeypatch.setattr(
        web,
        "settings",
        replace(
            web.settings,
            yolo_service_url=url,
            yolo_service_token=token,
        ),
    )


def json_response(status, payload, headers=None):
    response_headers = {"content-type": "application/json"}
    if headers:
        response_headers.update(headers)
    return status, response_headers, json.dumps(payload).encode("utf-8")


class FakeYolo:
    def __init__(self, handler):
        self.handler = handler
        self.requests = []

    def __call__(self, method, path, *, headers, body, timeout):
        self.requests.append(
            {
                "method": method,
                "path": path,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
            }
        )
        return self.handler(method, path, headers, body, timeout)


def install_fake(web, monkeypatch, handler):
    fake = FakeYolo(handler)
    monkeypatch.setattr(web, "_yolo_http_request", fake)
    return fake


def newest(web, action):
    rows = web.db.list_audit_logs(limit=200, action=action)
    assert rows, f"missing audit action {action}"
    return rows[0]


def audit_detail(row):
    return json.loads(row["detail"]) if row["detail"] else {}


# ---- settings -------------------------------------------------------------


def test_yolo_settings_defaults_and_clamps(backend_env, monkeypatch):
    from app.config import load_settings

    settings = load_settings()
    assert settings.yolo_service_url == ""
    assert settings.yolo_service_token == ""
    assert settings.yolo_service_configured is False
    assert settings.yolo_service_timeout_seconds == 10
    assert settings.yolo_preview_timeout_seconds == 5
    assert settings.yolo_caption_timeout_seconds == 120

    # Optional tuning variables must not make application startup fail when a
    # value is malformed; they fall back to the documented defaults.
    monkeypatch.setenv("YOLO_SERVICE_TIMEOUT_SECONDS", "not-a-number")
    monkeypatch.setenv("YOLO_PREVIEW_TIMEOUT_SECONDS", "also-bad")
    monkeypatch.setenv("YOLO_CAPTION_TIMEOUT_SECONDS", "bad")
    fallback = load_settings()
    assert fallback.yolo_service_timeout_seconds == 10
    assert fallback.yolo_preview_timeout_seconds == 5
    assert fallback.yolo_caption_timeout_seconds == 120

    monkeypatch.setenv("YOLO_SERVICE_URL", " http://demo-user:demo-pass@yolo.internal:9000/ ")
    monkeypatch.setenv("YOLO_SERVICE_TOKEN", "internal-secret-token")
    monkeypatch.setenv("YOLO_SERVICE_TIMEOUT_SECONDS", "0")
    monkeypatch.setenv("YOLO_PREVIEW_TIMEOUT_SECONDS", "999")
    monkeypatch.setenv("YOLO_CAPTION_TIMEOUT_SECONDS", "-5")
    settings = load_settings()
    assert settings.yolo_service_url == "http://demo-user:demo-pass@yolo.internal:9000/"
    assert settings.yolo_service_configured is True
    assert settings.yolo_service_timeout_seconds == 1
    assert settings.yolo_preview_timeout_seconds == 30
    assert settings.yolo_caption_timeout_seconds == 1
    # Neither the YOLO token nor URL userinfo may appear in a settings repr/log.
    assert "internal-secret-token" not in repr(settings)
    assert "demo-user:demo-pass" not in repr(settings)

    # A URL without a token is still treated as unconfigured.
    monkeypatch.delenv("YOLO_SERVICE_TOKEN")
    assert load_settings().yolo_service_configured is False


# ---- status ---------------------------------------------------------------


def test_yolo_status_unconfigured_does_not_call_service(client, web, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("unconfigured YOLO must not be contacted")

    monkeypatch.setattr(web, "_yolo_http_request", forbidden)
    before = web.db.count_audit_logs()
    response = client.get("/api/yolo/status")
    assert response.status_code == 200
    assert response.json() == {
        "configured": False,
        "available": False,
        "running": False,
    }
    assert web.db.count_audit_logs() == before


def test_yolo_status_uses_token_and_redacts_server_paths(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)

    def handler(method, path, headers, body, timeout):
        assert method == "GET" and path == "/status"
        assert headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
        return json_response(
            200,
            {
                "running": True,
                "model": "yolov8n.pt",
                "pose_model": "yolov8n-pose.pt",
                "device": "cpu",
                "device_degraded": True,
                "device_note": "CUDA unavailable",
                "camera_connected": True,
                "camera_shifted": False,
                "last_frame_at": int(time.time() * 1000),
                "last_frame_age_seconds": 0.4,
                "latest_frame_id": FRAME_ID,
                "lease_epoch": "abc123def4567890",
                "service_instance_id": "abc123def4567890",
                "stream_id": "camera2",
                "event_camera_id": "camera1",
                "current_calibration": CURRENT,
                "pending_proposal": PENDING,
                "auto_recalibrate": False,
                "caption_configured": True,
                "nas_event_posting": True,
                "last_error": "",
            },
        )

    fake = install_fake(web, monkeypatch, handler)
    before = web.db.count_audit_logs()
    response = client.get("/api/yolo/status")
    assert response.status_code == 200
    data = response.json()
    assert data["configured"] is True
    assert data["running"] is True
    assert data["current_calibration"]["version"] == 3
    assert data["pending_proposal"]["version"] == 4
    # Server-side reference paths are not useful to the browser.
    assert "path" not in data["current_calibration"]["reference"]
    assert data["current_calibration"]["reference"]["sha256"] == "abc123"
    assert data["pending_proposal"]["proposal_id"] == "proposal-abc-123"
    assert data["stream_id"] == "camera2"
    assert data["event_camera_id"] == "camera1"
    assert data["web_camera_id"] == "camera1"
    assert data["camera_id_mismatch"] is False
    assert data["lease_epoch"] == "abc123def4567890"
    assert data["service_instance_id"] == "abc123def4567890"
    assert isinstance(data["latest_frame_id"], str)
    assert fake.requests[0]["headers"]["Authorization"] == f"Bearer {FAKE_TOKEN}"
    # Status polling is not an audited write.
    assert web.db.count_audit_logs() == before


def test_yolo_status_reports_camera_id_mismatch_without_rewriting(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)

    def handler(method, path, headers, body, timeout):
        return json_response(
            200,
            {
                "running": True,
                "event_camera_id": "camera2",
                "stream_id": "camera2",
                "event_camera_id_matches_nas": False,
                "nas_camera_id": "camera1",
            },
        )

    install_fake(web, monkeypatch, handler)
    response = client.get("/api/yolo/status")
    assert response.status_code == 200
    data = response.json()
    assert data["event_camera_id"] == "camera2"
    assert data["web_camera_id"] == "camera1"
    assert data["camera_id_mismatch"] is True
    # The status comparison never changes the deployment's own camera ID.
    assert web.settings.camera_id == "camera1"


def test_yolo_status_unreachable_is_safe_502(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)

    def handler(*args, **kwargs):
        raise TimeoutError("secret internal timeout")

    install_fake(web, monkeypatch, handler)
    response = client.get("/api/yolo/status")
    assert response.status_code == 502
    assert response.json()["detail"] == "YOLO service is unreachable"
    assert FAKE_TOKEN not in response.text
    assert FAKE_URL not in response.text


# ---- preview --------------------------------------------------------------


def test_yolo_preview_proxies_jpeg_with_private_cache_headers(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    jpeg = b"\xff\xd8\xff\xe0fake-jpeg"

    def handler(method, path, headers, body, timeout):
        assert method == "GET"
        assert path == "/preview?variant=pending&proposal_id=proposal-abc-123"
        assert headers["Accept"] == "image/jpeg"
        assert headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
        return (
            200,
            {"content-type": "image/jpeg", "x-yolo-frame-id": FRAME_ID},
            jpeg,
        )

    install_fake(web, monkeypatch, handler)
    before = web.db.count_audit_logs()
    response = client.get(
        "/api/yolo/preview",
        params={"variant": "pending", "proposal_id": "proposal-abc-123"},
    )
    assert response.status_code == 200
    assert response.content == jpeg
    assert response.headers["content-type"].startswith("image/jpeg")
    assert "public" not in response.headers["cache-control"].lower()
    assert "no-store" in response.headers["cache-control"].lower()
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["x-yolo-frame-id"] == FRAME_ID
    # Preview polling is a read and must not flood the audit log.
    assert web.db.count_audit_logs() == before


def test_yolo_preview_rejects_non_jpeg_or_unconfigured(client, web, monkeypatch):
    # Unconfigured: no internal request.
    response = client.get("/api/yolo/preview")
    assert response.status_code == 503

    configure_yolo(web, monkeypatch)

    def html_handler(*args, **kwargs):
        return 200, {"content-type": "text/html"}, b"<html>not an image</html>"

    install_fake(web, monkeypatch, html_handler)
    response = client.get("/api/yolo/preview")
    assert response.status_code == 502
    assert response.json()["detail"] == "YOLO preview did not return a JPEG image"

    # Upstream preview errors (e.g. no camera frame yet) stay safe HTTP errors
    # instead of becoming an unhandled 500.
    def unavailable(*args, **kwargs):
        return json_response(503, {"detail": "no camera frame available"})

    install_fake(web, monkeypatch, unavailable)
    response = client.get("/api/yolo/preview")
    assert response.status_code == 503
    assert response.json()["detail"] == "no camera frame available"

    # Only an exact 200 JPEG is a successful preview; 204/206/3xx must not be
    # forwarded as if they were a camera image.
    def partial(*args, **kwargs):
        return 206, {"content-type": "image/jpeg"}, b"\xff\xd8partial"

    install_fake(web, monkeypatch, partial)
    response = client.get("/api/yolo/preview")
    assert response.status_code == 502
    assert "successful JPEG" in response.json()["detail"]


def test_yolo_preview_lease_requires_lease_headers(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    jpeg = b"\xff\xd8\xff\xe0leased-jpeg"

    def leased(method, path, headers, body, timeout):
        assert method == "GET"
        assert path == "/preview?variant=current&lease_seconds=30"
        assert headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
        return (
            200,
            {
                "content-type": "image/jpeg",
                "x-yolo-frame-id": LEASE_FRAME_ID,
                "x-yolo-frame-lease": "1",
                "x-yolo-frame-lease-ttl": "30",
            },
            jpeg,
        )

    install_fake(web, monkeypatch, leased)
    response = client.post("/api/yolo/preview/lease")
    assert response.status_code == 200
    assert response.content == jpeg
    assert response.headers["x-yolo-frame-id"] == LEASE_FRAME_ID
    assert response.headers["x-yolo-frame-lease"] == "1"
    assert response.headers["x-yolo-frame-lease-ttl"] == "30"

    # An ordinary preview's frame ID must not be accepted as a lease ID.
    ordinary = (
        200,
        {"content-type": "image/jpeg", "x-yolo-frame-id": FRAME_ID},
        jpeg,
    )
    install_fake(web, monkeypatch, lambda *args, **kwargs: ordinary)
    response = client.post("/api/yolo/preview/lease")
    assert response.status_code == 502
    assert "no-store" in response.headers["cache-control"]
    assert "public" not in response.headers["cache-control"].lower()

    # A normal current preview response (no lease headers) must not be
    # advertised as a lease.
    def not_leased(*args, **kwargs):
        return (
            200,
            {"content-type": "image/jpeg", "x-yolo-frame-id": LEASE_FRAME_ID},
            jpeg,
        )

    install_fake(web, monkeypatch, not_leased)
    response = client.post("/api/yolo/preview/lease")
    assert response.status_code == 502
    assert "did not create a frame lease" in response.json()["detail"]


def test_yolo_preview_lease_expired_and_changed_errors(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)

    def expired(*args, **kwargs):
        return json_response(410, {"detail": "camera frame lease expired; refresh preview"})

    install_fake(web, monkeypatch, expired)
    # Lease is created by a preview response; an upstream error detail is safe
    # and forwarded as 410 to the UI so it can show "重新抓取".
    response = client.post("/api/yolo/preview/lease")
    assert response.status_code == 410
    assert "refresh preview" in response.json()["detail"]

    def changed(*args, **kwargs):
        return json_response(409, {"detail": "pending calibration proposal changed; refresh and review"})

    install_fake(web, monkeypatch, changed)
    response = client.post("/api/yolo/preview/lease")
    assert response.status_code == 409


# ---- session / CSRF -------------------------------------------------------


def test_yolo_routes_require_session_and_csrf(client, web, raw_client, anon_client):
    post_paths = [
        "/api/yolo/calibration/api",
        "/api/yolo/calibration/manual",
        "/api/yolo/calibration/confirm",
        "/api/yolo/calibration/reject",
        "/api/yolo/auto-recalibrate",
    ]
    for path in post_paths:
        # CSRF is checked before the session gate.
        assert raw_client.post(path, json={}).status_code == 403
        assert anon_client.post(path, json={}).status_code == 401
        assert raw_client.get("/api/yolo/status").status_code == 401
        assert raw_client.get("/api/yolo/preview").status_code == 401

    # A valid session without the CSRF marker is still rejected.
    missing_csrf = TestClient(web.app)
    missing_csrf.cookies.update(client.cookies)
    try:
        assert missing_csrf.post("/api/yolo/calibration/api", json={}).status_code == 403
    finally:
        missing_csrf.close()


# ---- calibration actions --------------------------------------------------


def test_yolo_actions_forward_actor_and_audit(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    responses = {
        "/calibration/propose/api": {
            "current": CURRENT,
            "pending": PENDING,
            "auto_recalibrate": False,
        },
        "/calibration/manual": {
            "current": {**CURRENT, "version": 5},
            "pending": None,
            "auto_recalibrate": True,
        },
        "/calibration/confirm": {"current": {**PENDING, "version": 6}, "pending": None},
        "/calibration/reject": {"current": CURRENT, "pending": None},
        "/auto-recalibrate": {"auto_recalibrate": True},
    }
    calls = []

    def handler(method, path, headers, body, timeout):
        calls.append(
            {
                "method": method,
                "path": path,
                "payload": json.loads(body.decode("utf-8")) if body else None,
                "authorization": headers["Authorization"],
            }
        )
        return json_response(200, responses[path])

    install_fake(web, monkeypatch, handler)

    response = client.post("/api/yolo/calibration/api", json={})
    assert response.status_code == 200
    assert response.json()["pending"]["version"] == 4

    response = client.post(
        "/api/yolo/calibration/manual",
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": None,
            "frame_id": LEASE_FRAME_ID,
        },
    )
    assert response.status_code == 200
    assert response.json()["current"]["version"] == 5

    assert (
        client.post(
            "/api/yolo/calibration/confirm",
            json={"proposal_id": "proposal-abc-123"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/yolo/calibration/reject",
            json={"proposal_id": "proposal-abc-123"},
        ).status_code
        == 200
    )
    assert client.post("/api/yolo/auto-recalibrate", json={"enabled": True}).status_code == 200

    paths = [call["path"] for call in calls]
    assert paths == [
        "/calibration/propose/api",
        "/calibration/manual",
        "/calibration/confirm",
        "/calibration/reject",
        "/auto-recalibrate",
    ]
    assert calls[0]["payload"] == {"actor": "test-admin"}
    assert calls[1]["payload"] == {
        "bed_roi": BED,
        "person_roi": PERSON,
        "sofa_roi": None,
        "other_person_roi": None,
        "actor": "test-admin",
        "frame_id": LEASE_FRAME_ID,
    }
    assert calls[2]["payload"] == {
        "proposal_id": "proposal-abc-123",
        "actor": "test-admin",
    }
    assert calls[3]["payload"] == {
        "proposal_id": "proposal-abc-123",
        "actor": "test-admin",
    }
    assert calls[4]["payload"] == {"enabled": True}
    assert all(call["authorization"] == f"Bearer {FAKE_TOKEN}" for call in calls)

    for action in (
        "yolo.calibration.api",
        "yolo.calibration.manual",
        "yolo.calibration.confirm",
        "yolo.calibration.reject",
        "yolo.auto_recalibrate",
    ):
        row = newest(web, action)
        assert row["actor"] == "test-admin"
        assert row["target"] == "yolo"
        assert row["success"] == 1
    assert audit_detail(newest(web, "yolo.auto_recalibrate"))["enabled"] is True
    # No free-form ROI/image/token fields are persisted in audit details.
    for row in web.db.list_audit_logs(limit=200):
        assert FAKE_TOKEN not in (row["detail"] or "")


def test_confirm_and_reject_require_exact_proposal_id(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)

    def handler(*args, **kwargs):
        raise AssertionError("missing proposal_id must not be forwarded")

    install_fake(web, monkeypatch, handler)
    for path in (
        "/api/yolo/calibration/confirm",
        "/api/yolo/calibration/reject",
    ):
        assert client.post(path, json={}).status_code == 422
        assert client.post(path, json={"actor": "spoofed"}).status_code == 422
        assert client.post(path, json={"proposal_id": ""}).status_code == 422
    assert web.db.count_audit_logs(action="yolo.calibration.confirm") == 0
    assert web.db.count_audit_logs(action="yolo.calibration.reject") == 0


def test_yolo_manual_rejects_door_and_invalid_rois_without_forwarding(
    client, web, monkeypatch
):
    configure_yolo(web, monkeypatch)

    def handler(*args, **kwargs):
        raise AssertionError("invalid manual calibration must not be forwarded")

    install_fake(web, monkeypatch, handler)
    valid = {
        "bed_roi": BED,
        "person_roi": PERSON,
        "other_person_roi": None,
        "frame_id": LEASE_FRAME_ID,
    }
    bad_bodies = [
        {**valid, "door_roi": [0.0, 0.0, 1.0, 1.0]},
        {**valid, "bed_roi": [0.2, 0.2, 0.2, 0.8]},
        {**valid, "person_roi": [0.1, 0.2, 2.0, 0.8]},
        {**valid, "other_person_roi": [0.1, 0.2, 0.3]},
        {**valid, "bed_roi": [True, 0.0, 1.0, 1.0]},
        {"bed_roi": BED, "person_roi": PERSON, "actor": "spoofed-user", "frame_id": LEASE_FRAME_ID},
        {"bed_roi": BED, "frame_id": LEASE_FRAME_ID},
    ]
    for body in bad_bodies:
        response = client.post("/api/yolo/calibration/manual", json=body)
        assert response.status_code == 422, (body, response.text)
        assert FAKE_TOKEN not in response.text
    # Request-level ROI failures are audited as failed manual attempts.
    failures = [
        row
        for row in web.db.list_audit_logs(limit=200, action="yolo.calibration.manual")
        if row["success"] == 0
    ]
    assert failures


def test_yolo_preview_lease_header_must_be_safe_string(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    for invalid in ("42", "../x", "lease:abc/1"):
        def invalid_preview(*args, **kwargs):
            return (
                200,
                {
                    "content-type": "image/jpeg",
                    "x-yolo-frame-lease": "1",
                    "x-yolo-frame-id": invalid,
                },
                b"\xff\xd8\xff\xe0bad-frame",
            )

        install_fake(web, monkeypatch, invalid_preview)
        response = client.post("/api/yolo/preview/lease")
        assert response.status_code == 502
        assert "x-yolo-frame-id" not in response.headers


def test_yolo_manual_requires_frame_id_without_forwarding(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)

    def handler(*args, **kwargs):
        raise AssertionError("missing frame_id must not be forwarded")

    install_fake(web, monkeypatch, handler)
    body = {"bed_roi": BED, "person_roi": PERSON, "other_person_roi": None}
    response = client.post("/api/yolo/calibration/manual", json=body)
    assert response.status_code == 422
    assert FAKE_TOKEN not in response.text
    # Model-level missing frame_id is rejected before the route body; it is
    # still a 422 and no upstream request is made.  Frame IDs are opaque
    # strings; numbers, paths, control characters and empty values are invalid.
    for bad_id in (-1, 42, "", "../refs/x", "lease:abc/def", "lease:abc:1\n", "x" * 129, None):
        bad = dict(body, frame_id=bad_id)
        assert client.post("/api/yolo/calibration/manual", json=bad).status_code == 422


# ---- safe failure paths ---------------------------------------------------


def test_yolo_action_failures_are_safe_and_audited(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)

    def unreachable(*args, **kwargs):
        raise ConnectionRefusedError("refused")

    install_fake(web, monkeypatch, unreachable)
    response = client.post("/api/yolo/calibration/api", json={})
    assert response.status_code == 502
    assert response.json()["detail"] == "YOLO service is unreachable"
    assert FAKE_TOKEN not in response.text
    row = newest(web, "yolo.calibration.api")
    assert row["success"] == 0
    assert audit_detail(row)["error"] == "YOLO service is unreachable"

    # Upstream detail containing the service URL/token must be redacted.
    def leaky(*args, **kwargs):
        return json_response(
            422,
            {"detail": f"bad request to {FAKE_URL} with token {FAKE_TOKEN}"},
        )

    install_fake(web, monkeypatch, leaky)
    response = client.post(
        "/api/yolo/calibration/confirm",
        json={"proposal_id": "proposal-abc-123"},
    )
    assert response.status_code == 422
    assert FAKE_TOKEN not in response.text
    assert FAKE_URL not in response.text
    assert "[redacted]" in response.json()["detail"]
    assert "[yolo-service]" in response.json()["detail"]
    row = newest(web, "yolo.calibration.confirm")
    assert row["success"] == 0

    # A YOLO service bearer mismatch is a proxy failure, not a browser login.
    def rejected(*args, **kwargs):
        return json_response(401, {"detail": "invalid token"})

    install_fake(web, monkeypatch, rejected)
    response = client.post(
        "/api/yolo/calibration/reject",
        json={"proposal_id": "proposal-abc-123"},
    )
    assert response.status_code == 502
    assert response.json()["detail"] == "YOLO service rejected the proxy credentials"

    # A stale/changed proposal is passed through as 409 for the UI to refresh.
    def changed(*args, **kwargs):
        return json_response(
            409,
            {"detail": "pending calibration proposal changed; refresh and review"},
        )

    install_fake(web, monkeypatch, changed)
    response = client.post(
        "/api/yolo/calibration/confirm",
        json={"proposal_id": "stale-proposal-id"},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == (
        "pending calibration proposal changed; refresh and review"
    )
    assert newest(web, "yolo.calibration.confirm")["success"] == 0
