from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .utils import now_ms

SCHEMA = """
CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    start_ms INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    size_bytes INTEGER,
    mtime_ns INTEGER,
    video_codec TEXT,
    width INTEGER,
    height INTEGER,
    fps REAL,
    pix_fmt TEXT,
    audio_codec TEXT,
    audio_sample_rate INTEGER,
    audio_channels INTEGER,
    keyframes_ms TEXT NOT NULL DEFAULT '[]',
    indexed_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_segments_camera_start
    ON segments(camera_id, start_ms);
CREATE INDEX IF NOT EXISTS idx_segments_camera_end
    ON segments(camera_id, end_ms);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    camera_id TEXT NOT NULL,
    external_id TEXT,
    source TEXT,
    detection_start_ms INTEGER NOT NULL,
    detection_end_ms INTEGER NOT NULL,
    clip_start_ms INTEGER,
    clip_end_ms INTEGER,
    clip_path TEXT,
    clip_status TEXT NOT NULL DEFAULT 'pending',
    clip_error TEXT,
    thumbnail_path TEXT,
    thumbnail_status TEXT NOT NULL DEFAULT 'pending',
    thumbnail_source TEXT,
    caption TEXT,
    caption_json TEXT,
    model TEXT,
    prompt_version TEXT,
    person_count INTEGER,
    confidence REAL,
    raw_json TEXT,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_start
    ON events(detection_start_ms DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_external
    ON events(camera_id, external_id)
    WHERE external_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS export_jobs (
    id TEXT PRIMARY KEY,
    camera_id TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    exact INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued',
    progress REAL NOT NULL DEFAULT 0,
    output_path TEXT,
    log_path TEXT,
    error TEXT,
    created_at_ms INTEGER NOT NULL,
    started_at_ms INTEGER,
    finished_at_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_export_jobs_status
    ON export_jobs(status, created_at_ms);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    # ---- segments -----------------------------------------------------

    def upsert_segment(self, data: dict[str, Any]) -> int:
        conn = self.connect()
        try:
            conn.execute(
                """
                INSERT INTO segments (
                    camera_id, path, start_ms, duration_ms, end_ms, size_bytes,
                    mtime_ns, video_codec, width, height, fps, pix_fmt,
                    audio_codec, audio_sample_rate, audio_channels,
                    keyframes_ms, indexed_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    camera_id = excluded.camera_id,
                    start_ms = excluded.start_ms,
                    duration_ms = excluded.duration_ms,
                    end_ms = excluded.end_ms,
                    size_bytes = excluded.size_bytes,
                    mtime_ns = excluded.mtime_ns,
                    video_codec = excluded.video_codec,
                    width = excluded.width,
                    height = excluded.height,
                    fps = excluded.fps,
                    pix_fmt = excluded.pix_fmt,
                    audio_codec = excluded.audio_codec,
                    audio_sample_rate = excluded.audio_sample_rate,
                    audio_channels = excluded.audio_channels,
                    keyframes_ms = excluded.keyframes_ms,
                    indexed_at_ms = excluded.indexed_at_ms
                """,
                (
                    data["camera_id"],
                    data["path"],
                    data["start_ms"],
                    data["duration_ms"],
                    data["end_ms"],
                    data.get("size_bytes"),
                    data.get("mtime_ns"),
                    data.get("video_codec"),
                    data.get("width"),
                    data.get("height"),
                    data.get("fps"),
                    data.get("pix_fmt"),
                    data.get("audio_codec"),
                    data.get("audio_sample_rate"),
                    data.get("audio_channels"),
                    data.get("keyframes_ms", "[]"),
                    data.get("indexed_at_ms", now_ms()),
                ),
            )
            row = conn.execute("SELECT id FROM segments WHERE path = ?", (data["path"],)).fetchone()
            conn.commit()
            return int(row["id"])
        finally:
            conn.close()

    def get_segment(self, path: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM segments WHERE path = ?", (path,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def segments_overlapping(self, camera_id: str, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM segments
                WHERE camera_id = ? AND end_ms > ? AND start_ms < ?
                ORDER BY start_ms ASC
                """,
                (camera_id, start_ms, end_ms),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def latest_segment_end(self, camera_id: str) -> int | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT MAX(end_ms) AS end_ms FROM segments WHERE camera_id = ?",
                (camera_id,),
            ).fetchone()
            if not row or row["end_ms"] is None:
                return None
            return int(row["end_ms"])
        finally:
            conn.close()

    def list_segments(self, camera_id: str, limit: int = 2000) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM segments WHERE camera_id = ? ORDER BY start_ms DESC LIMIT ?",
                (camera_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ---- events -------------------------------------------------------

    def find_event_by_external(self, camera_id: str, external_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM events WHERE camera_id = ? AND external_id = ?",
                (camera_id, external_id),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def insert_event(self, data: dict[str, Any]) -> str:
        conn = self.connect()
        try:
            conn.execute(
                """
                INSERT INTO events (
                    id, camera_id, external_id, source,
                    detection_start_ms, detection_end_ms, clip_start_ms, clip_end_ms,
                    clip_path, clip_status, clip_error,
                    thumbnail_path, thumbnail_status, thumbnail_source,
                    caption, caption_json, model, prompt_version,
                    person_count, confidence, raw_json,
                    created_at_ms, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data["id"],
                    data["camera_id"],
                    data.get("external_id"),
                    data.get("source"),
                    data["detection_start_ms"],
                    data["detection_end_ms"],
                    data.get("clip_start_ms", data["detection_start_ms"]),
                    data.get("clip_end_ms", data["detection_end_ms"]),
                    data.get("clip_path"),
                    data.get("clip_status", "pending"),
                    data.get("clip_error"),
                    data.get("thumbnail_path"),
                    data.get("thumbnail_status", "pending"),
                    data.get("thumbnail_source"),
                    data.get("caption"),
                    data.get("caption_json"),
                    data.get("model"),
                    data.get("prompt_version"),
                    data.get("person_count"),
                    data.get("confidence"),
                    data.get("raw_json"),
                    data.get("created_at_ms", now_ms()),
                    data.get("updated_at_ms", now_ms()),
                ),
            )
            conn.commit()
            return str(data["id"])
        finally:
            conn.close()

    _EVENT_UPDATABLE = {
        "external_id",
        "source",
        "detection_start_ms",
        "detection_end_ms",
        "clip_start_ms",
        "clip_end_ms",
        "clip_path",
        "clip_status",
        "clip_error",
        "thumbnail_path",
        "thumbnail_status",
        "thumbnail_source",
        "caption",
        "caption_json",
        "model",
        "prompt_version",
        "person_count",
        "confidence",
        "raw_json",
        "updated_at_ms",
    }

    def update_event(self, event_id: str, fields: dict[str, Any]) -> None:
        updates = []
        values: list[Any] = []
        for key, value in fields.items():
            if key not in self._EVENT_UPDATABLE:
                continue
            updates.append(f"{key} = ?")
            values.append(value)
        if not updates:
            return
        values.append(now_ms())
        updates.append("updated_at_ms = ?")
        values.append(event_id)
        conn = self.connect()
        try:
            conn.execute(
                f"UPDATE events SET {', '.join(updates)} WHERE id = ?",
                values,
            )
            conn.commit()
        finally:
            conn.close()

    def list_events(
        self,
        limit: int = 100,
        offset: int = 0,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            params: list[Any] = []
            where = ""
            if query:
                where = "WHERE caption LIKE ? OR external_id LIKE ?"
                params.extend([f"%{query}%", f"%{query}%"])
            params.extend([limit, offset])
            rows = conn.execute(
                f"""
                SELECT * FROM events
                {where}
                ORDER BY detection_start_ms DESC
                LIMIT ? OFFSET ?
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def pending_events(self, limit: int = 100) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM events
                WHERE clip_status = 'pending' OR thumbnail_status = 'pending'
                ORDER BY detection_start_ms ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ---- exports ------------------------------------------------------

    def create_export_job(self, data: dict[str, Any]) -> str:
        conn = self.connect()
        try:
            conn.execute(
                """
                INSERT INTO export_jobs (
                    id, camera_id, start_ms, end_ms, exact, height, status,
                    progress, output_path, log_path, error, created_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?, NULL, ?)
                """,
                (
                    data["id"],
                    data["camera_id"],
                    data["start_ms"],
                    data["end_ms"],
                    1 if data.get("exact") else 0,
                    int(data.get("height") or 0),
                    data.get("output_path"),
                    data.get("log_path"),
                    data.get("created_at_ms", now_ms()),
                ),
            )
            conn.commit()
            return str(data["id"])
        finally:
            conn.close()

    def get_export_job(self, job_id: str) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute("SELECT * FROM export_jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_export_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM export_jobs ORDER BY created_at_ms DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def claim_next_export_job(self) -> dict[str, Any] | None:
        conn = self.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM export_jobs WHERE status = 'queued' ORDER BY created_at_ms ASC LIMIT 1"
            ).fetchone()
            if not row:
                conn.execute("COMMIT")
                return None
            started = now_ms()
            conn.execute(
                "UPDATE export_jobs SET status = 'running', started_at_ms = ?, progress = 0, error = NULL WHERE id = ?",
                (started, row["id"]),
            )
            conn.execute("COMMIT")
            result = dict(row)
            result["status"] = "running"
            result["started_at_ms"] = started
            return result
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def update_export_job(self, job_id: str, fields: dict[str, Any]) -> None:
        allowed = {
            "status",
            "progress",
            "output_path",
            "log_path",
            "error",
            "started_at_ms",
            "finished_at_ms",
        }
        updates = [f"{k} = ?" for k in fields if k in allowed]
        if not updates:
            return
        values = [v for k, v in fields.items() if k in allowed]
        values.append(job_id)
        conn = self.connect()
        try:
            conn.execute(f"UPDATE export_jobs SET {', '.join(updates)} WHERE id = ?", values)
            conn.commit()
        finally:
            conn.close()

    def requeue_interrupted_exports(self) -> None:
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE export_jobs SET status = 'queued', started_at_ms = NULL WHERE status = 'running'"
            )
            conn.commit()
        finally:
            conn.close()
