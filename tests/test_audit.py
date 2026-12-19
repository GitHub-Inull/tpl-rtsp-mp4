"""Audit-log behaviour, filtering, secret handling and failure isolation."""
import json
import logging
import sqlite3
import time
from types import SimpleNamespace

import pytest

from _api_helpers import START, WINDOW, anon_client, client, web


def _rows(web, **filters):
    return web.db.list_audit_logs(limit=5000, **filters)


def _count(web, action):
    return web.db.count_audit_logs(action=action)


def _newest(web, action):
    rows = _rows(web, action=action)
    assert rows, f"no audit row for {action}"
    return rows[0]


def _json_detail(row):
    return json.loads(row["detail"]) if row["detail"] else {}


# ---- login / account actions --------------------------------------------


def test_auth_audit_actions(web, anon_client):
    setup = anon_client.post(
        "/api/setup", json={"username": "admin", "password": "admin-password-1"}
    )
    assert setup.status_code == 200
    user_id = setup.json()["user"]["id"]
    setup_log = _newest(web, "auth.setup")
    assert setup_log["actor"] == "admin"
    assert setup_log["target"] == str(user_id)
    assert setup_log["success"] == 1
    assert _json_detail(setup_log)["username"] == "admin"
    assert setup_log["ip"] and setup_log["user_agent"]

    assert anon_client.post("/api/logout").status_code == 200
    logout_log = _newest(web, "auth.logout")
    assert logout_log["actor"] == "admin" and logout_log["target"] == str(user_id)
    assert logout_log["success"] == 1

    failure = anon_client.post(
        "/api/login", json={"username": "ghost", "password": "wrong-password"}
    )
    assert failure.status_code == 401
    failure_log = _newest(web, "auth.login.failure")
    assert failure_log["actor"] == "anonymous"
    assert failure_log["target"] == "ghost"
    assert failure_log["success"] == 0
    assert _json_detail(failure_log)["reason"] == "invalid_credentials"

    success = anon_client.post(
        "/api/login", json={"username": "admin", "password": "admin-password-1"}
    )
    assert success.status_code == 200
    success_log = _newest(web, "auth.login.success")
    assert success_log["actor"] == "admin"
    assert success_log["target"] == str(user_id)
    assert success_log["success"] == 1
    assert _json_detail(success_log)["username"] == "admin"


def test_user_management_and_password_audit_actions(client, web):
    created = client.post(
        "/api/users", json={"username": "alice", "password": "alice-password-1"}
    )
    assert created.status_code == 201
    alice_id = created.json()["user"]["id"]
    create_log = _newest(web, "user.create")
    assert create_log["actor"] == "test-admin"
    assert create_log["target"] == str(alice_id)
    assert _json_detail(create_log)["username"] == "alice"

    reset = client.post(
        f"/api/users/{alice_id}/password", json={"new_password": "reset-password-9"}
    )
    assert reset.status_code == 200
    reset_log = _newest(web, "user.password.reset")
    assert reset_log["actor"] == "test-admin" and reset_log["target"] == str(alice_id)
    assert _json_detail(reset_log)["username"] == "alice"

    changed = client.post(
        "/api/me/password",
        json={"current_password": "test-password-123", "new_password": "new-password-456"},
    )
    assert changed.status_code == 200
    own = client.get("/api/me").json()["user"]
    change_log = _newest(web, "user.password.change")
    assert change_log["actor"] == "test-admin" and change_log["target"] == str(own["id"])

    bob = client.post(
        "/api/users", json={"username": "bob", "password": "bob-password-1"}
    ).json()["user"]
    deleted = client.delete(f"/api/users/{bob['id']}")
    assert deleted.status_code == 200
    delete_log = _newest(web, "user.delete")
    assert delete_log["actor"] == "test-admin" and delete_log["target"] == str(bob["id"])
    assert _json_detail(delete_log)["username"] == "bob"


# ---- behaviour actions (explicit + middleware reads) --------------------


