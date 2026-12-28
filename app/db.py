from __future__ import annotations

import hmac
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Iterable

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
    indexed_at_ms INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'available',
    missing_count INTEGER NOT NULL DEFAULT 0,
    sidecar_mtime_ns INTEGER
);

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
    caption_source TEXT,
    caption_version INTEGER NOT NULL DEFAULT 0,
    event_types TEXT,
    model TEXT,
    prompt_version TEXT,
    person_count INTEGER,
    confidence REAL,
    raw_json TEXT,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at_ms INTEGER,
    last_attempt_ms INTEGER,
    failure_reason TEXT
);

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
    finished_at_ms INTEGER,
    actual_start_ms INTEGER,
    actual_end_ms INTEGER
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    last_login_ms INTEGER
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at_ms INTEGER NOT NULL,
    expires_at_ms INTEGER NOT NULL,
    last_seen_ms INTEGER,
    ip TEXT,
    user_agent TEXT
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    actor TEXT,
    action TEXT NOT NULL,
    target TEXT,
    detail TEXT,
    ip TEXT,
    user_agent TEXT,
    success INTEGER NOT NULL DEFAULT 1
);
"""

# Indexes are created after column migrations so that an existing baseline
# database (which lacks the new columns) can be upgraded in place.
INDEX_SCHEMA = """
CREATE INDEX IF NOT EXISTS idx_segments_camera_start
    ON segments(camera_id, start_ms);
CREATE INDEX IF NOT EXISTS idx_segments_camera_end
    ON segments(camera_id, end_ms);
CREATE INDEX IF NOT EXISTS idx_segments_camera_status_end
    ON segments(camera_id, status, end_ms);

