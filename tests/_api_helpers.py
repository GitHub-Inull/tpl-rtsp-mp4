"""Fresh app.web globals per test, without starting background queue consumers.

The default ``client`` fixture authenticates as a test user because all Web
pages/APIs except the documented public endpoints now require a session.
Use ``anon_client`` (CSRF header, no user) or ``raw_client`` (no headers) for
setup/login/CSRF tests.
"""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
START = 1735689600100  # 2025-01-01T00:00:00.100Z
WINDOW = {"start": START, "end": START + 700}

TEST_USERNAME = "test-admin"
TEST_PASSWORD = "test-password-123"  # test-only value, never a real credential
CSRF_HEADERS = {"X-Requested-With": "XMLHttpRequest"}


@pytest.fixture
def web(tmp_path, monkeypatch, request):
    from dataclasses import fields
    from app.config import Settings

    for key in {f.name.upper() for f in fields(Settings)} | {'WEB_HOST', 'WEB_PORT'}:
        monkeypatch.delenv(key, raising=False)
    env = dict(DATA_DIR=str(tmp_path), APP_ROLE="web", CAMERA_ID="camera1", API_TOKEN="",
               RTSP_URL="", EVENT_CLIP_ENABLED="true", PLAYBACK_TRANSCODE="true",
               TRANSCODE_HEIGHT="540", RECORDER_STATUS_MAX_AGE_SECONDS="15",
               RECORDER_MAX_WRITE_AGE_SECONDS="30", INDEX_ON_START="true")
    env.update(getattr(request, "param", {}))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # Avoid reload(): another test may already hold references to app.web.
    spec = spec_from_file_location("app.web", ROOT / "app/web.py")
    module = module_from_spec(spec)
    # Pydantic resolves postponed annotations via the model's module name.
    import sys
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert module.settings.db_path == tmp_path / "app.db"
    return module


@pytest.fixture
def raw_client(web):
    """Unauthenticated client with no CSRF header (for 403/401 tests)."""
    session = TestClient(web.app)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def anon_client(web):
    """Client that sends the CSRF header but has no session/user."""
    session = TestClient(web.app)
    session.headers.update(CSRF_HEADERS)
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client(web):
    """Default API client: first-run setup performed and logged in."""
    # Self-contained on purpose: tests import this fixture directly from
    # _api_helpers, and pytest only resolves dependencies of the fixture in
    # the same module if they are imported too.
    session = TestClient(web.app)
    session.headers.update(CSRF_HEADERS)
    try:
        response = session.post(
            "/api/setup", json={"username": TEST_USERNAME, "password": TEST_PASSWORD}
        )
        assert response.status_code == 200, response.text
        yield session
    finally:
        session.close()