def test_behavior_audit_actions(client, web, tmp_path, monkeypatch):
    # play.start / play.stop
    monkeypatch.setattr(
        web.hls_manager,
        "create_session",
        lambda **kwargs: SimpleNamespace(session_id="play-session-1"),
    )
    monkeypatch.setattr(web.hls_manager, "info", lambda session_id: {})
    monkeypatch.setattr(web.hls_manager, "delete_session", lambda session_id: None)
    assert client.post("/api/play", json=WINDOW).status_code == 200
    play_log = _newest(web, "play.start")
    assert play_log["actor"] == "test-admin" and play_log["target"] == "play-session-1"
    assert _json_detail(play_log)["start_ms"] == WINDOW["start"]
    assert _json_detail(play_log)["end_ms"] == WINDOW["end"]
    assert client.delete("/api/play/play-session-1").status_code == 200
    stop_log = _newest(web, "play.stop")
    assert stop_log["actor"] == "test-admin" and stop_log["target"] == "play-session-1"

    # live.start / live.stop
    monkeypatch.setattr(
        web.live_manager,
        "ensure",
        lambda: {
            "available": True,
            "active": True,
            "session_id": "live-session-1",
            "playlist_url": "/live/live-session-1/index.m3u8",
            "transcode": True,
            "started_at_ms": 1,
            "last_error": "",
        },
    )
    assert client.post("/api/live/start").status_code == 200
    live_log = _newest(web, "live.start")
    assert live_log["actor"] == "test-admin" and live_log["target"] == "live-session-1"
    assert client.delete("/api/live").status_code == 200
    live_stop = _newest(web, "live.stop")
    assert live_stop["target"] == "live"

    # export.create / export.download
    monkeypatch.setattr(web, "resolve_range", lambda *args, **kwargs: None)
    export_response = client.post("/api/exports", json=WINDOW)
    assert export_response.status_code == 200
    job_id = export_response.json()["id"]
    export_log = _newest(web, "export.create")
    assert export_log["actor"] == "test-admin" and export_log["target"] == job_id
    assert _json_detail(export_log)["start_ms"] == WINDOW["start"]
    output = tmp_path / "audit-export.mp4"
    output.write_bytes(b"video")
    web.db.update_export_job(
        job_id, {"status": "done", "output_path": str(output), "finished_at_ms": 1}
    )
    assert client.get(f"/api/exports/{job_id}/download").status_code == 200
    download_log = _newest(web, "export.download")
    assert download_log["actor"] == "test-admin" and download_log["target"] == job_id

    # event.ingest / event.list / event.view / event.clip / segment.list / rescan
    ingested = client.post(
        "/api/events",
        json={**WINDOW, "external_id": "audit-event-1", "caption": "private caption"},
    )
    assert ingested.status_code == 200
    event_id = ingested.json()["event"]["id"]
    ingest_log = _newest(web, "event.ingest")
    assert ingest_log["target"] == event_id
    # POST /api/events is device-authenticated, not session-authenticated.
    assert ingest_log["actor"] == "anonymous"
    assert "private caption" not in (ingest_log["detail"] or "")

    assert client.get("/api/events", params={"audit": "1"}).status_code == 200
    list_log = _newest(web, "event.list")
    assert list_log["actor"] == "test-admin"
    assert _json_detail(list_log)["status"] == 200
    assert client.get(f"/api/events/{event_id}").status_code == 200
    assert _newest(web, "event.view")["target"] == event_id

    clip = tmp_path / "audit-clip.mp4"
    clip.write_bytes(b"clip")
    web.db.update_event(event_id, {"clip_path": str(clip), "clip_status": "ready"})
    assert client.get(f"/api/events/{event_id}/clip").status_code == 200
    assert _newest(web, "event.clip")["target"] == event_id

    assert client.get("/api/segments", params={"audit": "1"}).status_code == 200
    assert _newest(web, "segment.list")["actor"] == "test-admin"

    assert client.post("/api/rescan").status_code == 200
    rescan_log = _newest(web, "rescan")
    assert rescan_log["actor"] == "test-admin"
    assert _json_detail(rescan_log)["full"] is True

    # Each action is recorded exactly once (no duplicate explicit/middleware
    # entries for the same request).
    for action in (
        "play.start",
        "play.stop",
        "live.start",
        "live.stop",
        "export.create",
        "export.download",
        "event.ingest",
        "event.list",
        "event.view",
        "event.clip",
        "segment.list",
        "rescan",
    ):
        assert _count(web, action) == 1, action


@pytest.mark.parametrize(
    "web", [{"API_TOKEN": "test-only-token"}], indirect=True
)
def test_event_ingest_actor_is_api_token_when_configured(client, web):
    response = client.post(
        "/api/events",
        json=WINDOW,
        headers={"Authorization": "Bearer test-only-token"},
    )
    assert response.status_code == 200
    assert _newest(web, "event.ingest")["actor"] == "api-token"


