from __future__ import annotations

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
    ],
    "export_jobs": [
        ("actual_start_ms", "INTEGER"),
        ("actual_end_ms", "INTEGER"),
    ],
}

SEGMENT_STATUSES = ("available", "missing", "corrupted")


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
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
    )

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

        Returns ``{"id", "created", "row", "previous_thumbnail_path"}``.

        Uses ``BEGIN IMMEDIATE`` so two concurrent requests with the same
        ``(camera_id, external_id)`` serialise: the second one sees the row
        written by the first and updates it instead of raising IntegrityError.

        ``provided`` names the optional request fields that were explicitly
        present in the payload (even when null); each of caption / caption_json
        / model / prompt_version / person_count / confidence / source is
        updated independently. When ``provided`` is None, non-None values are
        treated as provided.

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
                            "row": dict(row) if row else values,
                            "previous_thumbnail_path": None,
                        }

                    event_id = str(existing["id"])
                    previous_thumbnail = existing["thumbnail_path"]
                    fields: dict[str, Any] = {"updated_at_ms": now}
                    if "raw_json" in data:
                        fields["raw_json"] = data["raw_json"]

                    for key in self._EVENT_OPTIONAL_INPUTS:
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

                    updates = [f"{key} = ?" for key in fields]
                    values = list(fields.values())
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