CREATE INDEX IF NOT EXISTS idx_events_start
    ON events(detection_start_ms DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_external
    ON events(camera_id, external_id)
    WHERE external_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_pending
    ON events(next_retry_at_ms, detection_start_ms)
    WHERE clip_status = 'pending' OR thumbnail_status = 'pending';
CREATE INDEX IF NOT EXISTS idx_events_detection_end
    ON events(detection_end_ms);

CREATE INDEX IF NOT EXISTS idx_export_jobs_status
    ON export_jobs(status, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_export_jobs_created
    ON export_jobs(created_at_ms);

CREATE INDEX IF NOT EXISTS idx_auth_sessions_user
    ON auth_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires
    ON auth_sessions(expires_at_ms);

CREATE INDEX IF NOT EXISTS idx_audit_logs_ts
    ON audit_logs(ts_ms DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_action_ts
    ON audit_logs(action, ts_ms DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_actor_ts
    ON audit_logs(actor, ts_ms DESC);
"""

# Columns added after the baseline schema. Database.init() ALTERs existing
# tables in place; fresh databases already have them from SCHEMA.
MIGRATION_COLUMNS: dict[str, list[tuple[str, str]]] = {
    "segments": [
        ("status", "TEXT NOT NULL DEFAULT 'available'"),
        ("missing_count", "INTEGER NOT NULL DEFAULT 0"),
        ("sidecar_mtime_ns", "INTEGER"),
    ],
    "events": [
        ("revision", "INTEGER NOT NULL DEFAULT 1"),
        ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
        ("next_retry_at_ms", "INTEGER"),
        ("last_attempt_ms", "INTEGER"),
        ("failure_reason", "TEXT"),
        ("caption_source", "TEXT"),
        ("caption_version", "INTEGER NOT NULL DEFAULT 0"),
        ("event_types", "TEXT"),
    ],
    "export_jobs": [
        ("actual_start_ms", "INTEGER"),
        ("actual_end_ms", "INTEGER"),
    ],
}

SEGMENT_STATUSES = ("available", "missing", "corrupted")

# Best-effort audit writes must never hold a request for the normal 30-second
# database lock timeout.  A short busy window is enough to ride out a brief
# contention spike; beyond that the write is dropped and counted/logged.
AUDIT_BUSY_TIMEOUT_MS = 1000


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)

    def connect(self, busy_timeout_ms: int = 30_000) -> sqlite3.Connection:
        timeout_ms = max(1, int(busy_timeout_ms))
        conn = sqlite3.connect(
            self.path,
            timeout=timeout_ms / 1000,
            cached_statements=64,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    # ---- schema / migration ------------------------------------------

    def init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            self._migrate_columns(conn)
            conn.executescript(INDEX_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _migrate_columns(conn: sqlite3.Connection) -> None:
        for table, columns in MIGRATION_COLUMNS.items():
            existing = {
                str(row[1])
                for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if not existing:
                # Table did not exist before SCHEMA ran; nothing to migrate.
                continue
            for name, definition in columns:
                if name in existing:
                    continue
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    def ping(self) -> bool:
        conn = self.connect()
        try:
            row = conn.execute("SELECT 1").fetchone()
            return bool(row)
        finally:
            conn.close()

    def health_summary(self, camera_id: str) -> dict[str, Any]:
        """One-connection health snapshot used by the 5 s browser/Docker polls.

        Keeping these four read-only queries on one connection avoids four
        sqlite open/PRAGMA cycles per health request while preserving the
        exact database/ok semantics of the previous separate calls.
        """
        conn = self.connect()
        try:
            conn.execute("SELECT 1").fetchone()
            pending_events_row = conn.execute(
                "SELECT COUNT(*) AS n FROM events "
                "WHERE clip_status = 'pending' OR thumbnail_status = 'pending'"
            ).fetchone()
            pending_exports_row = conn.execute(
                "SELECT COUNT(*) AS n FROM export_jobs "
                "WHERE status IN ('validating', 'queued', 'running')"
            ).fetchone()
            latest = conn.execute(
                "SELECT MAX(end_ms) AS end_ms FROM segments "
                "WHERE camera_id = ? AND status = 'available'",
                (camera_id,),
            ).fetchone()
            latest_end = latest["end_ms"] if latest else None
            return {
                "pending_events": int(pending_events_row["n"]) if pending_events_row else 0,
                "pending_exports": int(pending_exports_row["n"]) if pending_exports_row else 0,
                "latest_segment_end": int(latest_end) if latest_end is not None else None,
            }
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
                    keyframes_ms, indexed_at_ms, status, missing_count,
                    sidecar_mtime_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    indexed_at_ms = excluded.indexed_at_ms,
                    status = excluded.status,
                    missing_count = excluded.missing_count,
                    sidecar_mtime_ns = excluded.sidecar_mtime_ns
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
                    data.get("status", "available"),
                    int(data.get("missing_count", 0) or 0),
                    data.get("sidecar_mtime_ns"),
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

    def segment_summaries(self, camera_id: str) -> list[dict[str, Any]]:
        """Lightweight rows for the indexer (no keyframes/raw media fields)."""
        conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT id, path, status, missing_count, size_bytes, mtime_ns,
                       sidecar_mtime_ns, start_ms, end_ms, duration_ms,
                       indexed_at_ms
                FROM segments WHERE camera_id = ?
                """,
                (camera_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def set_segment_status(
        self,
        path: str,
        status: str,
        *,
        missing_count: int | None = None,
        indexed_at_ms: int | None = None,
    ) -> bool:
        updates = ["status = ?"]
        values: list[Any] = [status]
        if missing_count is not None:
            updates.append("missing_count = ?")
            values.append(int(missing_count))
        if indexed_at_ms is not None:
            updates.append("indexed_at_ms = ?")
            values.append(int(indexed_at_ms))
        values.append(str(path))
        conn = self.connect()
        try:
            cur = conn.execute(f"UPDATE segments SET {', '.join(updates)} WHERE path = ?", values)
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def update_segment_missing_count(self, path: str, missing_count: int) -> bool:
        conn = self.connect()
        try:
            cur = conn.execute(
                "UPDATE segments SET missing_count = ? WHERE path = ?",
                (int(missing_count), str(path)),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def refresh_segment_timing(
        self,
        path: str,
        *,
        start_ms: int,
        end_ms: int,
        sidecar_mtime_ns: int | None,
        indexed_at_ms: int | None = None,
    ) -> bool:
        """Recover a segment (status=available) and/or refresh start/end after
        a sidecar update, without re-probing the media file."""
        conn = self.connect()
        try:
            cur = conn.execute(
                """
                UPDATE segments
                SET start_ms = ?, end_ms = ?, duration_ms = ?,
                    sidecar_mtime_ns = ?, status = 'available', missing_count = 0,
                    indexed_at_ms = ?
                WHERE path = ?
                """,
                (
                    int(start_ms),
                    int(end_ms),
                    max(0, int(end_ms) - int(start_ms)),
                    sidecar_mtime_ns,
                    int(indexed_at_ms if indexed_at_ms is not None else now_ms()),
                    str(path),
                ),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def snap_segment_boundaries(
        self,
        camera_id: str,
        snap_ms: int,
        *,
        since_ms: int | None = None,
    ) -> int:
        """Snap near-contiguous adjacent segment boundaries in the index.

        Real adjacent recordings have ms-level gaps/overlaps (e.g. +2/+8 ms
        gaps, -11/-35 ms overlaps). When ``abs(next.start_ms - prev.end_ms) <=
        snap_ms`` the next segment's start is normalised to the previous end
        (duration preserved), so exact/event clips see gap-free coverage. Larger
        gaps/overlaps are left untouched so real gaps stay visible.

        ``since_ms`` limits the pass to recent segments plus their immediate
        predecessor (used by incremental scans). Returns the number of rows
        adjusted.
        """
        snap = int(snap_ms)
        if snap <= 0:
            return 0
        conn = self.connect()
        try:
            base_sql = (
                "SELECT id, start_ms, end_ms, duration_ms FROM segments "
                "WHERE camera_id = ? AND status = 'available'"
            )
            if since_ms is None:
                rows = conn.execute(
                    base_sql + " ORDER BY start_ms ASC, end_ms ASC, id ASC",
                    (camera_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    base_sql
                    + " AND end_ms >= ? ORDER BY start_ms ASC, end_ms ASC, id ASC",
                    (camera_id, int(since_ms)),
                ).fetchall()
                if rows:
                    first_start = int(rows[0]["start_ms"])
                    previous = conn.execute(
                        base_sql
                        + " AND start_ms < ? ORDER BY end_ms DESC, id DESC LIMIT 1",
                        (camera_id, first_start),
                    ).fetchone()
                    if previous is not None:
                        rows = [previous, *rows]
            if len(rows) < 2:
                return 0
            changed = 0
            prev_end = int(rows[0]["end_ms"])
            for row in rows[1:]:
                start_ms = int(row["start_ms"])
                end_ms = int(row["end_ms"])
                duration = end_ms - start_ms
                if duration <= 0:
                    duration = int(row["duration_ms"] or 0)
                diff = start_ms - prev_end
                if diff != 0 and abs(diff) <= snap and duration > 0:
                    new_start = prev_end
                    new_end = new_start + duration
                    conn.execute(
                        "UPDATE segments SET start_ms = ?, end_ms = ?, duration_ms = ? WHERE id = ?",
                        (new_start, new_end, duration, int(row["id"])),
                    )
                    changed += 1
                    prev_end = new_end
                else:
                    prev_end = end_ms
            if changed:
                conn.commit()
            return changed
        finally:
            conn.close()

    def delete_segment(self, path: str) -> bool:
        conn = self.connect()
        try:
            cur = conn.execute("DELETE FROM segments WHERE path = ?", (str(path),))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def segments_overlapping(self, camera_id: str, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT * FROM segments
                WHERE camera_id = ? AND status = 'available'
                  AND end_ms > ? AND start_ms < ?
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
                "SELECT MAX(end_ms) AS end_ms FROM segments WHERE camera_id = ? AND status = 'available'",
                (camera_id,),
            ).fetchone()
            if not row or row["end_ms"] is None:
                return None
            return int(row["end_ms"])
        finally:
            conn.close()

    def list_segments(
        self,
        camera_id: str,
        limit: int = 2000,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM segments WHERE camera_id = ? ORDER BY start_ms DESC LIMIT ?",
                    (camera_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM segments WHERE camera_id = ? AND status = ? ORDER BY start_ms DESC LIMIT ?",
                    (camera_id, status, limit),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def list_segments_page(
        self,
        camera_id: str,
        *,
        limit: int = 12,
        offset: int = 0,
        status: str | None = "available",
    ) -> list[dict[str, Any]]:
        """Newest-first segment page for the browser's 分片 view."""
        conn = self.connect()
        try:
            if status is None:
                rows = conn.execute(
                    "SELECT * FROM segments WHERE camera_id = ? "
                    "ORDER BY start_ms DESC, id DESC LIMIT ? OFFSET ?",
                    (camera_id, int(limit), int(offset)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM segments WHERE camera_id = ? AND status = ? "
                    "ORDER BY start_ms DESC, id DESC LIMIT ? OFFSET ?",
                    (camera_id, status, int(limit), int(offset)),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def count_segments(self, camera_id: str, *, status: str | None = "available") -> int:
        conn = self.connect()
        try:
            if status is None:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM segments WHERE camera_id = ?",
                    (camera_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM segments WHERE camera_id = ? AND status = ?",
                    (camera_id, status),
                ).fetchone()
            return int(row["n"]) if row else 0
        finally:
            conn.close()

    def get_segment_by_id(self, segment_id: int) -> dict[str, Any] | None:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM segments WHERE id = ?", (int(segment_id),)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def segments_older_than(
        self,
        camera_id: str,
        cutoff_ms: int | None = None,
        *,
        statuses: Iterable[str] = SEGMENT_STATUSES,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Oldest-first segments eligible for retention/watermark cleanup."""
        status_list = [str(s) for s in statuses]
        placeholders = ", ".join("?" for _ in status_list)
        sql = f"SELECT * FROM segments WHERE camera_id = ? AND status IN ({placeholders})"
        params: list[Any] = [camera_id, *status_list]
        if cutoff_ms is not None:
            sql += " AND end_ms < ?"
            params.append(int(cutoff_ms))
        sql += " ORDER BY end_ms ASC, id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        conn = self.connect()
        try:
            rows = conn.execute(sql, params).fetchall()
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

    _EVENT_COLUMNS = (
        "id",
        "camera_id",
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
        "caption_source",
        "caption_version",
        "event_types",
        "model",
        "prompt_version",
        "person_count",
        "confidence",
        "raw_json",
        "created_at_ms",
        "updated_at_ms",
        "revision",
        "retry_count",
        "next_retry_at_ms",
        "last_attempt_ms",
        "failure_reason",
    )

    # Optional event fields that external producers may update independently.
    _EVENT_OPTIONAL_INPUTS = (
        "caption",
        "caption_json",
        "model",
        "prompt_version",
        "person_count",
        "confidence",
        "source",
        "event_types",
    )
    # Caption is protected by caption_source/caption_version instead of the
    # generic provided-field loop; a device retry must not overwrite a human
    # caption edit.
    _EVENT_CAPTION_INPUTS = ("caption", "caption_json")
    _EVENT_CAPTION_LOCKED_SOURCES = ("manual", "recaption")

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
        "caption_source",
        "caption_version",
        "event_types",
        "model",
        "prompt_version",
        "person_count",
        "confidence",
        "raw_json",
        "retry_count",
        "next_retry_at_ms",
        "last_attempt_ms",
        "failure_reason",
        "updated_at_ms",
    }

    @staticmethod
    def _event_insert_values(data: dict[str, Any], event_id: str, now: int, event_clip_enabled: bool) -> dict[str, Any]:
        start_ms = int(data.get("start_ms", data.get("detection_start_ms")))
        end_ms = int(data.get("end_ms", data.get("detection_end_ms")))
        return {
            "id": event_id,
            "camera_id": data["camera_id"],
            "external_id": data.get("external_id"),
            "source": data.get("source"),
            "detection_start_ms": start_ms,
            "detection_end_ms": end_ms,
            "clip_start_ms": int(data.get("clip_start_ms", start_ms)),
            "clip_end_ms": int(data.get("clip_end_ms", end_ms)),
            "clip_path": None,
            "clip_status": "pending" if event_clip_enabled else "disabled",
            "clip_error": None,
            "thumbnail_path": data.get("thumbnail_path"),
            "thumbnail_status": "ready" if data.get("thumbnail_path") else "pending",
            "thumbnail_source": "external" if data.get("thumbnail_path") else None,
            "caption": data.get("caption"),
            "caption_json": data.get("caption_json"),
            "caption_source": data.get("caption_source")
            or (
                "external"
                if data.get("caption") is not None
                or data.get("caption_json") is not None
                else None
            ),
            "caption_version": int(
                data.get("caption_version")
                or (
                    1
                    if data.get("caption") is not None
                    or data.get("caption_json") is not None
                    else 0
                )
            ),
            "event_types": data.get("event_types"),
            "model": data.get("model"),
            "prompt_version": data.get("prompt_version"),
            "person_count": data.get("person_count"),
            "confidence": data.get("confidence"),
            "raw_json": data.get("raw_json"),
            "created_at_ms": int(data.get("created_at_ms") or now),
            "updated_at_ms": now,
            "revision": 1,
            "retry_count": 0,
            "next_retry_at_ms": None,
            "last_attempt_ms": None,
            "failure_reason": None,
        }

    def ingest_event(
        self,
        data: dict[str, Any],
        provided: Iterable[str] | None = None,
        *,
        event_clip_enabled: bool = True,
    ) -> dict[str, Any]:
        """Atomically insert or update an externally reported event.

        Returns ``{"id", "created", "changed", "row", "previous_thumbnail_path"}``.
        An identical retry returns ``changed=False`` without rewriting rows or
        updating ``updated_at_ms``.

        Uses ``BEGIN IMMEDIATE`` so two concurrent requests with the same
        ``(camera_id, external_id)`` serialise: the second one sees the row
        written by the first and updates it instead of raising IntegrityError.

        ``provided`` names the optional request fields that were explicitly
        present in the payload (even when null); metadata fields are updated
        independently.  Caption/caption_json are additionally protected by
        ``caption_source``: once the NAS marks them manual/recaption, device
        retries can no longer overwrite them.  The internal
        ``caption_version`` increments whenever caption ownership/contents
        change and is the CAS token for human edits and re-captioning.

        A change to the event's detection start/end increments ``revision``,
        resets clip/thumbnail state and clears retry state, which invalidates
        any in-flight worker result for the old version.
        """
        if provided is None:
            provided_set = {
                key
                for key in self._EVENT_OPTIONAL_INPUTS
                if data.get(key) is not None
            }
        else:
            provided_set = set(provided)

        conn = self.connect()
        conn.isolation_level = None
        try:
            last_error: Exception | None = None
            for _attempt in range(3):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    now = now_ms()
                    existing: sqlite3.Row | None = None
                    external_id = data.get("external_id")
                    if external_id:
                        existing = conn.execute(
                            "SELECT * FROM events WHERE camera_id = ? AND external_id = ?",
                            (data["camera_id"], external_id),
                        ).fetchone()
                    if existing is None and data.get("id"):
                        existing = conn.execute(
                            "SELECT * FROM events WHERE id = ?", (str(data["id"]),)
                        ).fetchone()

                    if existing is None:
                        event_id = str(data.get("id") or uuid.uuid4().hex)
                        values = self._event_insert_values(data, event_id, now, event_clip_enabled)
                        columns = ", ".join(self._EVENT_COLUMNS)
                        placeholders = ", ".join("?" for _ in self._EVENT_COLUMNS)
                        conn.execute(
                            f"INSERT INTO events ({columns}) VALUES ({placeholders})",
                            [values[c] for c in self._EVENT_COLUMNS],
                        )
                        conn.execute("COMMIT")
                        row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
                        return {
                            "id": event_id,
                            "created": True,
                            "changed": True,
                            "row": dict(row) if row else values,
                            "previous_thumbnail_path": None,
                        }

                    event_id = str(existing["id"])
                    previous_thumbnail = existing["thumbnail_path"]
                    fields: dict[str, Any] = {}
                    if "raw_json" in data:
                        fields["raw_json"] = data["raw_json"]

                    # Caption is a human-owned field after a manual edit or an
                    # explicit re-caption.  A device retry (old sender: no
                    # caption_source/caption_version) may update it only while
                    # it is still external, and only when the value changes.
                    if any(key in provided_set for key in self._EVENT_CAPTION_INPUTS):
                        if (existing["caption_source"] or "") not in self._EVENT_CAPTION_LOCKED_SOURCES:
                            desired_caption: dict[str, Any] = {}
                            if "caption" in provided_set:
                                desired_caption["caption"] = data.get("caption")
                            if "caption_json" in provided_set:
                                desired_caption["caption_json"] = data.get("caption_json")
                            if any(
                                existing[key] != value
                                for key, value in desired_caption.items()
                            ):
                                fields.update(desired_caption)
                                fields["caption_source"] = "external"
                                fields["caption_version"] = (
                                    int(existing["caption_version"] or 0) + 1
                                )

                    for key in self._EVENT_OPTIONAL_INPUTS:
                        if key in self._EVENT_CAPTION_INPUTS:
                            continue
                        if key in provided_set:
                            fields[key] = data.get(key)

                    new_start = int(data["start_ms"])
                    new_end = int(data["end_ms"])
                    times_changed = (
                        new_start != int(existing["detection_start_ms"])
                        or new_end != int(existing["detection_end_ms"])
                    )
                    if times_changed:
                        fields.update(
                            {
                                "detection_start_ms": new_start,
                                "detection_end_ms": new_end,
                                "clip_start_ms": new_start,
                                "clip_end_ms": new_end,
                                "clip_status": "pending" if event_clip_enabled else "disabled",
                                "clip_path": None,
                                "clip_error": None,
                                "revision": int(existing["revision"] or 1) + 1,
                                "retry_count": 0,
                                "next_retry_at_ms": None,
                                "last_attempt_ms": None,
                                "failure_reason": None,
                            }
                        )
                        if existing["thumbnail_source"] != "external":
                            fields.update({"thumbnail_path": None, "thumbnail_status": "pending"})

                    # An explicitly supplied thumbnail always wins, even when
                    # the detection times were changed in the same request.
                    if data.get("thumbnail_path"):
                        fields.update(
                            {
                                "thumbnail_path": data["thumbnail_path"],
                                "thumbnail_status": "ready",
                                "thumbnail_source": "external",
                            }
                        )

                    changed_fields = {
                        key: value
                        for key, value in fields.items()
                        if existing[key] != value
                    }
                    if not changed_fields:
                        conn.execute("COMMIT")
                        row = conn.execute(
                            "SELECT * FROM events WHERE id = ?", (event_id,)
                        ).fetchone()
                        return {
                            "id": event_id,
                            "created": False,
                            "changed": False,
                            "row": dict(row) if row else existing,
                            "previous_thumbnail_path": None,
                        }

                    changed_fields["updated_at_ms"] = now
                    updates = [f"{key} = ?" for key in changed_fields]
                    values = list(changed_fields.values())
                    values.append(event_id)
                    conn.execute(
                        f"UPDATE events SET {', '.join(updates)} WHERE id = ?",
                        values,
                    )
                    conn.execute("COMMIT")
                    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
                    prev = None
                    if (
                        data.get("thumbnail_path")
                        and previous_thumbnail
                        and str(previous_thumbnail) != str(data["thumbnail_path"])
                    ):
                        prev = str(previous_thumbnail)
                    return {
                        "id": event_id,
                        "created": False,
                        "changed": True,
                        "row": dict(row) if row else existing,
                        "previous_thumbnail_path": prev,
                    }
                except sqlite3.IntegrityError as exc:
                    last_error = exc
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    continue
                except sqlite3.OperationalError as exc:
                    # "database is locked" after busy_timeout; retry briefly.
                    last_error = exc
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    continue
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
            assert last_error is not None
            raise last_error
        finally:
            conn.close()

    def insert_event(self, data: dict[str, Any]) -> str:
        """Low-level insert kept for compatibility/tests (not idempotent)."""
        conn = self.connect()
        try:
            now = int(data.get("updated_at_ms") or data.get("created_at_ms") or now_ms())
            values = self._event_insert_values(data, str(data["id"]), now, bool(data.get("clip_status") != "disabled"))
            for key, value in data.items():
                if key in values and key not in {"id"}:
                    values[key] = value
            columns = ", ".join(self._EVENT_COLUMNS)
            placeholders = ", ".join("?" for _ in self._EVENT_COLUMNS)
            conn.execute(
                f"INSERT INTO events ({columns}) VALUES ({placeholders})",
                [values[c] for c in self._EVENT_COLUMNS],
            )
            conn.commit()
            return str(data["id"])
        finally:
            conn.close()

    def update_event(self, event_id: str, fields: dict[str, Any]) -> None:
        """Generic update. A detection-time change bumps revision and resets
        derived clip/thumbnail state so stale worker output is invalidated."""
        conn = self.connect()
        try:
            existing = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if not existing:
                return
            fields = {k: v for k, v in fields.items() if k in self._EVENT_UPDATABLE}
            fields.pop("updated_at_ms", None)
            if not fields:
                return
            time_keys = {
                k for k in ("detection_start_ms", "detection_end_ms") if k in fields
            }
            if time_keys:
                new_start = int(fields.get("detection_start_ms", existing["detection_start_ms"]))
                new_end = int(fields.get("detection_end_ms", existing["detection_end_ms"]))
                if new_start != int(existing["detection_start_ms"]) or new_end != int(existing["detection_end_ms"]):
                    fields["revision"] = int(existing["revision"] or 1) + 1
                    fields.setdefault("retry_count", 0)
                    fields.setdefault("next_retry_at_ms", None)
                    fields.setdefault("last_attempt_ms", None)
                    fields.setdefault("failure_reason", None)
                    if not any(k in fields for k in ("clip_status", "clip_path", "clip_error")):
                        fields.setdefault("clip_status", "pending")
                        fields.setdefault("clip_path", None)
                        fields.setdefault("clip_error", None)
                    if existing["thumbnail_source"] != "external" and not any(
                        k in fields for k in ("thumbnail_path", "thumbnail_status")
                    ):
                        fields.setdefault("thumbnail_path", None)
                        fields.setdefault("thumbnail_status", "pending")
            updates = [f"{key} = ?" for key in fields]
            values = list(fields.values())
            values.append(now_ms())
            updates.append("updated_at_ms = ?")
            values.append(event_id)
            conn.execute(f"UPDATE events SET {', '.join(updates)} WHERE id = ?", values)
            conn.commit()
        finally:
            conn.close()

    def update_event_caption_manual(
        self,
        event_id: str,
        caption_text: str | None,
        caption_json_text: str | None = None,
        *,
        update_caption_json: bool = False,
    ) -> dict[str, Any] | None:
        """Apply a human caption edit and advance the caption version.

        The event timeline revision is deliberately untouched: a caption edit
        must not invalidate a ready clip or make the worker regenerate media.
        Concurrent re-captioning uses ``caption_version`` as its CAS token.
        """
        fields: dict[str, Any] = {
            "caption": caption_text,
            "caption_source": "manual",
        }
        if update_caption_json:
            fields["caption_json"] = caption_json_text
        updates = [f"{key} = ?" for key in fields]
        values = list(fields.values())
        updates.append("caption_version = caption_version + 1")
        updates.append("updated_at_ms = ?")
        values.append(now_ms())
        values.append(str(event_id))
        conn = self.connect()
        try:
            conn.execute(
                f"UPDATE events SET {', '.join(updates)} WHERE id = ?",
                values,
            )
            conn.commit()
            row = conn.execute("SELECT * FROM events WHERE id = ?", (str(event_id),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def update_event_caption_recaption_cas(
        self,
        event_id: str,
        caption_text: str,
        caption_json_text: str | None,
        *,
        expected_revision: int,
        expected_caption_version: int,
        expected_clip_path: str,
        expected_clip_start_ms: int | None,
        expected_clip_end_ms: int | None,
    ) -> bool:
        """Conditionally replace a caption after re-captioning.

        The write only succeeds while the event still has the same timeline
        revision, caption version, ready clip identity and clip bounds that
        were observed before the YOLO request.  A concurrent detection-time
        update, clip replacement or another caption edit therefore keeps the
        newer value and lets the route return 409.
        """
        conn = self.connect()
        try:
            cur = conn.execute(
                """
                UPDATE events
                   SET caption = ?,
                       caption_json = ?,
                       caption_source = 'recaption',
                       caption_version = caption_version + 1,
                       updated_at_ms = ?
                 WHERE id = ?
                   AND revision = ?
                   AND caption_version = ?
                   AND clip_status = 'ready'
                   AND clip_path IS ?
                   AND clip_start_ms IS ?
                   AND clip_end_ms IS ?
                """,
                (
                    caption_text,
                    caption_json_text,
                    now_ms(),
                    str(event_id),
                    int(expected_revision),
                    int(expected_caption_version),
                    expected_clip_path,
                    expected_clip_start_ms,
                    expected_clip_end_ms,
                ),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def commit_event_clip(
        self,
        event_id: str,
        revision: int,
        fields: dict[str, Any],
    ) -> bool:
        """Revision-checked clip commit. Returns False when the event changed
        (or is no longer pending) so the caller discards its output."""
        allowed = {
            "clip_path",
            "clip_status",
            "clip_error",
            "clip_start_ms",
            "clip_end_ms",
            "retry_count",
            "next_retry_at_ms",
            "last_attempt_ms",
            "failure_reason",
        }
        fields = {k: v for k, v in fields.items() if k in allowed}
        updates = [f"{key} = ?" for key in fields]
        values = list(fields.values())
        values.extend([now_ms(), str(event_id), int(revision)])
        updates.append("updated_at_ms = ?")
        conn = self.connect()
        try:
            cur = conn.execute(
                f"UPDATE events SET {', '.join(updates)} WHERE id = ? AND revision = ? AND clip_status = 'pending'",
                values,
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def commit_event_thumbnail(
        self,
        event_id: str,
        revision: int,
        fields: dict[str, Any],
    ) -> bool:
        """Revision-checked thumbnail commit; refuses to overwrite an external
        thumbnail that arrived while extraction was running."""
        allowed = {
            "thumbnail_path",
            "thumbnail_status",
            "thumbnail_source",
            "retry_count",
            "next_retry_at_ms",
            "last_attempt_ms",
            "failure_reason",
        }
        fields = {k: v for k, v in fields.items() if k in allowed}
        updates = [f"{key} = ?" for key in fields]
        values = list(fields.values())
        values.extend([now_ms(), str(event_id), int(revision)])
        updates.append("updated_at_ms = ?")
        conn = self.connect()
        try:
            cur = conn.execute(
                f"UPDATE events SET {', '.join(updates)} WHERE id = ? AND revision = ? AND thumbnail_status = 'pending'",
                values,
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def schedule_event_retry(
        self,
        event_id: str,
        revision: int,
        *,
        retry_count: int,
        next_retry_at_ms: int,
        failure_reason: str,
        now: int | None = None,
    ) -> bool:
        """Record a retry attempt (revision-checked). Does not change clip
        status; the event stays pending until it succeeds or is failed."""
        stamp = int(now if now is not None else now_ms())
        conn = self.connect()
        try:
            cur = conn.execute(
                """
                UPDATE events
                SET retry_count = ?, next_retry_at_ms = ?, last_attempt_ms = ?,
                    failure_reason = ?, updated_at_ms = ?
                WHERE id = ? AND revision = ?
                """,
                (
                    int(retry_count),
                    int(next_retry_at_ms),
                    stamp,
                    str(failure_reason)[:4000],
                    stamp,
                    str(event_id),
                    int(revision),
                ),
            )
            conn.commit()
            return cur.rowcount == 1
        finally:
            conn.close()

    def fail_event(
        self,
        event_id: str,
        revision: int,
        *,
        retry_count: int,
        error: str,
        failure_reason: str,
        now: int | None = None,
    ) -> bool:
        """Permanently fail the pending clip and/or thumbnail of an event
        (revision-checked). Already-ready/disabled fields are left untouched."""
        stamp = int(now if now is not None else now_ms())
        conn = self.connect()
        try:
            cur = conn.execute(
                """
                UPDATE events
                SET clip_status = CASE WHEN clip_status = 'pending' THEN 'failed' ELSE clip_status END,
                    clip_error = CASE WHEN clip_status = 'pending' THEN ? ELSE clip_error END,
                    thumbnail_status = CASE
                        WHEN thumbnail_status = 'pending'
                             AND (thumbnail_path IS NULL OR thumbnail_path = '')
                        THEN 'failed' ELSE thumbnail_status END,
                    retry_count = ?, next_retry_at_ms = NULL, last_attempt_ms = ?,
                    failure_reason = ?, updated_at_ms = ?
                WHERE id = ? AND revision = ?
                """,
                (
                    str(error)[:4000],
                    int(retry_count),
                    stamp,
                    str(failure_reason)[:4000],
                    stamp,
                    str(event_id),
                    int(revision),
                ),
            )
            conn.commit()
            return cur.rowcount == 1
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

    def count_events(self, query: str | None = None) -> int:
        conn = self.connect()
        try:
            params: list[Any] = []
            where = ""
            if query:
                where = "WHERE caption LIKE ? OR external_id LIKE ?"
                params.extend([f"%{query}%", f"%{query}%"])
            row = conn.execute(f"SELECT COUNT(*) AS n FROM events {where}", params).fetchone()
            return int(row["n"]) if row else 0
        finally:
            conn.close()

    def pending_events(
        self,
        limit: int = 100,
        *,
        at_ms: int | None = None,
        include_not_due: bool = False,
    ) -> list[dict[str, Any]]:
        """Fair scheduling candidates.

        Only events whose retry backoff has elapsed are returned. Never-attempted
        events come first (so a backlog of retrying/missing events cannot starve
        newer events), then due retries by their scheduled time, then oldest
        detection start. Already-attempted events whose backoff has not elapsed
        are skipped until they are due.
        """
        stamp = int(at_ms if at_ms is not None else now_ms())
        conn = self.connect()
        try:
            if include_not_due:
                rows = conn.execute(
                    """
                    SELECT * FROM events
                    WHERE clip_status = 'pending' OR thumbnail_status = 'pending'
                    ORDER BY CASE WHEN last_attempt_ms IS NULL THEN 0 ELSE 1 END,
                             COALESCE(next_retry_at_ms, 0) ASC,
                             detection_start_ms ASC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM events
                    WHERE (clip_status = 'pending' OR thumbnail_status = 'pending')
                      AND (next_retry_at_ms IS NULL OR next_retry_at_ms <= ?)
                    ORDER BY CASE WHEN last_attempt_ms IS NULL THEN 0 ELSE 1 END,
                             COALESCE(next_retry_at_ms, 0) ASC,
                             detection_start_ms ASC
                    LIMIT ?
                    """,
                    (stamp, limit),
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def count_pending_events(self) -> int:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM events WHERE clip_status = 'pending' OR thumbnail_status = 'pending'"
            ).fetchone()
            return int(row["n"]) if row else 0
        finally:
            conn.close()

    def pending_event_ranges(
        self, camera_id: str, *, conn: sqlite3.Connection | None = None
    ) -> list[tuple[int, int]]:
        """Requested clip ranges of pending events; retention protects their
        recording coverage.

        ``conn`` lets retention run this query inside the same write
        transaction that re-validates a segment before deletion.
        """
        own_conn = conn is None
        if conn is None:
            conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT COALESCE(clip_start_ms, detection_start_ms) AS start_ms,
                       COALESCE(clip_end_ms, detection_end_ms) AS end_ms
                FROM events
                WHERE camera_id = ? AND (clip_status = 'pending' OR thumbnail_status = 'pending')
                """,
                (camera_id,),
            ).fetchall()
            return [(int(r["start_ms"]), int(r["end_ms"])) for r in rows]
        finally:
            if own_conn:
                conn.close()

    def pending_export_ranges(
        self, *, conn: sqlite3.Connection | None = None
    ) -> list[tuple[int, int]]:
        """Source ranges still needed by queued/running/validating exports."""
        own_conn = conn is None
        if conn is None:
            conn = self.connect()
        try:
            rows = conn.execute(
                """
                SELECT start_ms, end_ms FROM export_jobs
                WHERE status IN ('validating', 'queued', 'running')
                """
            ).fetchall()
            return [(int(r["start_ms"]), int(r["end_ms"])) for r in rows]
        finally:
            if own_conn:
                conn.close()

    def events_older_than(
        self,
        cutoff_ms: int | None = None,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Events eligible for retention: not pending and older than cutoff."""
        sql = (
            "SELECT * FROM events "
            "WHERE clip_status != 'pending' AND thumbnail_status != 'pending'"
        )
        params: list[Any] = []
        if cutoff_ms is not None:
            sql += " AND detection_end_ms < ?"
            params.append(int(cutoff_ms))
        sql += " ORDER BY detection_end_ms ASC, created_at_ms ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        conn = self.connect()
        try:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def delete_event(self, event_id: str) -> bool:
        conn = self.connect()
        try:
            cur = conn.execute("DELETE FROM events WHERE id = ?", (str(event_id),))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    # ---- exports ------------------------------------------------------

    def create_export_job(self, data: dict[str, Any], *, status: str = "queued") -> str:
        conn = self.connect()
        try:
            conn.execute(
                """
                INSERT INTO export_jobs (
                    id, camera_id, start_ms, end_ms, exact, height, status,
                    progress, output_path, log_path, error, created_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, NULL, ?)
                """,
                (
                    data["id"],
                    data["camera_id"],
                    data["start_ms"],
                    data["end_ms"],
                    1 if data.get("exact") else 0,
                    int(data.get("height") or 0),
                    str(status),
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

    def list_export_jobs(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM export_jobs ORDER BY created_at_ms DESC, id DESC LIMIT ? OFFSET ?",
                (int(limit), int(offset)),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def count_export_jobs(self) -> int:
        conn = self.connect()
        try:
            row = conn.execute("SELECT COUNT(*) AS n FROM export_jobs").fetchone()
            return int(row["n"]) if row else 0
        finally:
            conn.close()

    def has_queued_exports(self) -> bool:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM export_jobs WHERE status = 'queued' LIMIT 1"
            ).fetchone()
            return bool(row)
        finally:
            conn.close()

    def count_pending_exports(self) -> int:
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM export_jobs "
                "WHERE status IN ('validating', 'queued', 'running')"
            ).fetchone()
            return int(row["n"]) if row else 0
        finally:
            conn.close()

    def exports_older_than(
        self,
        cutoff_ms: int | None = None,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM export_jobs WHERE status NOT IN ('queued', 'running')"
        params: list[Any] = []
        if cutoff_ms is not None:
            sql += " AND COALESCE(finished_at_ms, created_at_ms) < ?"
            params.append(int(cutoff_ms))
        sql += " ORDER BY COALESCE(finished_at_ms, created_at_ms) ASC, created_at_ms ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        conn = self.connect()
        try:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def delete_export_job(self, job_id: str) -> bool:
        conn = self.connect()
        try:
            cur = conn.execute("DELETE FROM export_jobs WHERE id = ?", (str(job_id),))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def claim_next_export_job(self) -> dict[str, Any] | None:
        conn = self.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM export_jobs WHERE status = 'queued' ORDER BY created_at_ms ASC, id ASC LIMIT 1"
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
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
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
            "actual_start_ms",
            "actual_end_ms",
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
            # A request that died between "job inserted" and "range validated"
            # must not stay invisible to the worker forever.
            conn.execute(
                "UPDATE export_jobs SET status = 'failed', "
                "error = COALESCE(error, 'interrupted during range validation'), "
                "finished_at_ms = ? WHERE status = 'validating'",
                (now_ms(),),
            )
            conn.execute(
                "UPDATE export_jobs SET status = 'queued', started_at_ms = NULL WHERE status = 'running'"
            )
            conn.commit()
        finally:
            conn.close()

    # ---- users / auth sessions / audit logs ---------------------------

    @staticmethod
    def _user_public(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        data = dict(row)
        return {
            "id": int(data["id"]),
            "username": data["username"],
            "created_at_ms": data["created_at_ms"],
            "last_login_ms": data.get("last_login_ms"),
        }

    def count_users(self) -> int:
        conn = self.connect()
        try:
            row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
            return int(row["n"]) if row else 0
        finally:
            conn.close()

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        """Full row (including the password hash) for authentication.

        ``users.username`` is COLLATE NOCASE, so the lookup is case-insensitive.
        """
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ?", (str(username),)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        """Full user row; API callers must only expose whitelisted fields."""
        conn = self.connect()
        try:
            row = conn.execute(
                "SELECT * FROM users WHERE id = ?", (int(user_id),)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_users(self) -> list[dict[str, Any]]:
        """Public user fields only (never the password hash), oldest first."""
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT id, username, created_at_ms, last_login_ms FROM users ORDER BY id ASC"
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def _insert_user_locked(self, conn: sqlite3.Connection, username: str, password_hash: str, stamp: int) -> int:
        conn.execute(
            """
            INSERT INTO users (username, password_hash, created_at_ms, updated_at_ms, last_login_ms)
            VALUES (?, ?, ?, ?, NULL)
            """,
            (username, password_hash, stamp, stamp),
        )
        return int(conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])

    def create_user(
        self,
        username: str,
        password_hash: str,
        *,
        now_ms_value: int | None = None,
    ) -> dict[str, Any]:
        """Create a user.  Duplicate usernames surface as IntegrityError."""
        stamp = int(now_ms_value if now_ms_value is not None else now_ms())
        conn = self.connect()
        try:
            user_id = self._insert_user_locked(conn, str(username), str(password_hash), stamp)
            conn.commit()
            return {
                "id": user_id,
                "username": str(username),
                "created_at_ms": stamp,
                "last_login_ms": None,
            }
        finally:
            conn.close()

    def create_first_user(
        self,
        username: str,
        password_hash: str,
        *,
        now_ms_value: int | None = None,
    ) -> dict[str, Any] | None:
        """Create the first user atomically; return None if any user exists.

        Uses ``BEGIN IMMEDIATE`` so concurrent first-run setup requests
        serialise and exactly one of them can insert.
        """
        stamp = int(now_ms_value if now_ms_value is not None else now_ms())
        conn = self.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
            if row is not None and int(row["n"]) > 0:
                conn.execute("ROLLBACK")
                return None
            user_id = self._insert_user_locked(conn, str(username), str(password_hash), stamp)
            conn.execute("COMMIT")
            return {
                "id": user_id,
                "username": str(username),
                "created_at_ms": stamp,
                "last_login_ms": None,
            }
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def create_first_user_and_session(
        self,
        username: str,
        password_hash: str,
        *,
        token_hash: str,
        expires_at_ms: int,
        created_at_ms: int | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
        now_ms_value: int | None = None,
    ) -> dict[str, Any] | None:
        """Create the first user and their first session in ONE transaction.

        The initial user is not visible to other logins until the session row
        (and last-login stamp) are also committed.  Therefore no concurrent
        password change/reset can revoke the session before it exists yet
        leave setup able to insert it afterwards: both live in the same
        ``BEGIN IMMEDIATE`` transaction.  Any failure (e.g. session insert)
        rolls the user insert back too.  Returns None if a user already exists.
        """
        stamp = int(
            now_ms_value
            if now_ms_value is not None
            else (created_at_ms if created_at_ms is not None else now_ms())
        )
        conn = self.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
            if row is not None and int(row["n"]) > 0:
                conn.execute("ROLLBACK")
                return None
            user_id = self._insert_user_locked(conn, str(username), str(password_hash), stamp)
            conn.execute(
                "UPDATE users SET last_login_ms = ?, updated_at_ms = ? WHERE id = ?",
                (stamp, stamp, user_id),
            )
            conn.execute(
                """
                INSERT INTO auth_sessions (
                    token_hash, user_id, created_at_ms, expires_at_ms,
                    last_seen_ms, ip, user_agent
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(token_hash),
                    int(user_id),
                    stamp,
                    int(expires_at_ms),
                    stamp,
                    ip,
                    user_agent,
                ),
            )
            conn.execute("COMMIT")
            return {
                "id": user_id,
                "username": str(username),
                "created_at_ms": stamp,
                "last_login_ms": stamp,
            }
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def update_user_password(
        self,
        user_id: int,
        password_hash: str,
        *,
        now_ms_value: int | None = None,
    ) -> bool:
        """Low-level standalone password update (no session revocation).

        Security-sensitive callers must use the atomic
        ``change_user_password`` / ``reset_user_password`` methods instead.
        """
        stamp = int(now_ms_value if now_ms_value is not None else now_ms())
        conn = self.connect()
        try:
            cur = conn.execute(
                "UPDATE users SET password_hash = ?, updated_at_ms = ? WHERE id = ?",
                (str(password_hash), stamp, int(user_id)),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def update_user_last_login(self, user_id: int, *, now_ms_value: int | None = None) -> bool:
        stamp = int(now_ms_value if now_ms_value is not None else now_ms())
        conn = self.connect()
        try:
            cur = conn.execute(
                "UPDATE users SET last_login_ms = ?, updated_at_ms = ? WHERE id = ?",
                (stamp, stamp, int(user_id)),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    @staticmethod
    def _password_matches(current: Any, expected: Any) -> bool:
        if current is None or expected is None:
            return False
        return hmac.compare_digest(
            str(current).encode("utf-8", "replace"),
            str(expected).encode("utf-8", "replace"),
        )

    def change_user_password(
        self,
        user_id: int,
        new_password_hash: str,
        *,
        expected_password_hash: str,
        keep_token_hash: str | None = None,
        now_ms_value: int | None = None,
    ) -> bool:
        """Atomically compare-and-swap a password and revoke other sessions.

        The caller has just verified ``expected_password_hash``.  If a
        concurrent reset/change replaced it (or the user disappeared), this
        returns False without changing anything.  Keeping the current session
        is done in the same ``BEGIN IMMEDIATE`` transaction as the password
        update, so a partial commit can never leave old sessions alive.
        """
        stamp = int(now_ms_value if now_ms_value is not None else now_ms())
        conn = self.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT password_hash FROM users WHERE id = ?", (int(user_id),)
            ).fetchone()
            if row is None or not self._password_matches(
                row["password_hash"], expected_password_hash
            ):
                conn.execute("ROLLBACK")
                return False
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at_ms = ? WHERE id = ?",
                (str(new_password_hash), stamp, int(user_id)),
            )
            if keep_token_hash is None:
                conn.execute(
                    "DELETE FROM auth_sessions WHERE user_id = ?", (int(user_id),)
                )
            else:
                conn.execute(
                    "DELETE FROM auth_sessions WHERE user_id = ? AND token_hash != ?",
                    (int(user_id), str(keep_token_hash)),
                )
            conn.execute("COMMIT")
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def reset_user_password(
        self,
        user_id: int,
        new_password_hash: str,
        *,
        now_ms_value: int | None = None,
    ) -> bool:
        """Atomically replace a user's password and revoke ALL their sessions."""
        stamp = int(now_ms_value if now_ms_value is not None else now_ms())
        conn = self.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id FROM users WHERE id = ?", (int(user_id),)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at_ms = ? WHERE id = ?",
                (str(new_password_hash), stamp, int(user_id)),
            )
            conn.execute(
                "DELETE FROM auth_sessions WHERE user_id = ?", (int(user_id),)
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def delete_user(self, user_id: int) -> bool:
        """Delete a user and all of their sessions atomically."""
        conn = self.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT id FROM users WHERE id = ?", (int(user_id),)
            ).fetchone()
            if current is None:
                conn.execute("ROLLBACK")
                return False
            conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (int(user_id),))
            conn.execute("DELETE FROM users WHERE id = ?", (int(user_id),))
            conn.execute("COMMIT")
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def delete_user_guarded(self, user_id: int, actor_user_id: int) -> str:
        """Delete another user while guaranteeing at least one user remains.

        Returns ``"deleted"``, ``"self"``, ``"not_found"`` or ``"last"``.  The
        check and delete run in one ``BEGIN IMMEDIATE`` transaction so two
        simultaneous deletions of each other cannot remove the last user.
        """
        target_id = int(user_id)
        actor_id = int(actor_user_id)
        if target_id == actor_id:
            return "self"
        conn = self.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            target = conn.execute(
                "SELECT id FROM users WHERE id = ?", (target_id,)
            ).fetchone()
            if target is None:
                conn.execute("ROLLBACK")
                return "not_found"
            count_row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
            if count_row is None or int(count_row["n"]) <= 1:
                conn.execute("ROLLBACK")
                return "last"
            conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (target_id,))
            conn.execute("DELETE FROM users WHERE id = ?", (target_id,))
            conn.execute("COMMIT")
            return "deleted"
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def create_session(
        self,
        token_hash: str,
        user_id: int,
        expires_at_ms: int,
        *,
        created_at_ms: int | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        stamp = int(created_at_ms if created_at_ms is not None else now_ms())
        conn = self.connect()
        try:
            conn.execute(
                """
                INSERT INTO auth_sessions (
                    token_hash, user_id, created_at_ms, expires_at_ms,
                    last_seen_ms, ip, user_agent
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(token_hash),
                    int(user_id),
                    stamp,
                    int(expires_at_ms),
                    stamp,
                    ip,
                    user_agent,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def create_session_for_password(
        self,
        token_hash: str,
        user_id: int,
        expires_at_ms: int,
        *,
        expected_password_hash: str,
        created_at_ms: int | None = None,
        ip: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any] | None:
        """Create a session only if the verified password version still holds.

        The login flow verifies a password hash read earlier.  Between that
        verification and session insertion, a reset/change could commit.  The
        read-check-insert (and last-login update) below all run under one
        ``BEGIN IMMEDIATE`` transaction: a stale login can never create a
        session that a concurrent password revocation should have removed.
        Returns the updated public user row, or None when the credential
        version changed (or the user disappeared).
        """
        stamp = int(created_at_ms if created_at_ms is not None else now_ms())
        conn = self.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT id, username, password_hash, created_at_ms, last_login_ms
                FROM users WHERE id = ?
                """,
                (int(user_id),),
            ).fetchone()
            if row is None or not self._password_matches(
                row["password_hash"], expected_password_hash
            ):
                conn.execute("ROLLBACK")
                return None
            conn.execute(
                "UPDATE users SET last_login_ms = ?, updated_at_ms = ? WHERE id = ?",
                (stamp, stamp, int(user_id)),
            )
            conn.execute(
                """
                INSERT INTO auth_sessions (
                    token_hash, user_id, created_at_ms, expires_at_ms,
                    last_seen_ms, ip, user_agent
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(token_hash),
                    int(user_id),
                    stamp,
                    int(expires_at_ms),
                    stamp,
                    ip,
                    user_agent,
                ),
            )
            conn.execute("COMMIT")
            return {
                "id": int(row["id"]),
                "username": row["username"],
                "created_at_ms": row["created_at_ms"],
                "last_login_ms": stamp,
            }
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def get_session(
        self, token_hash: str, *, now_ms_value: int | None = None
    ) -> dict[str, Any] | None:
        """Resolve a session hash to session fields plus the current username.

        Expired rows are deleted and treated as absent.  Only the SHA-256
        digest of a token is stored, so a database copy cannot be replayed as
        a live cookie.
        """
        stamp = int(now_ms_value if now_ms_value is not None else now_ms())
        conn = self.connect()
        try:
            row = conn.execute(
                """
                SELECT s.token_hash, s.user_id, s.created_at_ms, s.expires_at_ms,
                       s.last_seen_ms, s.ip, s.user_agent,
                       u.username, u.created_at_ms AS user_created_at_ms,
                       u.last_login_ms AS user_last_login_ms,
                       u.updated_at_ms AS user_updated_at_ms
                FROM auth_sessions AS s
                JOIN users AS u ON u.id = s.user_id
                WHERE s.token_hash = ?
                """,
                (str(token_hash),),
            ).fetchone()
            if row is None:
                return None
            if int(row["expires_at_ms"]) <= stamp:
                conn.execute(
                    "DELETE FROM auth_sessions WHERE token_hash = ?", (str(token_hash),)
                )
                conn.commit()
                return None
            return dict(row)
        finally:
            conn.close()

    def delete_session(self, token_hash: str) -> bool:
        conn = self.connect()
        try:
            cur = conn.execute(
                "DELETE FROM auth_sessions WHERE token_hash = ?", (str(token_hash),)
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    def delete_user_sessions(self, user_id: int, keep_token_hash: str | None = None) -> int:
        """Low-level session revocation independent of a password update.

        Security-sensitive password flows revoke sessions inside their own
        transaction; this helper remains for compatibility/tests.
        """
        conn = self.connect()
        try:
            if keep_token_hash is None:
                cur = conn.execute(
                    "DELETE FROM auth_sessions WHERE user_id = ?", (int(user_id),)
                )
            else:
                cur = conn.execute(
                    "DELETE FROM auth_sessions WHERE user_id = ? AND token_hash != ?",
                    (int(user_id), str(keep_token_hash)),
                )
            conn.commit()
            return int(cur.rowcount)
        finally:
            conn.close()

    def delete_expired_sessions(self, now_ms_value: int | None = None) -> int:
        stamp = int(now_ms_value if now_ms_value is not None else now_ms())
        conn = self.connect()
        try:
            cur = conn.execute(
                "DELETE FROM auth_sessions WHERE expires_at_ms <= ?", (stamp,)
            )
            conn.commit()
            return int(cur.rowcount)
        finally:
            conn.close()

    # ---- audit logs ---------------------------------------------------

    @staticmethod
    def _audit_detail_text(detail: Any) -> str | None:
        if detail is None:
            return None
        if isinstance(detail, str):
            return detail
        try:
            return json.dumps(detail, ensure_ascii=False, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            return json.dumps({"unserializable": True})

    def insert_audit_log(
        self,
        *,
        action: str,
        actor: str | None = None,
        target: str | None = None,
        detail: Any = None,
        ip: str | None = None,
        user_agent: str | None = None,
        success: bool = True,
        ts_ms: int | None = None,
    ) -> int:
        stamp = int(ts_ms if ts_ms is not None else now_ms())
        # Auditing is best-effort: a short lock wait keeps a busy/locked
        # database from holding a request for the regular 30 seconds.
        conn = self.connect(busy_timeout_ms=AUDIT_BUSY_TIMEOUT_MS)
        try:
            cur = conn.execute(
                """
                    INSERT INTO audit_logs (
                        ts_ms, actor, action, target, detail, ip, user_agent, success
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                (
                    stamp,
                    actor,
                    str(action),
                    target,
                    self._audit_detail_text(detail),
                    ip,
                    user_agent,
                    1 if success else 0,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()

    def update_audit_log_detail(self, audit_id: int, detail: Any) -> bool:
        """Update the detail of one existing audit row (e.g. aggregate count).

        Uses the same best-effort/best-latency settings as insert.  Callers
        must treat failure as a dropped audit update, not as a request error.
        """
        conn = self.connect(busy_timeout_ms=AUDIT_BUSY_TIMEOUT_MS)
        try:
            cur = conn.execute(
                "UPDATE audit_logs SET detail = ? WHERE id = ?",
                (self._audit_detail_text(detail), int(audit_id)),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    @staticmethod
    def _audit_filters(
        *,
        action: str | None = None,
        actor: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if action is not None:
            clauses.append("action = ?")
            params.append(str(action))
        if actor is not None:
            clauses.append("actor = ?")
            params.append(str(actor))
        if since_ms is not None:
            clauses.append("ts_ms >= ?")
            params.append(int(since_ms))
        if until_ms is not None:
            clauses.append("ts_ms <= ?")
            params.append(int(until_ms))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def list_audit_logs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        action: str | None = None,
        actor: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        where, params = self._audit_filters(
            action=action, actor=actor, since_ms=since_ms, until_ms=until_ms
        )
        sql = (
            "SELECT id, ts_ms, actor, action, target, detail, ip, user_agent, success "
            "FROM audit_logs"
            f"{where} ORDER BY ts_ms DESC, id DESC LIMIT ? OFFSET ?"
        )
        conn = self.connect()
        try:
            rows = conn.execute(sql, [*params, int(limit), int(offset)]).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def count_audit_logs(
        self,
        *,
        action: str | None = None,
        actor: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
    ) -> int:
        where, params = self._audit_filters(
            action=action, actor=actor, since_ms=since_ms, until_ms=until_ms
        )
        conn = self.connect()
        try:
            row = conn.execute(f"SELECT COUNT(*) AS n FROM audit_logs{where}", params).fetchone()
            return int(row["n"]) if row else 0
        finally:
            conn.close()

    def delete_audit_logs_older_than(self, cutoff_ms: int) -> int:
        conn = self.connect()
        try:
            cur = conn.execute("DELETE FROM audit_logs WHERE ts_ms < ?", (int(cutoff_ms),))
            conn.commit()
            return int(cur.rowcount)
        finally:
            conn.close()
