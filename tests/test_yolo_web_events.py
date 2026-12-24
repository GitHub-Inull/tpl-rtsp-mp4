"""Event caption editing and recaption through the YOLO proxy (fake service)."""
import base64
import json
import threading
from dataclasses import replace

from fastapi.testclient import TestClient

from _api_helpers import CSRF_HEADERS, anon_client, client, raw_client, web

FAKE_SECRET = "test-only-yolo-token-events"
CLIP_BYTES = b"fake-mp4-event-clip-contents-for-tests"
THUMB_B64 = base64.b64encode(b"\xff\xd8\xff\xe0fake-event-thumbnail").decode("ascii")


def configure_yolo(web, monkeypatch):
    monkeypatch.setattr(
        web,
        "settings",
        replace(
            web.settings,
            yolo_service_url="http://yolo.internal:9000",
            yolo_service_token=FAKE_SECRET,
        ),
    )


def json_response(status, payload):
    return status, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8")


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


def ingest(client, external_id="evt-1", caption="旧描述", caption_json=None):
    payload = {
        "start": 1735689600100,
        "end": 1735689600800,
        "external_id": external_id,
        "caption": caption,
        "thumbnail_base64": THUMB_B64,
    }
    if caption_json is not None:
        payload["caption_json"] = caption_json
    response = client.post("/api/events", json=payload)
    assert response.status_code == 200, response.text
    return response.json()["event"]


def make_ready_clip(web, event_id, content=CLIP_BYTES):
    clips = web.settings.event_dir / "clips"
    clips.mkdir(parents=True, exist_ok=True)
    path = clips / f"{event_id}.mp4"
    path.write_bytes(content)
    web.db.update_event(event_id, {"clip_path": str(path), "clip_status": "ready"})
    return path


def newest(web, action):
    rows = web.db.list_audit_logs(limit=200, action=action)
    assert rows, f"missing audit action {action}"
    return rows[0]


def audit_detail(row):
    return json.loads(row["detail"]) if row["detail"] else {}


# ---- manual caption edit --------------------------------------------------


