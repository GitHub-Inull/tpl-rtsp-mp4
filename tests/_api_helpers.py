"""Fresh app.web globals per test, without starting background queue consumers."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
START = 1735689600100  # 2025-01-01T00:00:00.100Z
WINDOW = {"start": START, "end": START + 700}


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
def client(web):
    # Entering TestClient as a context manager would run the ASGI lifespan.
    session = TestClient(web.app)
    try:
        yield session
    finally:
        session.close()
