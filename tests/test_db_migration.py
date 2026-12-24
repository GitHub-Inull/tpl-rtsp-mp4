"""Upgrade a populated database without using the current schema to seed it."""

import sqlite3
from contextlib import closing

import pytest

from app.db import Database


# Frozen baseline-2026-12-17 schema. Keep independent of db.SCHEMA/MIGRATION_COLUMNS.
BASELINE = """
CREATE TABLE segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT, camera_id TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
    start_ms INTEGER NOT NULL, duration_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
    size_bytes INTEGER, mtime_ns INTEGER, video_codec TEXT, width INTEGER, height INTEGER,
    fps REAL, pix_fmt TEXT, audio_codec TEXT, audio_sample_rate INTEGER, audio_channels INTEGER,
    keyframes_ms TEXT NOT NULL DEFAULT '[]', indexed_at_ms INTEGER NOT NULL
);
CREATE INDEX idx_segments_camera_start ON segments(camera_id, start_ms);
CREATE INDEX idx_segments_camera_end ON segments(camera_id, end_ms);
CREATE TABLE events (
    id TEXT PRIMARY KEY, camera_id TEXT NOT NULL, external_id TEXT, source TEXT,
    detection_start_ms INTEGER NOT NULL, detection_end_ms INTEGER NOT NULL,
    clip_start_ms INTEGER, clip_end_ms INTEGER, clip_path TEXT,
    clip_status TEXT NOT NULL DEFAULT 'pending', clip_error TEXT, thumbnail_path TEXT,
    thumbnail_status TEXT NOT NULL DEFAULT 'pending', thumbnail_source TEXT, caption TEXT,
    caption_json TEXT, model TEXT, prompt_version TEXT, person_count INTEGER, confidence REAL,
    raw_json TEXT, created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL
);
CREATE INDEX idx_events_start ON events(detection_start_ms DESC);
CREATE UNIQUE INDEX idx_events_external ON events(camera_id, external_id) WHERE external_id IS NOT NULL;
CREATE TABLE export_jobs (
    id TEXT PRIMARY KEY, camera_id TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
    exact INTEGER NOT NULL DEFAULT 0, height INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued', progress REAL NOT NULL DEFAULT 0,
    output_path TEXT, log_path TEXT, error TEXT, created_at_ms INTEGER NOT NULL,
    started_at_ms INTEGER, finished_at_ms INTEGER
);
CREATE INDEX idx_export_jobs_status ON export_jobs(status, created_at_ms);
"""


