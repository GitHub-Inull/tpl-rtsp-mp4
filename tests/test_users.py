"""Multi-user management tests (all authenticated users have the same powers)."""
import pytest
from fastapi.testclient import TestClient

from app.auth import verify_password
from _api_helpers import CSRF_HEADERS, TEST_PASSWORD, client, web


def _new_client(web) -> TestClient:
    session = TestClient(web.app)
    session.headers.update(CSRF_HEADERS)
    return session


def _login(web, username, password):
    session = _new_client(web)
    response = session.post(
        "/api/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return session


def _create_alice(client, *, username="alice", password="alice-password-1"):
    response = client.post(
        "/api/users", json={"username": username, "password": password}
    )
    assert response.status_code == 201, response.text
    return response.json()["user"]


def test_create_list_and_case_insensitive_duplicate(client, web):
    alice = _create_alice(client)
    assert set(alice) == {"id", "username", "created_at_ms", "last_login_ms"}
    assert alice["username"] == "alice" and alice["last_login_ms"] is None

    page = client.get("/api/users").json()
    assert page["total"] == 2
    assert {item["username"] for item in page["items"]} == {"alice", "test-admin"}
    assert all("password_hash" not in item for item in page["items"])
    assert all("password" not in item for item in page["items"])

    duplicate = client.post(
        "/api/users", json={"username": "ALICE", "password": "another-password"}
    )
    assert duplicate.status_code == 409
    assert web.db.count_users() == 2

    # The stored password is a PBKDF2 hash, not the submitted value.
    row = web.db.get_user_by_username("Alice")
    assert row["password_hash"] != "alice-password-1"
    assert verify_password("alice-password-1", row["password_hash"])


@pytest.mark.parametrize(
    "body",
    [
        {"username": "ab", "password": "long-enough-password"},
        {"username": "has space", "password": "long-enough-password"},
        {"username": "alice", "password": "short"},
        {"username": "alice", "password": "x" * 201},
    ],
)
def test_create_user_validates_input(client, body):
    response = client.post("/api/users", json=body)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str)
    assert client.get("/api/users").json()["total"] == 1


def test_cannot_delete_self_or_leave_no_users(client, web):
    own = client.get("/api/me").json()["user"]
    response = client.delete(f"/api/users/{own['id']}")
    assert response.status_code == 400
    assert client.get("/api/me").status_code == 200
    assert web.db.count_users() == 1

    # The API's self rule normally shadows "last user"; the DB guard is the
    # final defense and also protects concurrent cross-deletions.
    only = web.db.list_users()[0]
    assert web.db.delete_user_guarded(only["id"], 999_999) == "last"
    assert web.db.count_users() == 1

    missing = client.delete("/api/users/999999")
    assert missing.status_code == 404


def test_delete_api_maps_last_user_guard_to_409(client, web, monkeypatch):
    """The DB guard can win a concurrent-delete race; the API must answer 409."""
    own = client.get("/api/me").json()["user"]
    monkeypatch.setattr(
        web.db, "delete_user_guarded", lambda user_id, actor_user_id: "last"
    )
    response = client.delete(f"/api/users/{own['id']}")
    assert response.status_code == 409
    assert client.get("/api/me").status_code == 200
    assert web.db.get_user(own["id"]) is not None
    failure = web.db.list_audit_logs(action="user.delete", limit=1)[0]
    assert failure["success"] == 0
    assert "last_user" in failure["detail"]


def test_delete_other_user_revokes_all_of_their_sessions(client, web):
    alice = _create_alice(client)
    alice_one = _login(web, "alice", "alice-password-1")
    alice_two = _login(web, "alice", "alice-password-1")
    try:
        assert alice_one.get("/api/me").status_code == 200
        assert alice_two.get("/api/me").status_code == 200
        conn = web.db.connect()
        try:
            before = conn.execute(
                "SELECT COUNT(*) AS n FROM auth_sessions WHERE user_id = ?",
                (alice["id"],),
            ).fetchone()["n"]
        finally:
            conn.close()
        assert before == 2

        deleted = client.delete(f"/api/users/{alice['id']}")
        assert deleted.status_code == 200 and deleted.json() == {"ok": True}
        assert alice_one.get("/api/me").status_code == 401
        assert alice_two.get("/api/me").status_code == 401
        conn = web.db.connect()
        try:
            after = conn.execute(
                "SELECT COUNT(*) AS n FROM auth_sessions WHERE user_id = ?",
                (alice["id"],),
            ).fetchone()["n"]
        finally:
            conn.close()
        assert after == 0
        assert web.db.get_user(alice["id"]) is None
        fresh = _new_client(web)
        try:
            assert fresh.post(
                "/api/login",
                json={"username": "alice", "password": "alice-password-1"},
            ).status_code == 401
        finally:
            fresh.close()
    finally:
        alice_one.close()
        alice_two.close()