def test_caption_edit_updates_only_caption_and_audits(client, web):
    event = ingest(client, caption="旧描述")
    before = web.db.get_event(event["id"])
    response = client.post(
        f"/api/events/{event['id']}/caption",
        json={"caption": "操作员手动修改的描述"},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["event"]["caption"] == "操作员手动修改的描述"
    after = web.db.get_event(event["id"])
    assert after["caption"] == "操作员手动修改的描述"
    assert after["caption_json"] == before["caption_json"]
    assert before["caption_source"] == "external"
    assert after["caption_source"] == "manual"
    assert after["caption_version"] == before["caption_version"] + 1
    assert data["event"]["caption_source"] == "manual"
    assert data["event"]["caption_version"] == after["caption_version"]
    # Times, clip and thumbnail state are untouched.
    for key in (
        "detection_start_ms",
        "detection_end_ms",
        "clip_start_ms",
        "clip_end_ms",
        "clip_path",
        "clip_status",
        "thumbnail_path",
        "thumbnail_status",
        "revision",
    ):
        assert after[key] == before[key], key
    row = newest(web, "event.caption")
    assert row["actor"] == "test-admin"
    assert row["target"] == event["id"]
    assert row["success"] == 1
    detail = audit_detail(row)
    assert "操作员手动修改的描述" not in (row["detail"] or "")
    assert detail["caption_length"] == len("操作员手动修改的描述")


def test_caption_edit_can_update_caption_json_and_clear(client, web):
    event = ingest(client, caption="旧描述")
    response = client.post(
        f"/api/events/{event['id']}/caption",
        json={
            "caption": "带结构化描述",
            "caption_json": {"summary": "结构化", "actions": ["起身"]},
        },
    )
    assert response.status_code == 200
    row = web.db.get_event(event["id"])
    assert row["caption"] == "带结构化描述"
    assert json.loads(row["caption_json"]) == {"summary": "结构化", "actions": ["起身"]}

    # An empty caption is allowed and clears only the text.
    response = client.post(
        f"/api/events/{event['id']}/caption",
        json={"caption": ""},
    )
    assert response.status_code == 200
    row = web.db.get_event(event["id"])
    assert row["caption"] is None
    assert json.loads(row["caption_json"]) == {"summary": "结构化", "actions": ["起身"]}


def test_caption_edit_validation_and_missing_event(client, web):
    event = ingest(client)
    before = web.db.get_event(event["id"])
    for body in (
        {},  # caption is required
        {"caption": "x", "start": "2026-01-01T00:00:00Z"},  # unknown field
        {"caption": "x" * 4001},
        {"caption": "x", "caption_json": {"blob": "y" * 40000}},
    ):
        response = client.post(f"/api/events/{event['id']}/caption", json=body)
        assert response.status_code == 422, (body, response.text)
    assert web.db.get_event(event["id"])["caption"] == before["caption"]

    missing = client.post("/api/events/does-not-exist/caption", json={"caption": "x"})
    assert missing.status_code == 404
    row = newest(web, "event.caption")
    assert row["success"] == 0
    assert audit_detail(row)["reason"] == "not_found"


# ---- recaption ------------------------------------------------------------


def test_recaption_whole_clip_success_updates_caption_and_audits(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    event = ingest(
        client,
        caption="旧描述",
        caption_json={"summary": "旧的结构化描述"},
    )
    clip_path = make_ready_clip(web, event["id"])
    before = web.db.get_event(event["id"])

    def handler(method, path, headers, body, timeout):
        assert method == "POST" and path == "/caption/clip"
        assert headers["Authorization"] == f"Bearer {FAKE_SECRET}"
        assert headers["Content-Type"].startswith("multipart/form-data; boundary=")
        assert b'name="file"; filename="event-clip.mp4"' in body
        assert b"Content-Type: video/mp4" in body
        assert CLIP_BYTES in body
        assert b'name="start_ms"' not in body and b'name="end_ms"' not in body
        return json_response(200, {"caption": "重新转述后的描述", "frames": 2})

    fake = install_fake(web, monkeypatch, handler)
    response = client.post(f"/api/events/{event['id']}/recaption", json={})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["frames"] == 2
    assert data["event"]["caption"] == "重新转述后的描述"
    assert "event clip" not in response.text.lower()
    assert str(clip_path) not in response.text
    assert str(web.settings.event_dir) not in response.text

    after = web.db.get_event(event["id"])
    assert after["caption"] == "重新转述后的描述"
    # The YOLO service returns only caption/frames, so the old structured
    # caption must be cleared rather than left attached to a new description.
    assert before["caption_json"] is not None
    assert after["caption_json"] is None
    assert after["caption_source"] == "recaption"
    assert after["caption_version"] == before["caption_version"] + 1
    assert data["event"]["caption_source"] == "recaption"
    for key in (
        "detection_start_ms",
        "detection_end_ms",
        "clip_start_ms",
        "clip_end_ms",
        "clip_path",
        "clip_status",
        "thumbnail_path",
        "thumbnail_status",
        "revision",
    ):
        assert after[key] == before[key], key
    assert len(fake.requests) == 1
    row = newest(web, "event.recaption")
    assert row["actor"] == "test-admin"
    assert row["target"] == event["id"]
    assert row["success"] == 1
    detail = audit_detail(row)
    assert detail["frames"] == 2
    assert "重新转述后的描述" not in (row["detail"] or "")
    assert str(clip_path) not in (row["detail"] or "")
    assert FAKE_SECRET not in (row["detail"] or "")


def test_recaption_accepts_structured_caption_from_service(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    event = ingest(client, caption="旧描述", caption_json={"old": True})
    make_ready_clip(web, event["id"])

    def handler(method, path, headers, body, timeout):
        return json_response(
            200,
            {
                "caption": "新的结构化描述",
                "frames": 1,
                "caption_json": {"summary": "新结构", "actions": ["起身"]},
            },
        )

    install_fake(web, monkeypatch, handler)
    response = client.post(f"/api/events/{event['id']}/recaption", json={})
    assert response.status_code == 200, response.text
    row = web.db.get_event(event["id"])
    assert row["caption"] == "新的结构化描述"
    assert json.loads(row["caption_json"]) == {
        "summary": "新结构",
        "actions": ["起身"],
    }
    detail = audit_detail(newest(web, "event.recaption"))
    assert detail["caption_json_supplied"] is True


def test_recaption_forwards_optional_clip_range(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    event = ingest(client, caption="旧描述")
    make_ready_clip(web, event["id"])

    def handler(method, path, headers, body, timeout):
        assert path == "/caption/clip"
        assert b'name="start_ms"\r\n\r\n1000\r\n' in body
        assert b'name="end_ms"\r\n\r\n2500\r\n' in body
        return json_response(200, {"caption": "片段内重新转述", "frames": 1})

    install_fake(web, monkeypatch, handler)
    response = client.post(
        f"/api/events/{event['id']}/recaption",
        json={"start_ms": 1000, "end_ms": 2500},
    )
    assert response.status_code == 200
    assert web.db.get_event(event["id"])["caption"] == "片段内重新转述"


def test_recaption_forwards_one_sided_range(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    event = ingest(client, caption="旧描述")
    make_ready_clip(web, event["id"])
    bodies = []

    def handler(method, path, headers, body, timeout):
        bodies.append(body)
        return json_response(200, {"caption": "单侧范围转述", "frames": 1})

    install_fake(web, monkeypatch, handler)
    response = client.post(
        f"/api/events/{event['id']}/recaption", json={"start_ms": 500}
    )
    assert response.status_code == 200
    assert b'name="start_ms"\r\n\r\n500\r\n' in bodies[0]
    assert b'name="end_ms"' not in bodies[0]

    response = client.post(
        f"/api/events/{event['id']}/recaption", json={"end_ms": 1200}
    )
    assert response.status_code == 200
    assert b'name="end_ms"\r\n\r\n1200\r\n' in bodies[1]
    assert b'name="start_ms"' not in bodies[1]


def test_recaption_rejects_invalid_ranges_without_calling_yolo(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    event = ingest(client)
    make_ready_clip(web, event["id"])

    def handler(*args, **kwargs):
        raise AssertionError("invalid range must not be forwarded")

    install_fake(web, monkeypatch, handler)
    for body in (
        {"start_ms": -1},
        {"end_ms": -1},
        {"end_ms": 0},
        {"start_ms": 2000, "end_ms": 2000},
        {"start_ms": 10_000_000_000},
    ):
        response = client.post(f"/api/events/{event['id']}/recaption", json=body)
        assert response.status_code == 422, (body, response.text)
    assert web.db.get_event(event["id"])["caption"] == "旧描述"


def test_recaption_requires_ready_clip(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    event = ingest(client)
    response = client.post(f"/api/events/{event['id']}/recaption", json={})
    assert response.status_code == 409
    assert response.json()["detail"] == "event clip is not ready"
    row = newest(web, "event.recaption")
    assert row["success"] == 0
    assert audit_detail(row)["reason"] == "clip_not_ready"

    # Ready status but a missing file is still treated as not ready.
    web.db.update_event(
        event["id"],
        {
            "clip_path": str(web.settings.event_dir / "clips" / "missing.mp4"),
            "clip_status": "ready",
        },
    )
    response = client.post(f"/api/events/{event['id']}/recaption", json={})
    assert response.status_code == 409
    assert web.db.get_event(event["id"])["caption"] == "旧描述"


def test_recaption_rejects_clip_path_outside_event_directory(client, web, monkeypatch, tmp_path):
    configure_yolo(web, monkeypatch)
    event = ingest(client)

    def handler(*args, **kwargs):
        raise AssertionError("path outside EVENT_DIR must not be uploaded")

    install_fake(web, monkeypatch, handler)
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(CLIP_BYTES)
    web.db.update_event(
        event["id"], {"clip_path": str(outside), "clip_status": "ready"}
    )
    response = client.post(f"/api/events/{event['id']}/recaption", json={})
    assert response.status_code == 409
    assert web.db.get_event(event["id"])["caption"] == "旧描述"
    row = newest(web, "event.recaption")
    assert row["success"] == 0


def test_recaption_caption_api_missing_keeps_old_caption(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    event = ingest(client)
    make_ready_clip(web, event["id"])

    def handler(method, path, headers, body, timeout):
        return json_response(503, {"detail": "caption API is not configured"})

    install_fake(web, monkeypatch, handler)
    response = client.post(f"/api/events/{event['id']}/recaption", json={})
    assert response.status_code == 503
    assert response.json()["detail"] == "caption API is not configured"
    row = web.db.get_event(event["id"])
    assert row["caption"] == "旧描述"
    assert row["caption_source"] == "external"
    assert row["caption_version"] == 1
    row = newest(web, "event.recaption")
    assert row["success"] == 0
    assert audit_detail(row)["upstream_status"] == 503


def test_recaption_yolo_failure_keeps_old_caption(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    event = ingest(client)
    make_ready_clip(web, event["id"])

    def handler(*args, **kwargs):
        raise TimeoutError("caption API timed out")

    install_fake(web, monkeypatch, handler)
    response = client.post(f"/api/events/{event['id']}/recaption", json={})
    assert response.status_code == 502
    assert response.json()["detail"] == "YOLO service is unreachable"
    assert web.db.get_event(event["id"])["caption"] == "旧描述"
    assert newest(web, "event.recaption")["success"] == 0


def test_recaption_unconfigured_still_allows_manual_caption(client, web, monkeypatch):
    event = ingest(client)
    make_ready_clip(web, event["id"])

    def forbidden(*args, **kwargs):
        raise AssertionError("unconfigured YOLO must not be contacted")

    monkeypatch.setattr(web, "_yolo_http_request", forbidden)
    response = client.post(f"/api/events/{event['id']}/recaption", json={})
    assert response.status_code == 503
    assert response.json()["detail"] == "YOLO service is not configured"
    assert web.db.get_event(event["id"])["caption"] == "旧描述"

    edited = client.post(
        f"/api/events/{event['id']}/caption", json={"caption": "仍可手动编辑"}
    )
    assert edited.status_code == 200
    assert web.db.get_event(event["id"])["caption"] == "仍可手动编辑"


def test_recaption_missing_event(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    response = client.post("/api/events/does-not-exist/recaption", json={})
    assert response.status_code == 404
    row = newest(web, "event.recaption")
    assert row["success"] == 0
    assert audit_detail(row)["reason"] == "not_found"


def test_recaption_conflicts_when_event_times_change_during_yolo_call(
    client, web, monkeypatch
):
    configure_yolo(web, monkeypatch)
    event = ingest(client, caption="旧描述")
    make_ready_clip(web, event["id"])
    started = threading.Event()
    release = threading.Event()

    def handler(method, path, headers, body, timeout):
        started.set()
        assert release.wait(10), "test did not release the fake YOLO call"
        return json_response(200, {"caption": "旧 clip 的新描述", "frames": 1})

    install_fake(web, monkeypatch, handler)
    result = {}

    def run_recaption():
        result["response"] = client.post(
            f"/api/events/{event['id']}/recaption", json={}
        )

    thread = threading.Thread(target=run_recaption, daemon=True)
    thread.start()
    try:
        assert started.wait(10)
        changed = client.post(
            "/api/events",
            json={
                "start": 1735689601000,
                "end": 1735689603000,
                "external_id": "evt-1",
            },
        )
        assert changed.status_code == 200, changed.text
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    response = result["response"]
    assert response.status_code == 409
    assert "refresh and review" in response.json()["detail"]
    after = web.db.get_event(event["id"])
    assert after["caption"] == "旧描述"
    assert after["caption_source"] == "external"
    assert after["caption_version"] == 1
    assert after["revision"] == 2
    assert after["clip_status"] == "pending"
    row = newest(web, "event.recaption")
    assert row["success"] == 0
    assert audit_detail(row)["reason"] == "conflict"


def test_recaption_conflicts_with_another_session_caption_edit(client, web, monkeypatch):
    configure_yolo(web, monkeypatch)
    event = ingest(client, caption="旧描述")
    make_ready_clip(web, event["id"])

    created = client.post(
        "/api/users",
        json={"username": "second-operator", "password": "second-password-123"},
    )
    assert created.status_code == 201, created.text
    second = TestClient(web.app)
    second.headers.update(CSRF_HEADERS)
    login = second.post(
        "/api/login",
        json={"username": "second-operator", "password": "second-password-123"},
    )
    assert login.status_code == 200, login.text

    started = threading.Event()
    release = threading.Event()

    def handler(method, path, headers, body, timeout):
        started.set()
        assert release.wait(10), "test did not release the fake YOLO call"
        return json_response(200, {"caption": "另一会话期间的旧 clip 描述", "frames": 1})

    install_fake(web, monkeypatch, handler)
    result = {}

    def run_recaption():
        result["response"] = client.post(
            f"/api/events/{event['id']}/recaption", json={}
        )

    thread = threading.Thread(target=run_recaption, daemon=True)
    thread.start()
    try:
        assert started.wait(10)
        edited = second.post(
            f"/api/events/{event['id']}/caption",
            json={"caption": "另一会话人工描述"},
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["event"]["caption_source"] == "manual"
    finally:
        release.set()
        thread.join(10)
        second.close()
    assert not thread.is_alive()
    response = result["response"]
    assert response.status_code == 409
    assert "refresh and review" in response.json()["detail"]
    after = web.db.get_event(event["id"])
    assert after["caption"] == "另一会话人工描述"
    assert after["caption_source"] == "manual"
    assert after["caption_version"] == 2
    assert after["revision"] == 1
    assert after["clip_status"] == "ready"
    caption_audit = newest(web, "event.caption")
    assert caption_audit["actor"] == "second-operator"
    recaption_audit = newest(web, "event.recaption")
    assert recaption_audit["success"] == 0
    assert audit_detail(recaption_audit)["reason"] == "conflict"


# ---- session / CSRF for the event caption routes --------------------------


def test_caption_routes_require_session_and_csrf(client, web, raw_client, anon_client):
    event = ingest(client)
    for suffix in ("caption", "recaption"):
        path = f"/api/events/{event['id']}/{suffix}"
        assert raw_client.post(path, json={}).status_code == 403
        assert anon_client.post(path, json={}).status_code == 401

    missing_csrf = TestClient(web.app)
    missing_csrf.cookies.update(client.cookies)
    try:
        for suffix in ("caption", "recaption"):
            response = missing_csrf.post(
                f"/api/events/{event['id']}/{suffix}", json={"caption": "x"}
            )
            assert response.status_code == 403
    finally:
        missing_csrf.close()