# ---- excluded polling / read-only endpoints -----------------------------


def test_health_polling_and_readonly_views_are_not_audited(client, web):
    before = web.db.count_audit_logs()
    paths = [
        "/api/health",
        "/api/info",
        "/api/status",
        "/api/live",
        "/api/exports",
        # Event/segment list polling omits audit=1 and is not logged.
        "/api/events",
        "/api/events?audit=0",
        "/api/events?audit=true",
        "/api/events?audit=01",
        "/api/segments",
        "/api/segments?audit=0",
        "/api/segments?audit=true",
        "/api/users",
        "/api/me",
        "/api/audit-logs",
        "/api/auth/status",
        "/api/coverage",
        "/api/play/missing",
        "/api/exports/missing",
        "/api/events/missing/thumbnail",
        "/api/segments/999/thumbnail",
        "/hls/missing/index.m3u8",
        "/live/missing/index.m3u8",
        "/static/app.js",
        "/docs",
        "/openapi.json",
        "/login",
        "/favicon.ico",
    ]
    for path in paths:
        response = client.get(path)
        assert response.status_code in {200, 204, 404}, (path, response.status_code)
    assert web.db.count_audit_logs() == before
    # The audit-list call above must not itself create a log entry.
    assert _count(web, "auth.login.success") == 0


def test_list_audit_only_with_explicit_audit_marker(client, web):
    before_events = _count(web, "event.list")
    before_segments = _count(web, "segment.list")

    for params in ({}, {"audit": "0"}, {"audit": "true"}, {"audit": "01"}):
        assert client.get("/api/events", params=params).status_code == 200
        assert client.get("/api/segments", params=params).status_code == 200
    assert _count(web, "event.list") == before_events
    assert _count(web, "segment.list") == before_segments

    # Explicit user open/refresh requests carry audit=1.
    assert client.get("/api/events", params={"audit": "1", "limit": 5}).status_code == 200
    assert client.get("/api/segments", params={"audit": "1", "limit": 5}).status_code == 200
    assert _count(web, "event.list") == before_events + 1
    assert _count(web, "segment.list") == before_segments + 1

    # One explicit request creates exactly one row (no duplicates).
    assert client.get("/api/events", params={"audit": "1"}).status_code == 200
    assert _count(web, "event.list") == before_events + 2


def test_event_view_and_clip_still_recorded_without_audit_marker(client, web):
    ingested = client.post("/api/events", json=WINDOW)
    assert ingested.status_code == 200
    event_id = ingested.json()["event"]["id"]
    before_view = _count(web, "event.view")
    before_clip = _count(web, "event.clip")

    assert client.get(f"/api/events/{event_id}").status_code == 200
    assert _count(web, "event.view") == before_view + 1
    view_log = _newest(web, "event.view")
    assert view_log["success"] == 1
    assert _json_detail(view_log)["status"] == 200
    # No clip file exists yet, but the request is still an event.clip access
    # and is recorded (success=False) without needing audit=1.
    assert client.get(f"/api/events/{event_id}/clip").status_code == 404
    assert _count(web, "event.clip") == before_clip + 1
    clip_log = _newest(web, "event.clip")
    assert clip_log["success"] == 0
    assert _json_detail(clip_log)["status"] == 404
    assert _count(web, "event.list") == 0


def test_audit_log_reads_do_not_write_audit(client, web):
    before = web.db.count_audit_logs()
    for _ in range(3):
        assert client.get("/api/audit-logs").status_code == 200
    assert web.db.count_audit_logs() == before


# ---- API pagination / filtering -----------------------------------------


