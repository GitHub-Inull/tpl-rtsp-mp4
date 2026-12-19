"""Atomicity/interleaving regressions for password changes and sessions (H2)."""
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.auth import hash_password, verify_password
from app.utils import now_ms
from _api_helpers import CSRF_HEADERS, anon_client, web


SESSION_DELETE_FAIL = """
DROP TRIGGER IF EXISTS fail_auth_session_delete;
CREATE TRIGGER fail_auth_session_delete
BEFORE DELETE ON auth_sessions
BEGIN
    SELECT RAISE(ABORT, 'simulated session delete failure');
END;
"""

SESSION_INSERT_FAIL = """
DROP TRIGGER IF EXISTS fail_auth_session_insert;
CREATE TRIGGER fail_auth_session_insert
BEFORE INSERT ON auth_sessions
BEGIN
    SELECT RAISE(ABORT, 'simulated session insert failure');
END;
"""


def _exec(db, sql):
    conn = db.connect()
    try:
        conn.executescript(sql)
        conn.commit()
    finally:
        conn.close()


def _drop_trigger(db, name):
    conn = db.connect()
    try:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
        conn.commit()
    finally:
        conn.close()


def _session_hashes(db, user_id):
    conn = db.connect()
    try:
        return {
            row["token_hash"]
            for row in conn.execute(
                "SELECT token_hash FROM auth_sessions WHERE user_id = ?", (user_id,)
            ).fetchall()
        }
    finally:
        conn.close()


def _session_count(db):
    conn = db.connect()
    try:
        return int(conn.execute("SELECT COUNT(*) AS n FROM auth_sessions").fetchone()["n"])
    finally:
        conn.close()


def _new_client(web):
    session = TestClient(web.app)
    session.headers.update(CSRF_HEADERS)
    return session


def _future_ms():
    return now_ms() + 3_600_000


def test_post_reset_login_cannot_insert_a_session(web):
    db = web.db
    old_hash = hash_password("old-password-1")
    user = db.create_user("alice", old_hash)
    db.create_session("session-1", user["id"], _future_ms())
    assert db.reset_user_password(user["id"], hash_password("reset-password-2")) is True
    # A login that verified the pre-reset hash must not be able to insert a
    # session after the reset revoked everything.
    created = db.create_session_for_password(
        "late-session",
        user["id"],
        _future_ms(),
        expected_password_hash=old_hash,
    )
    assert created is None
    assert _session_hashes(db, user["id"]) == set()
    assert db.get_user(user["id"])["last_login_ms"] is None
    assert verify_password(
        "reset-password-2", db.get_user(user["id"])["password_hash"]
    )


def test_create_session_for_password_success_updates_last_login(web):
    db = web.db
    stored_hash = hash_password("correct-password")
    user = db.create_user("alice", stored_hash)
    created = db.create_session_for_password(
        "session-ok",
        user["id"],
        _future_ms(),
        expected_password_hash=stored_hash,
    )
    assert created is not None
    assert created["last_login_ms"] is not None
    assert _session_hashes(db, user["id"]) == {"session-ok"}
    assert db.get_user(user["id"])["last_login_ms"] == created["last_login_ms"]


def test_change_password_swap_and_keep_session_are_atomic(web):
    db = web.db
    old_hash = hash_password("old-password-1")
    user = db.create_user("alice", old_hash)
    db.create_session("keep", user["id"], _future_ms())
    db.create_session("other", user["id"], _future_ms())
    new_hash = hash_password("new-password-2")

    # Stale expected hash must not change anything.
    assert (
        db.change_user_password(
            user["id"],
            new_hash,
            expected_password_hash=hash_password("stale"),
            keep_token_hash="keep",
        )
        is False
    )
    assert db.get_user(user["id"])["password_hash"] == old_hash
    assert _session_hashes(db, user["id"]) == {"keep", "other"}

    assert (
        db.change_user_password(
            user["id"],
            new_hash,
            expected_password_hash=old_hash,
            keep_token_hash="keep",
        )
        is True
    )
    assert db.get_user(user["id"])["password_hash"] == new_hash
    assert _session_hashes(db, user["id"]) == {"keep"}


