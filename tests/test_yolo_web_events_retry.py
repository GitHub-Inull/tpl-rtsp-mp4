"""Event protocol and retry semantics against the real NAS handler + SQLite.

These tests serialize an event with the real YOLO service helper and POST it to
the real NAS ingestion endpoint.  Only the camera/vision/network services are
fakes; no real YOLO, API, or camera is contacted.
"""
import base64
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient

from _api_helpers import CSRF_HEADERS, client, web

TINY_JPEG = b"\xff\xd8\xff\xe0fake-yolo-peak-frame"
TINY_JPEG_B64 = base64.b64encode(TINY_JPEG).decode("ascii")
WINDOW = {
    "start": 1735689600100,
    "end": 1735689600800,
    "external_id": "yolo-retry-1",
    "camera_id": "camera1",
}


def newest(web, action):
    rows = web.db.list_audit_logs(limit=200, action=action)
    assert rows, f"missing audit action {action}"
    return rows[0]


def audit_detail(row):
    return json.loads(row["detail"]) if row["detail"] else {}


def yolo_payload(*, event_types=None, caption="自动转述 v1", external_id="yolo-retry-1"):
    from tools.yolo_monitor.service import MonitorService, _EventEmission

    fake_service = SimpleNamespace(
        settings=SimpleNamespace(
            event_camera_id="camera1",
            vision=SimpleNamespace(model="vision-test"),
        )
    )
    start = datetime(2026, 1, 1, 0, 0, 0, 100000, tzinfo=timezone.utc)
    emission = _EventEmission(
        external_id=external_id,
        start_wall=start,
        end_wall=start + timedelta(milliseconds=600),
        types=list(event_types or ["bed_motion", "other_person"]),
        person_count=2,
        confidence=0.91,
        peak_jpeg=TINY_JPEG,
    )
    payload = MonitorService._build_event_payload(
        fake_service, emission, caption=caption
    )
    assert payload["camera_id"] == "camera1"
    assert payload["event_types"] == list(event_types or ["bed_motion", "other_person"])
    return payload


def test_event_types_are_validated_persisted_and_readable(client, web):
    old_sender = client.post(
        "/api/events",
        json={
            **WINDOW,
            "external_id": "old-sender-1",
            "caption": "旧发送端",
        },
    )
    assert old_sender.status_code == 200, old_sender.text
    assert old_sender.json()["event"]["event_types"] is None

    new_sender = client.post(
        "/api/events",
        json={
            **WINDOW,
            "external_id": "new-sender-1",
            "caption": "合并类型",
            "event_types": ["other_person", "bed_motion"],
        },
    )
    assert new_sender.status_code == 200, new_sender.text
    event = new_sender.json()["event"]
    assert event["event_types"] == ["other_person", "bed_motion"]
    row = web.db.get_event(event["id"])
    assert json.loads(row["event_types"]) == ["other_person", "bed_motion"]
    assert json.loads(row["raw_json"])["event_types"] == ["other_person", "bed_motion"]
    assert client.get(f"/api/events/{event['id']}").json()["event_types"] == [
        "other_person",
        "bed_motion",
    ]
    assert any(
        item["id"] == event["id"] and item["event_types"] == ["other_person", "bed_motion"]
        for item in client.get("/api/events").json()["items"]
    )

    invalid = client.post(
        "/api/events",
        json={
            **WINDOW,
            "external_id": "bad-type-1",
            "event_types": ["door_roi"],
        },
    )
    assert invalid.status_code == 422
    bad_row = web.db.find_event_by_external("camera1", "bad-type-1")
    assert bad_row is None