def test_reset_password_revokes_target_sessions(client, web):
    alice = _create_alice(client)
    session_one = _login(web, "alice", "alice-password-1")
    session_two = _login(web, "alice", "alice-password-1")
    try:
        invalid = client.post(
            f"/api/users/{alice['id']}/password", json={"new_password": "short"}
        )
        assert invalid.status_code == 422
        assert session_one.get("/api/me").status_code == 200
        assert session_two.get("/api/me").status_code == 200

        reset = client.post(
            f"/api/users/{alice['id']}/password",
            json={"new_password": "reset-password-9"},
        )
        assert reset.status_code == 200 and reset.json() == {"ok": True}
        assert session_one.get("/api/me").status_code == 401
        assert session_two.get("/api/me").status_code == 401
        assert verify_password(
            "reset-password-9", web.db.get_user(alice["id"])["password_hash"]
        )
        assert not verify_password(
            "alice-password-1", web.db.get_user(alice["id"])["password_hash"]
        )

        fresh = _new_client(web)
        try:
            assert fresh.post(
                "/api/login",
                json={"username": "alice", "password": "alice-password-1"},
            ).status_code == 401
            assert fresh.post(
                "/api/login",
                json={"username": "alice", "password": "reset-password-9"},
            ).status_code == 200
        finally:
            fresh.close()

        missing = client.post(
            "/api/users/999999/password", json={"new_password": "reset-password-9"}
        )
        assert missing.status_code == 404
    finally:
        session_one.close()
        session_two.close()


def test_any_authenticated_user_can_manage_users_and_view_audit(web):
    admin = _new_client(web)
    try:
        setup = admin.post(
            "/api/setup",
            json={"username": "admin", "password": "admin-password-1"},
        )
        assert setup.status_code == 200
        created = admin.post(
            "/api/users", json={"username": "alice", "password": "alice-password-1"}
        )
        assert created.status_code == 201
        alice_id = created.json()["user"]["id"]
    finally:
        admin.close()

    alice = _login(web, "alice", "alice-password-1")
    try:
        assert alice.get("/api/me").json()["user"]["username"] == "alice"
        assert alice.get("/api/users").status_code == 200
        assert alice.get("/api/audit-logs").status_code == 200
        # Same permissions: create and delete another user.
        bob = alice.post(
            "/api/users", json={"username": "bob", "password": "bob-password-1"}
        )
        assert bob.status_code == 201
        assert alice.delete(f"/api/users/{bob.json()['user']['id']}").status_code == 200
        # Alice cannot delete herself, and the admin must remain.
        assert alice.delete(f"/api/users/{alice_id}").status_code == 400
        assert web.db.count_users() == 2
    finally:
        alice.close()


def test_last_login_is_recorded_for_user_list(client, web):
    _create_alice(client)
    alice = _login(web, "alice", "alice-password-1")
    try:
        page = client.get("/api/users").json()
        row = next(item for item in page["items"] if item["username"] == "alice")
        assert isinstance(row["last_login_ms"], int)
    finally:
        alice.close()


def test_password_reset_of_self_is_rejected(client, web):
    own = client.get("/api/me").json()["user"]
    response = client.post(
        f"/api/users/{own['id']}/password",
        json={"new_password": "self-reset-password"},
    )
    assert response.status_code == 400
    assert "/api/me/password" in response.json()["detail"]
    # Password and current session are unchanged; the admin endpoint must not
    # bypass the current-password check for the caller's own account.
    assert client.get("/api/me").status_code == 200
    row = web.db.get_user(own["id"])
    assert verify_password(TEST_PASSWORD, row["password_hash"])
    assert not verify_password("self-reset-password", row["password_hash"])
    failure = web.db.list_audit_logs(action="user.password.reset", limit=1)[0]
    assert failure["success"] == 0
    assert failure["target"] == str(own["id"])
    assert "self_reset_forbidden" in failure["detail"]