def test_change_password_rolls_back_when_session_revoke_fails(web):
    db = web.db
    old_hash = hash_password("old-password-1")
    user = db.create_user("alice", old_hash)
    db.create_session("keep", user["id"], _future_ms())
    db.create_session("other", user["id"], _future_ms())
    _exec(db, SESSION_DELETE_FAIL)
    try:
        with pytest.raises(sqlite3.Error):
            db.change_user_password(
                user["id"],
                hash_password("new-password-2"),
                expected_password_hash=old_hash,
                keep_token_hash="keep",
            )
        # Update and revoke are in the same transaction: both roll back.
        assert db.get_user(user["id"])["password_hash"] == old_hash
        assert _session_hashes(db, user["id"]) == {"keep", "other"}
    finally:
        _drop_trigger(db, "fail_auth_session_delete")


def test_reset_password_rolls_back_when_session_revoke_fails(web):
    db = web.db
    old_hash = hash_password("old-password-1")
    user = db.create_user("alice", old_hash)
    db.create_session("one", user["id"], _future_ms())
    db.create_session("two", user["id"], _future_ms())
    _exec(db, SESSION_DELETE_FAIL)
    try:
        with pytest.raises(sqlite3.Error):
            db.reset_user_password(user["id"], hash_password("reset-password-2"))
        assert db.get_user(user["id"])["password_hash"] == old_hash
        assert _session_hashes(db, user["id"]) == {"one", "two"}
    finally:
        _drop_trigger(db, "fail_auth_session_delete")


def test_login_session_insert_failure_rolls_back_last_login(web):
    db = web.db
    stored_hash = hash_password("correct-password")
    user = db.create_user("alice", stored_hash)
    _exec(db, SESSION_INSERT_FAIL)
    try:
        with pytest.raises(sqlite3.Error):
            db.create_session_for_password(
                "session-fail",
                user["id"],
                _future_ms(),
                expected_password_hash=stored_hash,
            )
        assert db.get_user(user["id"])["last_login_ms"] is None
        assert _session_hashes(db, user["id"]) == set()
    finally:
        _drop_trigger(db, "fail_auth_session_insert")


def test_delete_user_rolls_back_when_session_revoke_fails(web):
    db = web.db
    actor = db.create_user("admin", hash_password("admin-password-1"))
    target = db.create_user("alice", hash_password("alice-password-1"))
    db.create_session("alice-session", target["id"], _future_ms())
    _exec(db, SESSION_DELETE_FAIL)
    try:
        with pytest.raises(sqlite3.Error):
            db.delete_user_guarded(target["id"], actor["id"])
        assert db.get_user(target["id"]) is not None
        assert _session_hashes(db, target["id"]) == {"alice-session"}
    finally:
        _drop_trigger(db, "fail_auth_session_delete")


def test_login_verification_reset_interleaving_does_not_issue_session(
    web, anon_client, monkeypatch
):
    db = web.db
    user = db.create_user("alice", hash_password("old-password-1"))
    real_verify = web.verify_password
    reset_done = False

    def verify_then_reset(password, stored_hash):
        nonlocal reset_done
        ok = real_verify(password, stored_hash)
        if ok and not reset_done:
            reset_done = True
            # Simulate an administrator reset that commits after the password
            # was verified but before the login inserts its session.
            db.reset_user_password(user["id"], hash_password("reset-password-2"))
        return ok

    monkeypatch.setattr(web, "verify_password", verify_then_reset)
    response = anon_client.post(
        "/api/login", json={"username": "alice", "password": "old-password-1"}
    )
    assert reset_done is True
    assert response.status_code == 401
    assert _session_hashes(db, user["id"]) == set()
    assert verify_password(
        "reset-password-2", db.get_user(user["id"])["password_hash"]
    )
    assert not verify_password("old-password-1", db.get_user(user["id"])["password_hash"])


