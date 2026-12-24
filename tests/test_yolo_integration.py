"""Offline cross-component test: real YOLO payload -> real NAS ASGI + temp DB."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from _api_helpers import web  # noqa: F401 - pytest fixture
from test_yolo_helpers import (
    BED,
    OTHER,
    PERSON,
    FakeCaptionClient,
    FakeDetector,
    detection,
    lease_current,
    make_frame,
    make_service,
    make_settings,
)
from tools.yolo_monitor.nas import NasEventClient

NAS_TOKEN = "nas-test-token"
EVENT_SETTINGS = {
    "bed_motion_confirm_frames": 1,
    "other_person_confirm_frames": 1,
    "end_grace_seconds": 1.0,
    "cooldown_seconds": 0.0,
}


class AsgiTransport:
    """Route a real NasEventClient request through the real NAS ASGI app."""

    def __init__(self, session):
        self.session = session
        self.requests: list[dict] = []
        self.responses = []

    def __call__(self, request, timeout, max_bytes):
        del timeout, max_bytes
        self.requests.append(json.loads(request.data.decode("utf-8")))
        headers = {
            key: value
            for key, value in request.header_items()
            if key.lower() != "host"
        }
        self.session.headers.update(headers)
        response = self.session.post("/api/events", content=request.data)
        self.responses.append(response)
        return response.status_code, dict(response.headers), response.content


@pytest.mark.parametrize(
    "web",
    [
        {
            "CAMERA_ID": "camera1",
            "API_TOKEN": NAS_TOKEN,
            "EVENT_CLIP_ENABLED": "false",
        }
    ],
    indirect=True,
)
def test_real_yolo_payloads_are_accepted_by_real_nas_with_short_events(web, tmp_path):
    nas_session = TestClient(web.app, raise_server_exceptions=False)
    transport = AsgiTransport(nas_session)
    nas_client = NasEventClient(
        "http://nas.local",
        NAS_TOKEN,
        transport=transport,
        sleep=lambda _: None,
    )

    def make_yolo(root: Path, caption_client=None):
        settings = make_settings(root, events=EVENT_SETTINGS)
        service, clock, _ = make_service(
            root,
            settings=settings,
            detector=FakeDetector([]),
            caption_client=caption_client,
            nas_client=nas_client,
        )
        frame = make_frame(50)
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
        service.apply_manual(
            BED, PERSON, OTHER, actor="web", frame_id=lease_current(service)
        )
        return service, clock, frame

    def single_frame_event(root: Path, caption_client=None):
        service, clock, frame = make_yolo(root, caption_client)
        service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
        service._detector.detections = []
        clock.advance(2.0)
        service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
        assert service.wait_idle(3.0)
        return service, transport.responses[-1], transport.requests[-1]

    before = web.db.count_events()
    seen_ids = set()
    for index, (caption_client, expected_caption) in enumerate(
        [
            (None, None),
            (FakeCaptionClient(error=RuntimeError("vision failure")), None),
            (FakeCaptionClient(""), None),
            (FakeCaptionClient("person moving near bed"), "person moving near bed"),
        ]
    ):
        service, response, payload = single_frame_event(
            tmp_path / f"caption-{index}", caption_client
        )
        assert response.status_code == 200, response.text
        event_id = response.json()["event"]["id"]
        seen_ids.add(event_id)
        row = web.db.get_event(event_id)
        assert row["external_id"] == payload["external_id"]
        assert row["caption"] == expected_caption
        assert row["event_types"] == json.dumps(["other_person"])
        # Single-frame events still produce a strictly positive, millisecond
        # interval that the real NAS range validator accepts.
        assert row["detection_end_ms"] - row["detection_start_ms"] == 1
        if payload.get("thumbnail_base64"):
            assert len(payload["thumbnail_base64"]) > 0
        assert row["detection_start_ms"] % 1000 >= 0

    # A short multi-frame event (0.4 s, same second) is accepted as well.
    root = tmp_path / "short-event"
    service, clock, frame = make_yolo(root)
    service._detector.detections = [detection([0.0, 0.0, 0.2, 0.2], 0.9)]
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    clock.advance(0.4)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    service._detector.detections = []
    clock.advance(2.0)
    service.process_frame(frame, now=clock.monotonic(), wall=clock.wall())
    assert service.wait_idle(3.0)
    short_response = transport.responses[-1]
    assert short_response.status_code == 200
    short_payload = transport.requests[-1]
    short_row = web.db.get_event(short_response.json()["event"]["id"])
    assert short_row["detection_end_ms"] - short_row["detection_start_ms"] == 400
    assert short_row["external_id"] == short_payload["external_id"]

    # Replaying the same external_id is idempotent: one row, created=false.
    assert len(set(payload["external_id"] for payload in transport.requests)) == 5
    count_before_replay = web.db.count_events()
    replay_payload = transport.requests[-1]
    replay_transport = AsgiTransport(nas_session)
    replay_client = NasEventClient(
        "http://nas.local", NAS_TOKEN, transport=replay_transport, sleep=lambda _: None
    )
    assert replay_client.post_event(replay_payload) is True
    assert replay_transport.responses[-1].status_code == 200
    assert replay_transport.responses[-1].json()["created"] is False
    assert web.db.count_events() == count_before_replay
    assert web.db.count_events() == before + 5
    assert len(seen_ids) == 4