def test_audit_log_api_pagination_and_filters(client, web):
    base = START
    for index in range(5):
        web.db.insert_audit_log(
            action="test.action",
            actor="alice" if index % 2 == 0 else "bob",
            target=f"t{index}",
            detail={"i": index},
            ts_ms=base + index * 1000,
            success=(index % 2 == 0),
        )
    web.db.insert_audit_log(
        action="test.action.extra",
        actor="alice",
        target="extra",
        detail={"i": 99},
        ts_ms=base + 99_000,
    )
    before_reads = web.db.count_audit_logs()

    first = client.get(
        "/api/audit-logs",
        params={"action": "test.action", "limit": 2, "offset": 1},
    )
    assert first.status_code == 200
    data = first.json()
    assert data["total"] == 5
    assert (data["limit"], data["offset"]) == (2, 1)
    assert [item["target"] for item in data["items"]] == ["t3", "t2"]
    assert set(data["items"][0]) == {
        "id",
        "ts_ms",
        "actor",
        "action",
        "target",
        "detail",
        "ip",
        "user_agent",
        "success",
    }
    assert data["items"][0]["success"] is False
    assert data["items"][1]["success"] is True
    assert json.loads(data["items"][0]["detail"]) == {"i": 3}
    assert all(item["action"] == "test.action" for item in data["items"])

    by_actor = client.get(
        "/api/audit-logs",
        params={"action": "test.action", "actor": "alice", "limit": 200},
    ).json()
    assert by_actor["total"] == 3
    assert [item["target"] for item in by_actor["items"]] == ["t4", "t2", "t0"]

    by_ms = client.get(
        "/api/audit-logs",
        params={
            "action": "test.action",
            "since": str(base + 2000),
            "until": str(base + 4000),
        },
    ).json()
    assert by_ms["total"] == 3
    assert [item["target"] for item in by_ms["items"]] == ["t4", "t3", "t2"]

    by_iso = client.get(
        "/api/audit-logs",
        params={
            "action": "test.action",
            "since": "2025-01-01T00:00:01.100Z",
            "until": "2025-01-01T00:00:03.100Z",
        },
    ).json()
    assert by_iso["total"] == 3
    assert [item["target"] for item in by_iso["items"]] == ["t3", "t2", "t1"]

    default = client.get(
        "/api/audit-logs", params={"action": "test.action"}
    ).json()
    assert (default["limit"], default["offset"]) == (50, 0)
    assert default["total"] == 5

    assert client.get("/api/audit-logs", params={"limit": 200}).status_code == 200
    for params in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
        assert client.get("/api/audit-logs", params=params).status_code == 422
    invalid = client.get("/api/audit-logs", params={"since": "not-a-time"})
    assert invalid.status_code == 422
    assert isinstance(invalid.json()["detail"], str)

    assert web.db.count_audit_logs() == before_reads


# ---- secret handling / log injection ------------------------------------


