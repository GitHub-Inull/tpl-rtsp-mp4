"""Concurrent login admission and blocked-audit aggregation (M5)."""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.auth import LoginAttemptLimiter, hash_password
from _api_helpers import CSRF_HEADERS, anon_client, web


def test_try_acquire_reserves_slots_atomically():
    limiter = LoginAttemptLimiter(2, 60)
    now = 1_000_000
    assert limiter.try_acquire("ip|alice", now_ms=now) is True
    assert limiter.try_acquire("ip|alice", now_ms=now) is True
    # Two in-flight reservations already consume the whole budget.
    assert limiter.try_acquire("ip|alice", now_ms=now) is False

    # One failure plus one remaining reservation is still at the limit.
    assert limiter.complete_failure("ip|alice", now_ms=now) == 1
    assert limiter.try_acquire("ip|alice", now_ms=now) is False

    # Releasing the other reservation without a failure frees one slot.
    limiter.cancel("ip|alice", now_ms=now)
    assert limiter.try_acquire("ip|alice", now_ms=now) is True

    # A successful login clears both failures and reservations.
    limiter.complete_success("ip|alice")
    assert limiter.try_acquire("ip|alice", now_ms=now) is True


def test_inflight_reservation_has_a_bounded_ttl():
    limiter = LoginAttemptLimiter(1, 60, reservation_ttl_ms=100)
    now = 1_000_000
    assert limiter.try_acquire("ip|alice", now_ms=now) is True
    assert limiter.try_acquire("ip|alice", now_ms=now + 50) is False
    # A hung request cannot hold the slot forever.
    assert limiter.try_acquire("ip|alice", now_ms=now + 101) is True


def test_disabled_limiter_never_blocks_or_reserves():
    limiter = LoginAttemptLimiter(1, 0)
    for _ in range(5):
        assert limiter.try_acquire("ip|alice", now_ms=1) is True
        assert limiter.complete_failure("ip|alice", now_ms=1) == 0


@pytest.mark.parametrize(
    "web",
    [
        {
            "AUTH_MAX_FAILED_ATTEMPTS": "2",
            "AUTH_LOCKOUT_SECONDS": "60",
            "AUTH_COOKIE_SECURE": "false",
        }
    ],
    indirect=True,
)
def test_concurrent_logins_only_reserve_configured_attempts(web, monkeypatch):
    web.db.create_user("alice", hash_password("correct-password"))
    real_verify = web.verify_password
    calls = 0
    calls_lock = threading.Lock()

    def slow_verify(password, stored_hash):
        nonlocal calls
        with calls_lock:
            calls += 1
        # Hold admitted requests in verification so any racer that slipped
        # past a non-atomic pre-check would also call this.
        time.sleep(0.08)
        return real_verify(password, stored_hash)

    monkeypatch.setattr(web, "verify_password", slow_verify)
    attempts = 5
    barrier = threading.Barrier(attempts, timeout=15)

    def attempt(_index):
        session = TestClient(web.app)
        session.headers.update(CSRF_HEADERS)
        try:
            barrier.wait()
            response = session.post(
                "/api/login",
                json={"username": "alice", "password": "wrong-password"},
            )
            return response.status_code
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=attempts) as pool:
        statuses = list(pool.map(attempt, range(attempts)))
    assert calls == 2, "only two configured attempts may enter verification"
    assert statuses.count(401) == 2
    assert statuses.count(429) == 3


@pytest.mark.parametrize(
    "web",
    [{"AUTH_MAX_FAILED_ATTEMPTS": "1", "AUTH_LOCKOUT_SECONDS": "60"}],
    indirect=True,
)
def test_invalid_login_identifier_is_not_stored_in_failure_or_blocked_audit(
    web, anon_client, monkeypatch
):
    monkeypatch.setattr(web, "now_ms", lambda: 1_735_689_600_000)
    marker = "secret login marker!"
    first = anon_client.post(
        "/api/login", json={"username": marker, "password": "wrong-password"}
    )
    blocked = anon_client.post(
        "/api/login", json={"username": marker, "password": "wrong-password"}
    )
    assert first.status_code == 401
    assert blocked.status_code == 429
    rows = web.db.list_audit_logs(limit=100)
    failures = [row for row in rows if row["action"] == "auth.login.failure"]
    blocked_logs = [row for row in rows if row["action"] == "auth.login.blocked"]
    assert failures and failures[0]["target"] == "invalid"
    assert blocked_logs and blocked_logs[0]["target"] == "invalid"
    blob = "\n".join(str(row) for row in rows)
    assert "secret login marker" not in blob
    assert marker not in blob


@pytest.mark.parametrize(
    "web",
    [{"AUTH_MAX_FAILED_ATTEMPTS": "1", "AUTH_LOCKOUT_SECONDS": "3600"}],
    indirect=True,
)
def test_blocked_login_audits_are_aggregated_by_short_bucket(
    web, anon_client, monkeypatch
):
    fixed = 1_735_689_600_000  # 2025-01-01T00:00:00Z, aligned to a 60s bucket
    clock = {"now": fixed}
    monkeypatch.setattr(web, "now_ms", lambda: clock["now"])
    web.db.create_user("alice", hash_password("correct-password"))

    def attempt_wrong():
        return anon_client.post(
            "/api/login", json={"username": "alice", "password": "wrong-password"}
        )

    # One failed attempt consumes the single allowed slot; further attempts
    # are blocked.
    assert attempt_wrong().status_code == 401

    def blocked_rows():
        return web.db.list_audit_logs(action="auth.login.blocked", limit=100)

    # Three blocked attempts in the first bucket -> one row (count persisted
    # only when the bucket rolls, currently still the initial count=1).
    for _ in range(3):
        assert attempt_wrong().status_code == 429
    rows = blocked_rows()
    assert len(rows) == 1
    assert json.loads(rows[0]["detail"])["count"] == 1

    # Next bucket: rollover persists count=3 for the previous bucket, then
    # starts one new row.  A second attempt in that bucket only increments.
    clock["now"] = fixed + 61_000
    assert attempt_wrong().status_code == 429
    assert attempt_wrong().status_code == 429
    rows = blocked_rows()
    assert len(rows) == 2
    assert json.loads(rows[1]["detail"])["count"] == 3  # older row

    # Third bucket: the previous bucket's count (2) is finalized too.
    clock["now"] = fixed + 122_000
    assert attempt_wrong().status_code == 429
    rows = blocked_rows()
    counts = [json.loads(row["detail"])["count"] for row in rows]
    assert len(rows) == 3
    assert counts == [1, 2, 3]  # newest first: open bucket, then finalized
    assert all(row["success"] == 0 and row["actor"] == "anonymous" for row in rows)
