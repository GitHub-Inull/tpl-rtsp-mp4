"""Upgrade a populated database without using the current schema to seed it."""

import sqlite3
from contextlib import closing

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