@pytest.mark.parametrize(
    "web",
    [
        {
            "API_TOKEN": "very-secret-api-token-xyz",
            "LIVE_RTSP_URL": "rtsp://user:secret-rtsp-password@camera:554/stream2",
            "RTSP_URL": "rtsp://user:secret-rtsp-password@camera:554/stream1",
        }
    ],
    indirect=True,
)
def test_audit_logs_never_contain_passwords_tokens_urls_or_captions(
    web, anon_client, monkeypatch
):
    setup = anon_client.post(
        "/api/setup",
        json={"username": "admin", "password": "setup-password-secret-1"},
        headers={"User-Agent": "setup-user-agent-secret-10"},
    )
    assert setup.status_code == 200
    session_token = anon_client.cookies.get("tpl_session")
    assert session_token

    created = anon_client.post(
        "/api/users",
        json={"username": "alice", "password": "alice-password-secret-2"},
    )
    assert created.status_code == 201
    alice_id = created.json()["user"]["id"]

    failed = anon_client.post(
        "/api/login", json={"username": "alice", "password": "wrong-password-secret-3"}
    )
    assert failed.status_code == 401
    newline_failed = anon_client.post(
        "/api/login", json={"username": "evil\ninjected", "password": "wrong-password-secret-3"}
    )
    assert newline_failed.status_code == 401

    assert (
        anon_client.post(
            "/api/me/password",
            json={
                "current_password": "setup-password-secret-1",
                "new_password": "changed-password-secret-4",
            },
        ).status_code
        == 200
    )
    assert (
        anon_client.post(
            f"/api/users/{alice_id}/password",
            json={"new_password": "reset-password-secret-5"},
        ).status_code
        == 200
    )

    # API_TOKEN ingestion with free-text values that must not reach audit
    # storage or the audit API.
    ingest = anon_client.post(
        "/api/events",
        json={
            **WINDOW,
            "external_id": "external-free-text-secret-7",
            "source": "source-free-text-secret-8",
            "caption": "caption-secret-6",
        },
        headers={"Authorization": "Bearer very-secret-api-token-xyz"},
    )
    assert ingest.status_code == 200
    event_id = ingest.json()["event"]["id"]
    assert event_id

    monkeypatch.setattr(
        web.live_manager,
        "ensure",
        lambda: {
            "available": True,
            "active": True,
            "session_id": "live-secret-check",
            "playlist_url": "/live/live-secret-check/index.m3u8",
            "transcode": True,
            "started_at_ms": 1,
            "last_error": "",
        },
    )
    assert anon_client.post("/api/live/start").status_code == 200
    monkeypatch.setattr(
        web.hls_manager,
        "create_session",
        lambda **kwargs: SimpleNamespace(session_id="play-secret-check"),
    )
    monkeypatch.setattr(web.hls_manager, "info", lambda session_id: {})
    assert anon_client.post("/api/play", json=WINDOW).status_code == 200

    # Untrusted User-Agent must not be stored raw: only its hash.  The list
    # request is an explicit refresh (audit=1) so event.list is written.
    ua_marker = "user-agent-free-text-secret-9"
    long_ua = ua_marker + "U" * 500
    assert anon_client.get(
        "/api/events", params={"audit": "1"}, headers={"User-Agent": long_ua}
    ).status_code == 200

    rows = web.db.list_audit_logs(limit=5000)
    blob = "\n".join(
        " ".join(
            str(row.get(field) or "")
            for field in ("actor", "target", "detail", "ip", "user_agent")
        )
        for row in rows
    )
    lowered = blob.lower()
    secret_texts = (
        "setup-password-secret-1",
        "alice-password-secret-2",
        "wrong-password-secret-3",
        "changed-password-secret-4",
        "reset-password-secret-5",
        "caption-secret-6",
        "external-free-text-secret-7",
        "source-free-text-secret-8",
        "user-agent-free-text-secret-9",
        "setup-user-agent-secret-10",
        "evil injected",
        "very-secret-api-token-xyz",
        "secret-rtsp-password",
        "rtsp://",
        "pbkdf2_sha256$",
        "authorization",
        "bearer ",
    )
    for secret in secret_texts:
        assert secret.lower() not in lowered, secret
    assert session_token not in blob

    # Every stored detail is valid JSON (or null).
    for row in rows:
        if row["detail"] is not None:
            json.loads(row["detail"])

    # Failed-login targets keep only a valid username or the fixed identifier.
    invalid_logins = [
        row
        for row in rows
        if row["action"] == "auth.login.failure" and row["target"] == "invalid"
    ]
    assert invalid_logins, "non-username login input must be mapped to 'invalid'"
    assert "evil" not in lowered

    long_ua_log = next(
        row for row in rows if row["action"] == "event.list" and row["actor"] == "admin"
    )
    assert long_ua_log["user_agent"] and long_ua_log["user_agent"].startswith("sha256:")
    assert ua_marker.lower() not in long_ua_log["user_agent"].lower()

    # Session rows likewise keep only the User-Agent hash, not raw text.
    conn = web.db.connect()
    try:
        session_agents = [
            row["user_agent"]
            for row in conn.execute("SELECT user_agent FROM auth_sessions").fetchall()
        ]
    finally:
        conn.close()
    assert session_agents
    assert all(
        agent is None or "setup-user-agent-secret-10" not in agent
        for agent in session_agents
    )
    assert all(agent is None or agent.startswith("sha256:") for agent in session_agents)

    # The audit API exposes the same sanitized rows (and no free-text markers).
    api_response = anon_client.get("/api/audit-logs", params={"limit": 200})
    assert api_response.status_code == 200
    api_lower = api_response.text.lower()
    for secret in secret_texts:
        assert secret.lower() not in api_lower, secret
    assert session_token not in api_response.text

    # Event-ingest detail keeps only trusted/internal fields.
    ingest_log = _newest(web, "event.ingest")
    ingest_detail = _json_detail(ingest_log)
    assert set(ingest_detail) == {"camera_id", "created", "revision"}
    assert ingest_log["target"] == event_id


# ---- audit write failure must not break requests ------------------------


def test_audit_write_failure_does_not_break_requests(client, web, monkeypatch, caplog):
    def fail(**_kwargs):
        raise RuntimeError("audit store unavailable")

    before = web._audit_write_failure_count()
    monkeypatch.setattr(web.db, "insert_audit_log", fail)
    with caplog.at_level(logging.ERROR):
        assert client.post("/api/rescan").status_code == 200
        # audit=1 makes the list request an audited action, exercising the
        # middleware's best-effort write path with a failing store.
        assert client.get("/api/events", params={"audit": "1"}).status_code == 200
        assert client.get("/api/me").status_code == 200
    assert "audit log write failed" in caplog.text
    assert web._audit_write_failure_count() >= before + 2
    health = client.get("/api/health").json()
    assert health["audit_write_failures"] >= before + 2


