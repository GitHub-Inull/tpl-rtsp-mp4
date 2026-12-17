"""Shared fixtures are opt-in: other test suites can supply their own environment."""

import sys
from dataclasses import fields
from pathlib import Path

import pytest

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


@pytest.fixture
def backend_env(tmp_path, monkeypatch):
    from app.config import Settings

    # Do not inherit a developer's DB_PATH, media directories or recording options.
    for name in {f.name.upper() for f in fields(Settings)} | {"APP_ROLE", "WEB_HOST", "WEB_PORT"}:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def backend_settings(backend_env, monkeypatch):
    from app.config import ensure_directories, load_settings

    monkeypatch.setenv("EVENT_RETRY_BASE_SECONDS", "0")
    monkeypatch.setenv("EVENT_RETRY_MAX_SECONDS", "0")
    monkeypatch.setenv("INDEX_STABLE_SECONDS", "2")
    settings = load_settings()
    ensure_directories(settings)
    return settings


@pytest.fixture
def backend_db(backend_settings):
    from app.db import Database

    db = Database(backend_settings.db_path)
    db.init()
    return db
