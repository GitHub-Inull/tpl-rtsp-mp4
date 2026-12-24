"""Real NAS ASGI -> real YOLO ASGI manual-calibration lease regression.

No sockets are opened: the NAS proxy's internal HTTP seam is replaced with a
transport that invokes the real YOLO service FastAPI app with a real Bearer
token.  The YOLO service's camera loop is a fake frame source; no real camera,
model or Vision API is used.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from _api_helpers import client, web  # noqa: F401
from test_yolo_api import TOKEN, build_api
from test_yolo_helpers import BED, OTHER, PERSON, FakeSource, make_frame

NAS_FAKE_TOKEN = "nas-to-yolo-test-token"


@pytest.fixture
def yolo_api(tmp_path, monkeypatch):
    monkeypatch.setenv("YOLO_SERVICE_TOKEN", TOKEN)
    api = build_api(tmp_path / "yolo", monkeypatch)
    # A fake source that keeps returning a sequence of distinct frames, so
    # we can advance collection while an already-displayed frame is leased.
    source = FakeSource([make_frame(1), make_frame(2), make_frame(3)])
    api.service._frame_source = source
    return api


@pytest.fixture
def yolo_api_with_vision(tmp_path, monkeypatch):
    import json
    from test_yolo_helpers import FakeCaptionClient, make_settings

    monkeypatch.setenv("YOLO_SERVICE_TOKEN", TOKEN)
    settings = make_settings(tmp_path / "yolo-vision")
    caption = FakeCaptionClient(
        json.dumps(
            {
                "bed_roi": BED,
                "person_roi": PERSON,
                "other_person_roi": OTHER,
                "confidence": 0.8,
            }
        )
    )
    api = build_api(tmp_path / "yolo-vision", monkeypatch, settings=settings, caption_client=caption)
    source = FakeSource([make_frame(1), make_frame(2), make_frame(3)])
    api.service._frame_source = source
    return api


def nas_to_yolo(web, monkeypatch, yolo_api, *, nas_token=NAS_FAKE_TOKEN):
    monkeypatch.setattr(
        web,
        "settings",
        replace(
            web.settings,
            yolo_service_url="http://yolo.internal:9000",
            yolo_service_token=NAS_FAKE_TOKEN,
        ),
    )
    calls = []

    def transport(method, path, *, headers, body, timeout):
        assert headers["Authorization"] == f"Bearer {NAS_FAKE_TOKEN}"
        calls.append((method, path))
        # Real YOLO ASGI call: the service verifies the internal Bearer token
        # itself, so this exercises the real auth and handler path.
        request_headers = {
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": headers.get("Content-Type", "application/json"),
        }
        response = yolo_api.client.request(
            method,
            path,
            headers=request_headers,
            content=body,
            timeout=timeout,
        )
        return (
            response.status_code,
            {key.lower(): value for key, value in response.headers.items()},
            response.content,
        )

    monkeypatch.setattr(web, "_yolo_http_request", transport)
    return calls


def test_manual_lease_keeps_the_displayed_frame_while_collection_advances(
    client, web, monkeypatch, yolo_api
):
    source = yolo_api.service._frame_source
    # First frame is collected and displayed.
    frame1 = source.frames.pop(0)
    yolo_api.service.process_frame(
        frame1, now=yolo_api.clock.monotonic(), wall=yolo_api.clock.wall()
    )
    calls = nas_to_yolo(web, monkeypatch, yolo_api)

    # Browser-level lease: GET /preview?variant=current&lease_seconds=30 via
    # the NAS proxy.  The returned frame id is the frame the operator sees.
    lease = client.post("/api/yolo/preview/lease")
    assert lease.status_code == 200, lease.text
    assert lease.headers["content-type"].startswith("image/jpeg")
    assert lease.headers["x-yolo-frame-lease"] == "1"
    assert "no-store" in lease.headers["cache-control"]
    frame_id = lease.headers["x-yolo-frame-id"]
    assert isinstance(frame_id, str) and frame_id.startswith("lease:")
    assert ("GET", "/preview?variant=current&lease_seconds=30") in calls

    # Collection continues with different frames after the lease.  The leased
    # earlier frame must still be the one used by manual save.
    yolo_api.clock.advance(0.2)
    yolo_api.service.process_frame(
        source.frames.pop(0), now=yolo_api.clock.monotonic(), wall=yolo_api.clock.wall()
    )
    yolo_api.clock.advance(0.2)
    yolo_api.service.process_frame(
        source.frames.pop(0), now=yolo_api.clock.monotonic(), wall=yolo_api.clock.wall()
    )
    latest = yolo_api.service.get_status()["latest_frame_id"]
    assert isinstance(latest, str)
    assert latest != frame_id

    response = client.post(
        "/api/yolo/calibration/manual",
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": OTHER,
            "frame_id": frame_id,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["current"]["person_roi"] == PERSON
    assert response.json()["current"]["bed_roi"] == BED
    # The saved current reference belongs to the leased frame, not latest.
    current = yolo_api.service.store.current
    assert current is not None
    assert current["person_roi"] == PERSON
    # The NAS session user was sent as actor (not spoofable from the body).
    assert current["confirmed_by"] == "test-admin"


def test_manual_lease_missing_or_expired_frame_id_is_rejected(
    client, web, monkeypatch, yolo_api
):
    source = yolo_api.service._frame_source
    yolo_api.service.process_frame(
        source.frames.pop(0), now=yolo_api.clock.monotonic(), wall=yolo_api.clock.wall()
    )
    calls = nas_to_yolo(web, monkeypatch, yolo_api)
    lease = client.post("/api/yolo/preview/lease")
    assert lease.status_code == 200, lease.text
    frame_id = lease.headers["x-yolo-frame-id"]
    assert isinstance(frame_id, str) and frame_id.startswith("lease:")

    # NAS model requires frame_id; a missing id never reaches YOLO.
    missing = client.post(
        "/api/yolo/calibration/manual",
        json={"bed_roi": BED, "person_roi": PERSON, "other_person_roi": None},
    )
    assert missing.status_code == 422
    assert ("POST", "/calibration/manual") not in calls

    # Expire the frame: YOLO returns 410 and the NAS forwards it.  The current
    # calibration remains unchanged and no fresh frame is substituted.
    yolo_api.clock.advance(61.0)
    expired = client.post(
        "/api/yolo/calibration/manual",
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": None,
            "frame_id": frame_id,
        },
    )
    assert expired.status_code in {409, 410}
    assert yolo_api.service.store.current is None
    audit_rows = web.db.list_audit_logs(limit=50, action="yolo.calibration.manual")
    assert audit_rows and audit_rows[0]["success"] == 0


def test_manual_lease_is_single_use_and_unknown_id_is_conflict(
    client, web, monkeypatch, yolo_api
):
    source = yolo_api.service._frame_source
    yolo_api.service.process_frame(
        source.frames.pop(0), now=yolo_api.clock.monotonic(), wall=yolo_api.clock.wall()
    )
    calls = nas_to_yolo(web, monkeypatch, yolo_api)
    lease = client.post("/api/yolo/preview/lease")
    frame_id = lease.headers["x-yolo-frame-id"]
    assert isinstance(frame_id, str) and frame_id.startswith("lease:")
    first = client.post(
        "/api/yolo/calibration/manual",
        json={"bed_roi": BED, "person_roi": PERSON, "other_person_roi": None, "frame_id": frame_id},
    )
    assert first.status_code == 200, first.text
    version = first.json()["current"]["version"]
    second = client.post(
        "/api/yolo/calibration/manual",
        json={"bed_roi": BED, "person_roi": PERSON, "other_person_roi": OTHER, "frame_id": frame_id},
    )
    assert second.status_code == 409
    assert yolo_api.service.store.current["version"] == version
    assert len([call for call in calls if call[1] == "/calibration/manual"]) == 2

    unknown = client.post(
        "/api/yolo/calibration/manual",
        json={"bed_roi": BED, "person_roi": PERSON, "other_person_roi": None, "frame_id": "lease:unknown:999:extra"},
    )
    assert unknown.status_code in {409, 422}


def test_pending_preview_uses_reference_and_wrong_proposal_is_conflict(
    client, web, monkeypatch, yolo_api_with_vision
):
    yolo_api = yolo_api_with_vision
    source = yolo_api.service._frame_source
    first = source.frames.pop(0)
    yolo_api.service.process_frame(
        first, now=yolo_api.clock.monotonic(), wall=yolo_api.clock.wall()
    )
    pending = yolo_api.service.propose_api("test-admin")
    proposal_id = pending["pending"]["proposal_id"]
    nas_to_yolo(web, monkeypatch, yolo_api)
    preview = client.get(
        "/api/yolo/preview",
        params={"variant": "pending", "proposal_id": proposal_id},
    )
    assert preview.status_code == 200
    assert preview.headers["content-type"].startswith("image/jpeg")
    wrong = client.get(
        "/api/yolo/preview",
        params={"variant": "pending", "proposal_id": "stale-id"},
    )
    assert wrong.status_code == 409
    confirmed = client.post(
        "/api/yolo/calibration/confirm", json={"proposal_id": proposal_id}
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["current"]["proposal_id"] == proposal_id


def test_restart_new_service_epoch_rejects_old_lease_and_accepts_new_lease(
    client, web, monkeypatch, tmp_path
):
    from test_yolo_api import TOKEN, build_api
    from test_yolo_helpers import FakeSource, make_frame

    monkeypatch.setenv("YOLO_SERVICE_TOKEN", TOKEN)
    first = build_api(tmp_path / "service-a", monkeypatch)
    source_a = FakeSource([make_frame(11), make_frame(12)])
    first.service._frame_source = source_a
    first.service.process_frame(
        source_a.frames.pop(0),
        now=first.clock.monotonic(),
        wall=first.clock.wall(),
    )
    nas_to_yolo(web, monkeypatch, first)
    old_lease = client.post("/api/yolo/preview/lease")
    assert old_lease.status_code == 200, old_lease.text
    old_id = old_lease.headers["x-yolo-frame-id"]
    old_epoch = first.service.get_status()["lease_epoch"]

    # A restarted YOLO service has a new random epoch; an old browser lease ID
    # from the previous process must be rejected, even if its sequence is 1.
    restarted = build_api(tmp_path / "service-b", monkeypatch)
    source_b = FakeSource([make_frame(21)])
    restarted.service._frame_source = source_b
    restarted.service.process_frame(
        source_b.frames.pop(0),
        now=restarted.clock.monotonic(),
        wall=restarted.clock.wall(),
    )
    new_epoch = restarted.service.get_status()["lease_epoch"]
    assert new_epoch != old_epoch
    nas_to_yolo(web, monkeypatch, restarted)
    stale = client.post(
        "/api/yolo/calibration/manual",
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": None,
            "frame_id": old_id,
        },
    )
    assert stale.status_code == 409
    assert restarted.service.store.current is None

    fresh_lease = client.post("/api/yolo/preview/lease")
    assert fresh_lease.status_code == 200, fresh_lease.text
    fresh_id = fresh_lease.headers["x-yolo-frame-id"]
    assert fresh_id != old_id
    assert fresh_id.startswith(f"lease:{new_epoch}:")
    applied = client.post(
        "/api/yolo/calibration/manual",
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": None,
            "frame_id": fresh_id,
        },
    )
    assert applied.status_code == 200, applied.text
    assert restarted.service.store.current is not None


def test_preview_polling_never_returns_a_lease_from_a_normal_request(
    client, web, monkeypatch, yolo_api
):
    source = yolo_api.service._frame_source
    yolo_api.service.process_frame(
        source.frames.pop(0), now=yolo_api.clock.monotonic(), wall=yolo_api.clock.wall()
    )
    calls = nas_to_yolo(web, monkeypatch, yolo_api)
    for _ in range(3):
        response = client.get("/api/yolo/preview", params={"variant": "current"})
        assert response.status_code == 200
        assert "x-yolo-frame-lease" not in response.headers
    assert all(path == "/preview?variant=current" for _, path in calls)
    memset = yolo_api.service.get_status()
    assert memset["latest_frame_id"] is not None


def test_lease_is_rejected_after_stream_gap_until_new_capture_generation(
    client, web, monkeypatch, yolo_api
):
    source = yolo_api.service._frame_source
    yolo_api.service.process_frame(
        source.frames.pop(0), now=yolo_api.clock.monotonic(), wall=yolo_api.clock.wall()
    )
    nas_to_yolo(web, monkeypatch, yolo_api)
    first = client.post("/api/yolo/preview/lease")
    assert first.status_code == 200, first.text
    old_frame_id = first.headers["x-yolo-frame-id"]
    assert isinstance(old_frame_id, str)
    old_generation = yolo_api.service.get_status()["stream_generation"]

    # Simulate camera loss: gap invalidates leases and rejects re-leasing the
    # cached frame; a normal preview remains available but carries stale.
    yolo_api.clock.advance(31.0)
    yolo_api.service.process_frame_gap()
    gap = client.post("/api/yolo/preview/lease")
    assert gap.status_code == 409, gap.text
    stale = client.get("/api/yolo/preview", params={"variant": "current"})
    assert stale.status_code == 200
    assert stale.headers.get("x-yolo-frame-stale") == "1"
    assert yolo_api.service.get_status()["camera_connected"] is False
    assert yolo_api.service.get_status()["stream_generation"] > old_generation
    # Old pre-gap lease cannot be applied after the gap.
    old_apply = client.post(
        "/api/yolo/calibration/manual",
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": None,
            "frame_id": old_frame_id,
        },
    )
    assert old_apply.status_code == 409
    assert yolo_api.service.store.current is None

    # The first fresh frame from the new generation restores leasing.
    yolo_api.service.process_frame(
        source.frames.pop(0), now=yolo_api.clock.monotonic(), wall=yolo_api.clock.wall()
    )
    restored = client.post("/api/yolo/preview/lease")
    assert restored.status_code == 200, restored.text
    new_frame_id = restored.headers["x-yolo-frame-id"]
    assert isinstance(new_frame_id, str)
    assert new_frame_id != old_frame_id
    applied = client.post(
        "/api/yolo/calibration/manual",
        json={
            "bed_roi": BED,
            "person_roi": PERSON,
            "other_person_roi": None,
            "frame_id": new_frame_id,
        },
    )
    assert applied.status_code == 200, applied.text
    assert yolo_api.service.store.current is not None


def test_lease_stale_header_maps_to_409_without_creating_a_lease(
    client, web, monkeypatch
):
    from test_yolo_web_proxy import FAKE_TOKEN, configure_yolo, install_fake

    configure_yolo(web, monkeypatch)
    jpeg = b"\xff\xd8\xff\xe0stale-jpeg"

    def handler(method, path, headers, body, timeout):
        assert path == "/preview?variant=current&lease_seconds=30"
        return (
            200,
            {
                "content-type": "image/jpeg",
                "x-yolo-frame-id": "lease:stale0000000000:5",
                "x-yolo-frame-stale": "1",
            },
            jpeg,
        )

    install_fake(web, monkeypatch, handler)
    response = client.post("/api/yolo/preview/lease")
    assert response.status_code == 409
    assert response.headers.get("x-yolo-frame-lease") is None
    assert "stale" in response.json()["detail"]


def test_normal_stale_preview_forwards_stale_header_without_lease(
    client, web, monkeypatch
):
    from test_yolo_web_proxy import configure_yolo, install_fake

    configure_yolo(web, monkeypatch)
    jpeg = b"\xff\xd8\xff\xe0stale-jpeg"

    def handler(method, path, headers, body, timeout):
        return (
            200,
            {
                "content-type": "image/jpeg",
                "x-yolo-frame-id": "lease:stale0000000000:5",
                "x-yolo-frame-stale": "1",
            },
            jpeg,
        )

    install_fake(web, monkeypatch, handler)
    response = client.get("/api/yolo/preview", params={"variant": "current"})
    assert response.status_code == 200
    assert response.headers.get("x-yolo-frame-stale") == "1"
    assert response.headers.get("x-yolo-frame-lease") is None