def test_upgrade_preserves_rows_defaults_and_subsequent_writes(backend_settings):
    path = backend_settings.db_path
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(BASELINE + """
            INSERT INTO segments(camera_id,path,start_ms,duration_ms,end_ms,indexed_at_ms)
                VALUES ('camera1','old.mp4',1000,2000,3000,10);
            INSERT INTO events(id,camera_id,external_id,detection_start_ms,detection_end_ms,
                               caption,created_at_ms,updated_at_ms)
                VALUES ('event','camera1','external',1000,2000,'original',10,10);
            INSERT INTO export_jobs(id,camera_id,start_ms,end_ms,created_at_ms)
                VALUES ('job','camera1',1000,2000,10);
        """)
    db = Database(path)
    db.init()
    seg = db.get_segment("old.mp4")
    assert (seg["status"], seg["missing_count"], seg["sidecar_mtime_ns"]) == ("available", 0, None)
    assert db.latest_segment_end("camera1") == 3000
    row, = db.pending_events()
    assert (row["id"], row["caption"], row["revision"], row["retry_count"]) == ("event", "original", 1, 0)
    assert (row["caption_source"], row["caption_version"], row["event_types"]) == (None, 0, None)
    assert row["next_retry_at_ms"] is row["last_attempt_ms"] is row["failure_reason"] is None
    job = db.get_export_job("job")
    assert (job["start_ms"], job["end_ms"], job["status"]) == (1000, 2000, "queued")
    assert job["actual_start_ms"] is job["actual_end_ms"] is None

    result = db.ingest_event(dict(camera_id="camera1", external_id="external", start_ms=1100, end_ms=2200))
    assert not result["created"] and result["id"] == "event"
    db.update_export_job("job", dict(status="done", actual_start_ms=900, actual_end_ms=2100))
    db.init()
    assert db.get_event("event")["revision"] == 2
    assert db.get_event("event")["caption"] == "original"
    job = db.get_export_job("job")
    assert (job["actual_start_ms"], job["actual_end_ms"]) == (900, 2100)
    with closing(db.connect()) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_auth_tables_and_indexes_are_created_on_an_old_database(backend_settings):
    path = backend_settings.db_path
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(BASELINE)
    db = Database(path)
    db.init()

    with closing(db.connect()) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
    assert {"segments", "events", "export_jobs", "users", "auth_sessions", "audit_logs"} <= tables
    assert {
        "idx_auth_sessions_user",
        "idx_auth_sessions_expires",
        "idx_audit_logs_ts",
        "idx_audit_logs_action_ts",
        "idx_audit_logs_actor_ts",
    } <= indexes

    # users.username is unique and case-insensitive; hashes are stored as-is
    # (the database never sees a plaintext password from the API).
    alice = db.create_user("Alice", "stored-hash")
    assert alice["username"] == "Alice" and alice["last_login_ms"] is None
    assert db.count_users() == 1
    assert db.get_user_by_username("alice")["id"] == alice["id"]
    with pytest.raises(sqlite3.IntegrityError):
        db.create_user("alice", "other-hash")
    assert db.create_user("bob", "other-hash")["username"] == "bob"
    assert db.create_first_user("carol", "other-hash") is None
    assert db.count_users() == 2

    # update_user_password / update_user_last_login / delete user sessions.
    assert db.update_user_password(alice["id"], "new-hash")
    assert db.get_user(alice["id"])["password_hash"] == "new-hash"
    assert db.update_user_last_login(alice["id"])
    assert isinstance(db.get_user(alice["id"])["last_login_ms"], int)

    future = 4_000_000_000_000
    db.create_session("token-a", alice["id"], future)
    db.create_session("token-b", alice["id"], future)
    db.create_session("token-gone", alice["id"], 1)
    assert db.get_session("token-a")["username"] == "Alice"
    assert db.get_session("token-gone") is None  # expired rows are removed
    assert db.delete_user_sessions(alice["id"], keep_token_hash="token-a") == 1
    assert db.get_session("token-a") is not None
    assert db.get_session("token-b") is None
    assert db.delete_session("token-a") is True
    assert db.get_session("token-a") is None
    db.create_session("token-expired", alice["id"], 1)
    assert db.delete_expired_sessions(2) == 1

    # audit log insert/filter/pagination/delete.
    db.insert_audit_log(action="a.one", actor="Alice", target="t1", detail={"n": 1}, ts_ms=100)
    db.insert_audit_log(action="a.two", actor="Bob", target="t2", detail=None, success=False, ts_ms=200)
    db.insert_audit_log(action="a.one", actor="Alice", target="t3", detail='{"raw":true}', ts_ms=300)
    rows = db.list_audit_logs(action="a.one", actor="Alice", limit=1, offset=1)
    assert [row["target"] for row in rows] == ["t1"]
    assert db.count_audit_logs(action="a.one") == 2
    assert db.count_audit_logs(action="a.one", actor="Alice", since_ms=200) == 1
    assert db.count_audit_logs(since_ms=250, until_ms=1000) == 1
    failed = db.list_audit_logs(action="a.two")[0]
    assert failed["success"] == 0 and failed["detail"] is None
    stored = db.list_audit_logs(action="a.one", limit=1, offset=0)[0]
    assert stored["detail"] == '{"raw":true}'
    assert db.delete_audit_logs_older_than(250) == 2
    assert db.count_audit_logs() == 1

    # Deleting a user also removes their sessions.
    db.create_session("bob-session", db.get_user_by_username("bob")["id"], future)
    assert db.delete_user(db.get_user_by_username("bob")["id"]) is True
    assert db.get_user_by_username("bob") is None
    assert db.get_session("bob-session") is None