def test_self_change_interleaving_does_not_overwrite_concurrent_reset(
    web, anon_client, monkeypatch
):
    db = web.db
    setup = anon_client.post(
        "/api/setup", json={"username": "admin", "password": "old-password-1"}
    )
    assert setup.status_code == 200
    user_id = setup.json()["user"]["id"]
    real_verify = web.verify_password
    reset_done = False

    def verify_then_reset(password, stored_hash):
        nonlocal reset_done
        ok = real_verify(password, stored_hash)
        if ok and not reset_done:
            reset_done = True
            db.reset_user_password(user_id, hash_password("reset-password-2"))
        return ok

    monkeypatch.setattr(web, "verify_password", verify_then_reset)
    response = anon_client.post(
        "/api/me/password",
        json={
            "current_password": "old-password-1",
            "new_password": "attacker-password-3",
        },
    )
    assert reset_done is True
    assert response.status_code == 409
    row = db.get_user(user_id)
    assert verify_password("reset-password-2", row["password_hash"])
    assert not verify_password("attacker-password-3", row["password_hash"])
    assert _session_hashes(db, user_id) == set()


# ---- H2a: initial setup creates user + first session atomically ---------


def test_first_user_and_session_rolls_back_on_session_insert_failure(web):
    db = web.db
    _exec(db, SESSION_INSERT_FAIL)
    try:
        with pytest.raises(sqlite3.Error):
            db.create_first_user_and_session(
                "admin",
                hash_password("admin-password-1"),
                token_hash="setup-session-token",
                expires_at_ms=_future_ms(),
            )
        assert db.count_users() == 0
        assert _session_count(db) == 0
        assert db.get_user_by_username("admin") is None
    finally:
        _drop_trigger(db, "fail_auth_session_insert")


def test_setup_api_rolls_back_first_user_when_session_insert_fails(web):
    db = web.db
    _exec(db, SESSION_INSERT_FAIL)
    client = TestClient(web.app, raise_server_exceptions=False)
    client.headers.update(CSRF_HEADERS)
    try:
        response = client.post(
            "/api/setup", json={"username": "admin", "password": "admin-password-1"}
        )
    finally:
        client.close()
        _drop_trigger(db, "fail_auth_session_insert")
    assert response.status_code == 500
    assert db.count_users() == 0
    assert _session_count(db) == 0
    assert db.get_user_by_username("admin") is None


def test_setup_session_is_revoked_by_password_change_from_another_session(
    web, anon_client
):
    setup = anon_client.post(
        "/api/setup", json={"username": "admin", "password": "old-password-1"}
    )
    assert setup.status_code == 200
    second = _new_client(web)
    try:
        assert (
            second.post(
                "/api/login",
                json={"username": "admin", "password": "old-password-1"},
            ).status_code
            == 200
        )
        change = second.post(
            "/api/me/password",
            json={
                "current_password": "old-password-1",
                "new_password": "new-password-2",
            },
        )
        assert change.status_code == 200
        # The changing session remains; the setup-issued session is revoked as
        # "another session" even though it was the very first login.
        assert second.get("/api/me").status_code == 200
        assert anon_client.get("/api/me").status_code == 401
    finally:
        second.close()


def test_setup_session_is_revoked_by_admin_password_reset(web, anon_client):
    setup = anon_client.post(
        "/api/setup", json={"username": "admin", "password": "old-password-1"}
    )
    assert setup.status_code == 200
    admin_id = setup.json()["user"]["id"]
    created = anon_client.post(
        "/api/users", json={"username": "alice", "password": "alice-password-1"}
    )
    assert created.status_code == 201
    alice = _new_client(web)
    try:
        assert (
            alice.post(
                "/api/login",
                json={"username": "alice", "password": "alice-password-1"},
            ).status_code
            == 200
        )
        reset = alice.post(
            f"/api/users/{admin_id}/password",
            json={"new_password": "admin-reset-password-2"},
        )
        assert reset.status_code == 200
        # Resetting admin's password revokes every admin session, including
        # the session issued atomically by /api/setup.
        assert anon_client.get("/api/me").status_code == 401
        assert alice.get("/api/me").status_code == 200
    finally:
        alice.close()