def test_real_yolo_payload_retry_after_manual_edit_is_idempotent(client, web):
    payload = yolo_payload()
    first = client.post("/api/events", json=payload)
    assert first.status_code == 200, first.text
    event_id = first.json()["event"]["id"]
    assert first.json()["event"]["event_types"] == ["bed_motion", "other_person"]
    before = web.db.get_event(event_id)
    assert before["caption"] == "自动转述 v1"
    assert before["caption_source"] == "external"
    assert before["caption_version"] == 1
    assert before["thumbnail_path"]
    thumbnail_path = before["thumbnail_path"]
    before_ingest_audits = web.db.count_audit_logs(action="event.ingest")

    edited = client.post(
        f"/api/events/{event_id}/caption",
        json={"caption": "人工编辑后的描述"},
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["event"]["caption_source"] == "manual"
    assert edited.json()["event"]["caption_version"] == 2

    # The device retries the original payload (old caption/base64 thumbnail).
    retry = client.post("/api/events", json=payload)
    assert retry.status_code == 200, retry.text
    assert retry.json()["created"] is False
    after = web.db.get_event(event_id)
    assert after["caption"] == "人工编辑后的描述"
    assert after["caption_source"] == "manual"
    assert after["caption_version"] == 2
    assert after["caption_json"] == before["caption_json"]
    assert after["thumbnail_path"] == thumbnail_path
    # No-op retry does not create an audit row or a new thumbnail file.
    assert web.db.count_audit_logs(action="event.ingest") == before_ingest_audits
    thumb_dir = web.settings.event_dir / "thumbnails"
    assert len(list(thumb_dir.glob("*"))) == 1

    # A changed external caption still cannot overwrite the human description,
    # but external metadata can continue to update.
    changed = dict(payload, caption="旧发送端更晚的自动描述", model="new-model")
    retry2 = client.post("/api/events", json=changed)
    assert retry2.status_code == 200
    after2 = web.db.get_event(event_id)
    assert after2["caption"] == "人工编辑后的描述"
    assert after2["caption_source"] == "manual"
    assert after2["caption_version"] == 2
    assert after2["model"] == "new-model"
    # No-op exact retry did not create an audit row; the changed external
    # metadata above is a real change and may audit, but the caption remains
    # human-owned.


def test_oversized_event_thumbnail_is_dropped_without_failing_event(
    client, web, monkeypatch
):
    assert web._MAX_THUMBNAIL_BYTES == 2 * 1024 * 1024
    monkeypatch.setattr(web, "_MAX_THUMBNAIL_BYTES", 8)
    response = client.post(
        "/api/events",
        json={
            **WINDOW,
            "external_id": "oversized-thumb-1",
            "caption": "缩略图过大仍应入库",
            "thumbnail_base64": TINY_JPEG_B64,
        },
    )
    assert response.status_code == 200, response.text
    event = response.json()["event"]
    assert event["caption"] == "缩略图过大仍应入库"
    assert event["has_thumbnail"] is False
    row = web.db.get_event(event["id"])
    assert row["thumbnail_path"] is None
    assert client.get(f"/api/events/{event['id']}").status_code == 200
    assert newest(web, "event.ingest")["success"] == 1


def test_concurrent_identical_ingest_writes_one_thumbnail_and_one_audit(
    client, web, monkeypatch
):
    payload = yolo_payload(
        event_types=["other_person"],
        caption="并发自动描述",
        external_id="yolo-concurrent-1",
    )
    sessions = [TestClient(web.app), TestClient(web.app)]

    # Two true ASGI requests enter at the same instant.  The barrier is placed
    # before the request is sent, so both overlap at the handler boundary and
    # the per-event lock (not SQLite row uniqueness alone) protects side
    # effects.
    start = threading.Barrier(2, timeout=10)

    def submit_synchronized(session):
        start.wait()
        return session.post("/api/events", json=payload)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(submit_synchronized, sessions))
    finally:
        for session in sessions:
            session.close()
    assert [response.status_code for response in responses] == [200, 200]
    bodies = [response.json() for response in responses]
    assert sorted(body["created"] for body in bodies) == [False, True]
    event_ids = {body["event"]["id"] for body in bodies}
    assert len(event_ids) == 1
    assert web.db.count_events() == 1
    thumb_dir = web.settings.event_dir / "thumbnails"
    assert len(list(thumb_dir.glob("*"))) == 1
    assert web.db.count_audit_logs(action="event.ingest") == 1
    row = web.db.get_event(event_ids.pop())
    assert row["thumbnail_path"]
    assert row["caption"] == "并发自动描述"
    assert json.loads(row["event_types"]) == ["other_person"]

    # A subsequently different payload for the same event still updates
    # caption (still external) and writes exactly one more audit row.
    changed = dict(payload, caption="更新后的自动描述", model="model-v2")
    response = client.post("/api/events", json=changed)
    assert response.status_code == 200
    assert response.json()["created"] is False
    assert web.db.get_event(row["id"])["caption"] == "更新后的自动描述"
    assert web.db.count_audit_logs(action="event.ingest") == 2


def test_camera_id_mismatch_is_rejected_not_remapped(client, web):
    response = client.post(
        "/api/events",
        json={
            **WINDOW,
            "external_id": "wrong-camera-1",
            "camera_id": "camera2",
        },
    )
    assert response.status_code == 400
    assert "camera camera1" in response.json()["detail"]
    assert web.db.find_event_by_external("camera2", "wrong-camera-1") is None
    assert web.db.find_event_by_external("camera1", "wrong-camera-1") is None