# ---- M6: security refusals and device-auth failures ---------------------


@pytest.mark.parametrize(
    "web", [{"API_TOKEN": "test-only-token"}], indirect=True
)
def test_device_ingest_authentication_failures_are_audited(client, web):
    missing = client.post("/api/events", json=WINDOW)
    invalid = client.post(
        "/api/events", json=WINDOW, headers={"Authorization": "Bearer wrong"}
    )
    assert missing.status_code == invalid.status_code == 401
    rows = web.db.list_audit_logs(action="event.ingest", limit=20)
    assert len(rows) == 2
    reasons = {json.loads(row["detail"])["reason"] for row in rows}
    assert reasons == {"missing_token", "invalid_token"}
    assert all(row["success"] == 0 and row["actor"] == "anonymous" for row in rows)

    success = client.post(
        "/api/events",
        json=WINDOW,
        headers={"Authorization": "Bearer test-only-token"},
    )
    assert success.status_code == 200
    rows = web.db.list_audit_logs(action="event.ingest", limit=20)
    assert len(rows) == 3
    assert rows[0]["success"] == 1 and rows[0]["actor"] == "api-token"
    assert rows[0]["target"] == success.json()["event"]["id"]


def test_security_refusals_record_failure_categories(client, web):
    created = client.post(
        "/api/users", json={"username": "alice", "password": "alice-password-1"}
    )
    assert created.status_code == 201
    duplicate = client.post(
        "/api/users", json={"username": "ALICE", "password": "other-password-1"}
    )
    assert duplicate.status_code == 409
    duplicate_log = _newest(web, "user.create")
    assert duplicate_log["success"] == 0
    assert _json_detail(duplicate_log)["reason"] == "duplicate_username"

    own = client.get("/api/me").json()["user"]
    assert client.delete(f"/api/users/{own['id']}").status_code == 400
    assert _newest(web, "user.delete")["success"] == 0
    assert _json_detail(_newest(web, "user.delete"))["reason"] == "self_delete"

    wrong = client.post(
        "/api/me/password",
        json={
            "current_password": "wrong-current-password",
            "new_password": "new-password-2",
        },
    )
    assert wrong.status_code == 400
    wrong_log = _newest(web, "user.password.change")
    assert wrong_log["success"] == 0
    assert _json_detail(wrong_log)["reason"] == "invalid_current_password"


def test_non_security_business_failures_are_not_per_event_audited(client, web):
    before = web.db.count_audit_logs()
    empty = {"start": WINDOW["start"], "end": WINDOW["start"]}
    assert client.post("/api/play", json=empty).status_code == 422
    assert client.post("/api/exports", json=empty).status_code == 422
    assert client.get("/api/exports/missing").status_code == 404
    assert web.db.count_audit_logs() == before


def test_path_identifiers_are_hashed_in_read_audits(client, web):
    marker = "path+secret+marker-11"
    web.db.insert_event(
        {
            "camera_id": "camera1",
            "id": marker,
            "external_id": None,
            "start_ms": WINDOW["start"],
            "end_ms": WINDOW["end"],
        }
    )
    response = client.get(f"/api/events/{marker}")
    assert response.status_code == 200
    log = _newest(web, "event.view")
    assert log["target"].startswith("sha256:")
    assert marker not in (log["target"] or "")
    assert _json_detail(log)["status"] == 200

    # Query-derived identifiers are validated/hashed the same way.
    query = client.get(
        "/api/segments", params={"audit": "1", "camera_id": marker}
    )
    assert query.status_code == 400
    segment_log = _newest(web, "segment.list")
    assert segment_log["target"].startswith("sha256:")
    assert marker not in (segment_log["target"] or "")
    assert _json_detail(segment_log)["status"] == 400

    # The hashed identifiers also never leak through the audit API.
    api_text = client.get("/api/audit-logs", params={"limit": 200}).text
    assert marker not in api_text


def test_audit_insert_uses_short_busy_timeout(web):
    lock = sqlite3.connect(web.settings.db_path, timeout=0)
    lock.isolation_level = None
    lock.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        with pytest.raises(sqlite3.Error):
            web.db.insert_audit_log(action="test.locked")
        elapsed = time.monotonic() - started
    finally:
        lock.execute("ROLLBACK")
        lock.close()
    # The default connection waits 30 s; audit writes must fail much sooner.
    assert elapsed < 5
