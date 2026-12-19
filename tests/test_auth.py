"""Authentication, sessions, CSRF and path-protection tests."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from app.auth import (
    PBKDF2_ITERATIONS,
    LoginAttemptLimiter,
    generate_session_token,
    hash_password,
    hash_session_token,
    verify_password,
)
from app.utils import now_ms
from _api_helpers import (
    CSRF_HEADERS,
    WINDOW,
    anon_client,
    client,
    raw_client,
    web,
)


# ---- helpers ------------------------------------------------------------


def _new_client(web, *, csrf: bool = True) -> TestClient:
    session = TestClient(web.app)
    if csrf:
        session.headers.update(CSRF_HEADERS)
    return session


def _create_user(web, username="alice", password="correct-password"):
    return web.db.create_user(username, hash_password(password))


# ---- password hashing / limiter units ----------------------------------


def test_password_hash_is_salted_pbkdf2_and_verifies():
    first = hash_password("secret-password")
    second = hash_password("secret-password")
    assert first != second
    assert first.startswith(f"pbkdf2_sha256${PBKDF2_ITERATIONS}$")
    assert verify_password("secret-password", first)
    assert verify_password("secret-password", second)
    assert not verify_password("wrong-password", first)
    assert not verify_password("secret-password", "not-a-hash")
    assert not verify_password("secret-password", "pbkdf2_sha256$garbage$00$00")
    assert len(hash_session_token("token")) == 64
    assert hash_session_token("token") != "token"


def test_login_limiter_window_and_disabled_mode():
    limiter = LoginAttemptLimiter(2, 60)
    now = 1_000_000
    assert not limiter.is_blocked("ip|alice", now_ms=now)
    limiter.record_failure("ip|alice", now_ms=now)
    assert not limiter.is_blocked("ip|alice", now_ms=now)
    limiter.record_failure("ip|alice", now_ms=now)
    assert limiter.is_blocked("ip|alice", now_ms=now)
    # Sliding window: after lockout_seconds both failures fall out.
    assert not limiter.is_blocked("ip|alice", now_ms=now + 60_001)
    limiter.record_failure("ip|alice", now_ms=now + 60_001)
    limiter.reset("ip|alice")
    assert not limiter.is_blocked("ip|alice", now_ms=now + 60_001)

    disabled = LoginAttemptLimiter(1, 0)
    for _ in range(10):
        disabled.record_failure("ip|bob")
    assert not disabled.is_blocked("ip|bob")


# ---- setup / status -----------------------------------------------------


def test_auth_status_before_setup(anon_client):
    assert anon_client.get("/api/auth/status").json() == {
        "setup_required": True,
        "authenticated": False,
        "username": None,
    }


def test_setup_creates_first_user_sets_cookie_and_blocks_repeat(web, anon_client):
    response = anon_client.post(
        "/api/setup", json={"username": "admin", "password": "admin-password-1"}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    user = body["user"]
    assert set(user) == {"id", "username", "created_at_ms", "last_login_ms"}
    assert user["username"] == "admin"
    assert isinstance(user["id"], int) and isinstance(user["created_at_ms"], int)
    assert isinstance(user["last_login_ms"], int)

    cookie = response.headers.get("set-cookie", "")
    lowered = cookie.lower()
    assert cookie.startswith("tpl_session=")
    for attribute in ("httponly", "samesite=lax", "path=/", "max-age=604800"):
        assert attribute in lowered
    assert "secure" not in lowered

    row = web.db.get_user_by_username("admin")
    assert row["password_hash"] != "admin-password-1"
    assert row["password_hash"].startswith(f"pbkdf2_sha256${PBKDF2_ITERATIONS}$")
    assert verify_password("admin-password-1", row["password_hash"])

    status = anon_client.get("/api/auth/status").json()
    assert status == {
        "setup_required": False,
        "authenticated": True,
        "username": "admin",
    }
    assert anon_client.get("/api/me").json()["user"]["username"] == "admin"

    again = anon_client.post(
        "/api/setup", json={"username": "other", "password": "other-password-2"}
    )
    assert again.status_code == 409
    assert web.db.count_users() == 1
    assert anon_client.get("/api/users").json()["total"] == 1


@pytest.mark.parametrize(
    "body",
    [
        {"username": "ab", "password": "long-enough-password"},
        {"username": "bad name", "password": "long-enough-password"},
        {"username": "admin", "password": "short"},
        {"username": "admin", "password": "x" * 201},
    ],
)
def test_setup_rejects_invalid_credentials(web, anon_client, body):
    response = anon_client.post("/api/setup", json=body)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], str)
    assert web.db.count_users() == 0
    assert "set-cookie" not in response.headers


def test_concurrent_setup_only_one_user_is_created(web):
    attempts = 4
    barrier = Barrier(attempts, timeout=15)

    def attempt(index):
        session = _new_client(web)
        try:
            barrier.wait()
            response = session.post(
                "/api/setup",
                json={"username": f"admin{index}", "password": "concurrent-password"},
            )
            return response.status_code
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=attempts) as pool:
        statuses = list(pool.map(attempt, range(attempts)))
    assert sorted(statuses) == [200, 409, 409, 409]
    assert web.db.count_users() == 1
    assert len(web.db.list_users()) == 1
    conn = web.db.connect()
    try:
        sessions = conn.execute(
            "SELECT COUNT(*) AS n FROM auth_sessions"
        ).fetchone()["n"]
    finally:
        conn.close()
    assert sessions == 1


# ---- login / logout -----------------------------------------------------


def test_login_success_and_generic_failures(web, anon_client):
    created = _create_user(web, "alice", "correct-password")
    wrong = anon_client.post(
        "/api/login", json={"username": "alice", "password": "wrong-password"}
    )
    unknown = anon_client.post(
        "/api/login", json={"username": "ghost", "password": "wrong-password"}
    )
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert wrong.json() == {"detail": "invalid username or password"}

    success = anon_client.post(
        "/api/login", json={"username": "alice", "password": "correct-password"}
    )
    assert success.status_code == 200, success.text
    user = success.json()["user"]
    assert user["username"] == "alice" and user["id"] == created["id"]
    assert "password_hash" not in success.json()["user"]
    assert "password" not in success.text
    assert anon_client.get("/api/me").json()["user"]["username"] == "alice"
    stored = web.db.get_user(created["id"])
    assert isinstance(stored["last_login_ms"], int)


def test_login_is_case_insensitive_but_password_is_not(web, anon_client):
    _create_user(web, "Alice", "correct-password")
    assert (
        anon_client.post(
            "/api/login", json={"username": "alice", "password": "correct-password"}
        ).status_code
        == 200
    )
    assert (
        anon_client.post(
            "/api/login", json={"username": "ALICE", "password": "CORRECT-password"}
        ).status_code
        == 401
    )


@pytest.mark.parametrize(
    "web",
    [{"AUTH_MAX_FAILED_ATTEMPTS": "2", "AUTH_LOCKOUT_SECONDS": "60"}],
    indirect=True,
)
def test_login_rate_limit_and_audit(web, anon_client, monkeypatch):
    # Fix the clock so both blocked attempts fall in the same audit bucket.
    monkeypatch.setattr(web, "now_ms", lambda: 1_735_689_600_000)
    _create_user(web, "alice", "correct-password")
    for _ in range(2):
        response = anon_client.post(
            "/api/login", json={"username": "alice", "password": "wrong-password"}
        )
        assert response.status_code == 401
    blocked = anon_client.post(
        "/api/login", json={"username": "alice", "password": "wrong-password"}
    )
    assert blocked.status_code == 429
    still_blocked = anon_client.post(
        "/api/login", json={"username": "alice", "password": "correct-password"}
    )
    assert still_blocked.status_code == 429

    rows = web.db.list_audit_logs(limit=100)
    actions = [entry["action"] for entry in rows]
    assert actions.count("auth.login.failure") == 2
    # Two blocked attempts in the same short bucket are aggregated into one
    # row; only that first row is written immediately (the count is finalized
    # when the bucket rolls over).
    blocked_logs = [entry for entry in rows if entry["action"] == "auth.login.blocked"]
    assert len(blocked_logs) == 1
    assert blocked_logs[0]["success"] == 0
    assert blocked_logs[0]["actor"] == "anonymous"


@pytest.mark.parametrize(
    "web",
    [{"AUTH_MAX_FAILED_ATTEMPTS": "2", "AUTH_LOCKOUT_SECONDS": "60"}],
    indirect=True,
)
def test_login_success_resets_failure_counter(web, anon_client):
    _create_user(web, "alice", "correct-password")
    bad = anon_client.post(
        "/api/login", json={"username": "alice", "password": "wrong-password"}
    )
    assert bad.status_code == 401
    good = anon_client.post(
        "/api/login", json={"username": "alice", "password": "correct-password"}
    )
    assert good.status_code == 200
    # One more failure must not immediately lock the key.
    bad_again = anon_client.post(
        "/api/login", json={"username": "alice", "password": "wrong-password"}
    )
    assert bad_again.status_code == 401
    good_again = anon_client.post(
        "/api/login", json={"username": "alice", "password": "correct-password"}
    )
    assert good_again.status_code == 200


@pytest.mark.parametrize(
    "web",
    [{"AUTH_MAX_FAILED_ATTEMPTS": "1", "AUTH_LOCKOUT_SECONDS": "0"}],
    indirect=True,
)
def test_lockout_can_be_disabled(web, anon_client):
    _create_user(web, "alice", "correct-password")
    for _ in range(3):
        response = anon_client.post(
            "/api/login", json={"username": "alice", "password": "wrong-password"}
        )
        assert response.status_code == 401
    response = anon_client.post(
        "/api/login", json={"username": "alice", "password": "correct-password"}
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    "web", [{"AUTH_SESSION_TTL_SECONDS": "300"}], indirect=True
)
def test_cookie_max_age_uses_configured_ttl(web, anon_client):
    response = anon_client.post(
        "/api/setup", json={"username": "admin", "password": "admin-password-1"}
    )
    assert response.status_code == 200
    assert "max-age=300" in response.headers.get("set-cookie", "").lower()


@pytest.mark.parametrize(
    "web", [{"AUTH_COOKIE_SECURE": "true"}], indirect=True
)
def test_cookie_secure_attribute_is_configured(web, anon_client):
    response = anon_client.post(
        "/api/setup", json={"username": "admin", "password": "admin-password-1"}
    )
    assert response.status_code == 200
    cookie = response.headers.get("set-cookie", "").lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie


def test_logout_deletes_session_and_clears_cookie(web, anon_client):
    setup = anon_client.post(
        "/api/setup", json={"username": "admin", "password": "admin-password-1"}
    )
    assert setup.status_code == 200
    token = anon_client.cookies.get("tpl_session")
    assert token
    assert anon_client.get("/api/me").status_code == 200

    logout = anon_client.post("/api/logout")
    assert logout.status_code == 200 and logout.json() == {"ok": True}
    cookie = logout.headers.get("set-cookie", "").lower()
    assert "tpl_session=" in cookie and "max-age=0" in cookie
    assert anon_client.get("/api/me").status_code == 401
    assert web.db.get_session(hash_session_token(token)) is None

    # Logout is public and idempotent even without a session.
    again = anon_client.post("/api/logout")
    assert again.status_code == 200 and again.json() == {"ok": True}


def test_session_token_is_only_stored_as_sha256(web, anon_client):
    setup = anon_client.post(
        "/api/setup", json={"username": "admin", "password": "admin-password-1"}
    )
    assert setup.status_code == 200
    token = anon_client.cookies.get("tpl_session")
    assert token and len(token) > 30
    token_hash = hash_session_token(token)
    session = web.db.get_session(token_hash)
    assert session is not None and session["username"] == "admin"
    conn = web.db.connect()
    try:
        rows = conn.execute("SELECT token_hash FROM auth_sessions").fetchall()
    finally:
        conn.close()
    assert [row["token_hash"] for row in rows] == [token_hash]
    assert token not in [row["token_hash"] for row in rows]


def test_expired_session_is_rejected_and_cookie_is_cleared(web, anon_client):
    user = _create_user(web, "alice", "correct-password")
    token = generate_session_token()
    token_hash = hash_session_token(token)
    web.db.create_session(token_hash, user["id"], now_ms() - 1)
    response = anon_client.get(
        "/api/me", headers={"Cookie": f"tpl_session={token}"}
    )
    assert response.status_code == 401
    cookie = response.headers.get("set-cookie", "").lower()
    assert "tpl_session=" in cookie and "max-age=0" in cookie
    assert web.db.get_session(token_hash) is None


def test_unknown_session_cookie_is_rejected_and_cleared(web, anon_client):
    response = anon_client.get(
        "/api/auth/status", headers={"Cookie": "tpl_session=not-a-real-token"}
    )
    assert response.status_code == 200
    assert response.json() == {
        "setup_required": True,
        "authenticated": False,
        "username": None,
    }
    assert "max-age=0" in response.headers.get("set-cookie", "").lower()


# ---- CSRF ---------------------------------------------------------------


def test_csrf_required_for_setup_login_logout_and_user_management(web, raw_client):
    body = {"username": "admin", "password": "admin-password-1"}
    assert raw_client.post("/api/setup", json=body).status_code == 403
    assert web.db.count_users() == 0

    # Authenticate with the marker, then omit it on protected mutations.
    created = _create_user(web, "alice", "correct-password")
    login = raw_client.post(
        "/api/login",
        json={"username": "alice", "password": "correct-password"},
        headers=CSRF_HEADERS,
    )
    assert login.status_code == 200
    assert raw_client.get("/api/me").status_code == 200
    assert raw_client.post("/api/logout").status_code == 403
    # The failed CSRF request must not revoke the valid session.
    assert raw_client.get("/api/me").status_code == 200
    assert raw_client.post("/api/users", json={"username": "bob", "password": "bob-password-1"}).status_code == 403
    assert raw_client.post("/api/logout", headers=CSRF_HEADERS).status_code == 200
    assert raw_client.get("/api/me").status_code == 401
    assert created["id"] == web.db.get_user_by_username("alice")["id"]


@pytest.mark.parametrize("header", [None, "", "xmlhttprequest", "XMLHttpRequest, XMLHttpRequest"])
def test_csrf_rejects_missing_or_incorrect_header(web, raw_client, header):
    _create_user(web, "alice", "correct-password")
    headers = {} if header is None else {"X-Requested-With": header}
    response = raw_client.post(
        "/api/login",
        json={"username": "alice", "password": "correct-password"},
        headers=headers,
    )
    assert response.status_code == 403


def test_csrf_check_runs_before_session_gate(web, raw_client):
    # State-changing requests without the marker are 403 even when the path
    # would also be protected by a session.
    assert raw_client.post("/api/rescan").status_code == 403
    assert raw_client.post("/api/rescan", headers=CSRF_HEADERS).status_code == 401


@pytest.mark.parametrize(
    "web", [{"API_TOKEN": "test-only-token"}], indirect=True
)
def test_event_ingest_is_exempt_from_session_and_csrf(web, raw_client):
    response = raw_client.post(
        "/api/events",
        json=WINDOW,
        headers={"Authorization": "Bearer test-only-token"},
    )
    assert response.status_code == 200, response.text
    # GET /api/events remains protected; the API token is not a session.
    assert raw_client.get(
        "/api/events", headers={"Authorization": "Bearer test-only-token"}
    ).status_code == 401
    # Only the exact method+path is exempt from the CSRF marker.
    assert raw_client.post("/api/events/", json=WINDOW).status_code == 403
    assert raw_client.post(
        "/api/events/",
        json=WINDOW,
        headers={**CSRF_HEADERS, "Authorization": "Bearer test-only-token"},
    ).status_code == 401
    # A wrong token is still rejected, with or without the CSRF marker.
    assert raw_client.post(
        "/api/events", json=WINDOW, headers={"Authorization": "Bearer wrong"}
    ).status_code == 401


# ---- session-gated paths ------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/api",
        "/api/info",
        "/api/status",
        "/api/coverage",
        "/api/events",
        "/api/events/missing",
        "/api/events/missing/thumbnail",
        "/api/events/missing/clip",
        "/api/segments",
        "/api/segments/1/thumbnail",
        "/api/exports",
        "/api/exports/missing/download",
        "/api/play/missing",
        "/api/live",
        "/api/users",
        "/api/me",
        "/api/audit-logs",
        "/hls/missing/index.m3u8",
        "/live/missing/index.m3u8",
    ],
)
def test_protected_api_returns_401_json(raw_client, path):
    response = raw_client.get(path)
    assert response.status_code == 401, path
    assert isinstance(response.json().get("detail"), str)


@pytest.mark.parametrize("path", ["/", "/docs", "/redoc", "/openapi.json"])
def test_unauthenticated_pages_redirect_to_login(raw_client, path):
    response = raw_client.get(path, follow_redirects=False)
    assert response.status_code == 302
    assert response.headers.get("location") == "/login"


@pytest.mark.parametrize(
    "path",
    ["/api/health/", "/api/health//", "/api//health", "/api/auth/status/", "/api/events/"],
)
def test_public_api_paths_are_exact(raw_client, path):
    response = raw_client.get(path)
    assert response.status_code != 200, path
    assert response.status_code in {302, 401, 404, 307}


@pytest.mark.parametrize(
    "path,expected", [("/API/HEALTH", 302), ("/Api/Health", 302), ("/api/Health", 401)]
)
def test_public_path_matching_is_case_sensitive(raw_client, path, expected):
    response = raw_client.get(path, follow_redirects=False)
    assert response.status_code == expected
    if expected == 302:
        assert response.headers.get("location") == "/login"


@pytest.mark.parametrize(
    "method,path,expected",
    [
        ("GET", "/api/health", True),
        ("GET", "/api/health/", False),
        ("GET", "/api//health", False),
        ("GET", "/API/HEALTH", False),
        ("GET", "/api/auth/status", True),
        ("POST", "/api/auth/status", False),
        ("GET", "/login", True),
        ("POST", "/login", False),
        ("GET", "/static/app.js", True),
        ("GET", "/static/hls.min.js", True),
        ("GET", "/static/../api/info", False),
        ("GET", "/static/..%2fapi%2finfo", False),
        ("GET", "/static//app.js", False),
        ("GET", r"/static\..\api\info", False),
        ("GET", "/static/", False),
        ("POST", "/api/setup", True),
        ("POST", "/api/login", True),
        ("POST", "/api/logout", True),
        ("POST", "/api/events", True),
        ("GET", "/api/events", False),
        ("DELETE", "/api/events", False),
        ("POST", "/api/events/", False),
    ],
)
def test_public_path_classification(web, method, path, expected):
    assert web._is_public_request(method, path) is expected


def test_public_endpoints_without_session(raw_client):
    assert raw_client.get("/api/health").status_code == 200
    assert raw_client.get("/api/auth/status").status_code == 200
    assert raw_client.get("/login").status_code == 200
    assert raw_client.get("/static/app.js").status_code == 200
    assert raw_client.get("/favicon.ico").status_code in {200, 204, 404}


def test_authenticated_users_can_reach_pages_and_info(client):
    assert client.get("/api/info").status_code == 200
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/").status_code == 200


# ---- self-service account -----------------------------------------------


def test_me_shape(client):
    response = client.get("/api/me")
    assert response.status_code == 200
    user = response.json()["user"]
    assert set(user) == {"id", "username", "created_at_ms", "last_login_ms"}
    assert user["username"] == "test-admin"


def test_password_change_requires_current_password_and_validates_new(client, web):
    wrong = client.post(
        "/api/me/password",
        json={"current_password": "wrong-current", "new_password": "new-password-1"},
    )
    assert wrong.status_code == 400
    short = client.post(
        "/api/me/password",
        json={"current_password": "test-password-123", "new_password": "short"},
    )
    assert short.status_code == 422
    # Failed attempts must not change the password.
    assert verify_password(
        "test-password-123", web.db.get_user_by_username("test-admin")["password_hash"]
    )


def test_password_change_keeps_current_session_and_revokes_others(client, web):
    second = _new_client(web)
    try:
        login = second.post(
            "/api/login",
            json={"username": "test-admin", "password": "test-password-123"},
        )
        assert login.status_code == 200
        assert second.get("/api/me").status_code == 200

        changed = client.post(
            "/api/me/password",
            json={
                "current_password": "test-password-123",
                "new_password": "new-password-456",
            },
        )
        assert changed.status_code == 200 and changed.json() == {"ok": True}
        # Current session remains valid, every other one is revoked.
        assert client.get("/api/me").status_code == 200
        assert second.get("/api/me").status_code == 401

        old_login = second.post(
            "/api/login",
            json={"username": "test-admin", "password": "test-password-123"},
        )
        assert old_login.status_code == 401
        new_login = second.post(
            "/api/login",
            json={"username": "test-admin", "password": "new-password-456"},
        )
        assert new_login.status_code == 200
        assert verify_password(
            "new-password-456",
            web.db.get_user_by_username("test-admin")["password_hash"],
        )
    finally:
        second.close()


def test_invalid_session_cookie_on_public_endpoint_is_cleared(web, raw_client):
    response = raw_client.get(
        "/api/health", headers={"Cookie": "tpl_session=expired-or-bogus"}
    )
    assert response.status_code == 200
    assert "max-age=0" in response.headers.get("set-cookie", "").lower()


# ---- reserved audit identities (L1) ------------------------------------


@pytest.mark.parametrize(
    "username", ["anonymous", "Anonymous", "api-token", "API-TOKEN"]
)
def test_reserved_usernames_rejected_for_setup(web, anon_client, username):
    response = anon_client.post(
        "/api/setup", json={"username": username, "password": "long-enough-password"}
    )
    assert response.status_code == 422
    assert web.db.count_users() == 0


@pytest.mark.parametrize(
    "username", ["anonymous", "Anonymous", "api-token", "API-TOKEN"]
)
def test_reserved_usernames_rejected_for_user_create(client, username):
    response = client.post(
        "/api/users", json={"username": username, "password": "long-enough-password"}
    )
    assert response.status_code == 422
    assert client.get("/api/users").json()["total"] == 1


def test_legacy_reserved_account_session_is_rejected(web, raw_client):
    # A namespaced legacy row (e.g. created before the reserved-name rule) must
    # not authenticate as the anonymous/device audit identity.
    user = _create_user(web, "anonymous", "secret-password")
    token = generate_session_token()
    web.db.create_session(
        hash_session_token(token), user["id"], now_ms() + 3_600_000
    )
    response = raw_client.get(
        "/api/me", headers={"Cookie": f"tpl_session={token}"}
    )
    assert response.status_code == 401
    assert "max-age=0" in response.headers.get("set-cookie", "").lower()


# ---- ASGI root_path consistency (M3) -----------------------------------


def _prefixed_client(web, *, csrf=True) -> TestClient:
    session = TestClient(
        web.app, base_url="http://testserver/prefix", root_path="/prefix"
    )
    if csrf:
        session.headers.update(CSRF_HEADERS)
    return session


def test_root_path_uses_effective_route_path_for_auth_csrf_and_audit(web):
    session = _prefixed_client(web)
    try:
        # These would be misclassified if the middleware used scope["path"]
        # directly (which includes /prefix while the router strips it).
        assert session.get("/api/health").status_code == 200
        assert session.get("/api/auth/status").json()["setup_required"] is True
        assert session.get("/api/me").status_code == 401

        redirect = session.get("/", follow_redirects=False)
        assert redirect.status_code == 302
        assert redirect.headers["location"] == "/prefix/login"

        setup = session.post(
            "/api/setup", json={"username": "admin", "password": "admin-password-1"}
        )
        assert setup.status_code == 200, setup.text
        assert session.get("/api/me").status_code == 200
        assert session.get("/static/app.js").status_code == 200

        assert session.get("/api/events", params={"audit": "1"}).status_code == 200
        assert web.db.count_audit_logs(action="event.list") == 1
        # Quiet list polling under the prefix remains unaudited.
        assert session.get("/api/events").status_code == 200
        assert web.db.count_audit_logs(action="event.list") == 1
    finally:
        session.close()


@pytest.mark.parametrize(
    "web", [{"API_TOKEN": "test-only-token"}], indirect=True
)
def test_root_path_keeps_device_ingest_and_protected_post_semantics(web):
    # No CSRF header on this client: the exact POST /api/events path is still
    # exempt, while other state-changing paths require the marker.
    session = TestClient(
        web.app, base_url="http://testserver/prefix", root_path="/prefix"
    )
    try:
        ingest = session.post(
            "/api/events",
            json=WINDOW,
            headers={"Authorization": "Bearer test-only-token"},
        )
        assert ingest.status_code == 200, ingest.text
        assert web.db.count_audit_logs(action="event.ingest") == 1

        assert (
            session.post(
                "/api/login", json={"username": "admin", "password": "password-1"}
            ).status_code
            == 403
        )
        assert session.post("/api/rescan", headers=CSRF_HEADERS).status_code == 401
    finally:
        session.close()


# ---- FastAPI validation errors must not echo input (L2) ----------------


def test_validation_errors_do_not_echo_submitted_input(anon_client):
    secret = "SYNTHETIC-INPUT-SECRET-123"

    response = anon_client.post(
        "/api/login",
        json={"username": {"nested": secret}, "password": secret},
    )
    assert response.status_code == 422
    assert secret not in response.text
    detail = response.json()["detail"]
    assert isinstance(detail, list) and detail
    for item in detail:
        assert set(item) <= {"loc", "msg", "type"}
        assert "input" not in item and "ctx" not in item

    invalid_json = anon_client.post(
        "/api/login",
        content=('{"username": "' + secret + '", "password":').encode(),
        headers={"Content-Type": "application/json"},
    )
    assert invalid_json.status_code == 422
    assert secret not in invalid_json.text

