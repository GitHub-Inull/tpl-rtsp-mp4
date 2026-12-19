from __future__ import annotations

import json
import logging
import shutil
import threading
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Database
from .utils import now_ms

LOGGER = logging.getLogger(__name__)


# ---- recorder status reader (shared by /api/health and retention) -------


def read_recorder_status(settings: Settings) -> dict[str, Any] | None:
    """Read status/recorder.json written by the recorder child. Never raises."""
    path = settings.recorder_status_path
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def recorder_status_fresh(
    payload: dict[str, Any] | None,
    *,
    now: int | None = None,
    stale_seconds: int = 15,
) -> bool:
    if not payload:
        return False
    try:
        updated = int(payload.get("updated_at_ms") or 0)
    except (TypeError, ValueError):
        return False
    if updated <= 0:
        return False
    stamp = int(now if now is not None else now_ms())
    return (stamp - updated) <= max(1, int(stale_seconds)) * 1000


class RetentionManager:
    """Background retention / disk-watermark cleanup.

    All retention day values default to 0 (disabled) in code so an upgrade
    cannot silently delete recordings. ``MIN_FREE_SPACE_GB`` /
    ``MIN_FREE_SPACE_PERCENT`` also default to 0 (disabled).

    Safety rules:
      * files are removed only after the matching DB row is selected for
        deletion; the row is removed only when the file is gone;
      * the recorder's active ``last_segment_path`` (fresh status), any segment
        ending inside the recent-write window (max(SEGMENT_SECONDS, 60s)) and
        any segment whose interval overlaps a pending event's requested range
        are never deleted;
      * queued/running export jobs and pending events are never deleted;
      * failures are logged and recorded in ``last_error``; they never abort the
        thread or crash the web/worker processes.
    """

    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False
        self._lock = threading.Lock()
        self.last_run_ms: int | None = None
        self.last_error: str | None = None
        self.last_deleted: dict[str, int] = {
            "segments": 0,
            "events": 0,
            "exports": 0,
            "temp_files": 0,
            "bytes_freed": 0,
            "audit_logs": 0,
            "sessions": 0,
        }
        self.last_watermark_freed_bytes = 0

    # ---- lifecycle ----------------------------------------------------

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="retention", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:  # pragma: no cover - run_once protects itself
                LOGGER.exception("retention iteration failed")
            self._stop.wait(max(1, self.settings.retention_interval_seconds))

    # ---- configuration helpers ---------------------------------------

    @property
    def record_retention_enabled(self) -> bool:
        return self.settings.record_retention_days > 0

    @property
    def event_retention_enabled(self) -> bool:
        return self.settings.event_retention_days > 0

    @property
    def export_retention_enabled(self) -> bool:
        return self.settings.export_retention_days > 0

    @property
    def audit_log_retention_enabled(self) -> bool:
        return self.settings.audit_log_retention_days > 0

    def watermark_target_bytes(self, total_bytes: int | None = None) -> int:
        gb_bytes = max(0.0, self.settings.min_free_space_gb) * 1024**3
        pct = max(0.0, self.settings.min_free_space_percent) / 100.0
        total = int(total_bytes or 0)
        return int(max(gb_bytes, total * pct))

    @staticmethod
    def _disk_usage(settings: Settings):
        try:
            return shutil.disk_usage(str(settings.data_dir))
        except OSError:
            return None

    def _under(self, path: Path, root: Path) -> bool:
        try:
            path.resolve().relative_to(root.resolve())
            return True
        except (ValueError, OSError):
            return False

    # ---- health -------------------------------------------------------

    def health_fields(self) -> dict[str, Any]:
        usage = self._disk_usage(self.settings)
        free = int(usage.free) if usage else 0
        total = int(usage.total) if usage else 0
        target = self.watermark_target_bytes(total) if total else 0
        disk_low = bool(target > 0 and total > 0 and free < target)
        return {
            "disk_free_bytes": free,
            "disk_total_bytes": total,
            "disk_free_percent": round(free * 100.0 / total, 2) if total else 0.0,
            "disk_low": disk_low,
            "disk_watermark_bytes": int(target),
            "retention_enabled": bool(
                self.record_retention_enabled
                or self.event_retention_enabled
                or self.export_retention_enabled
                or self.audit_log_retention_enabled
                or target > 0
            ),
            "retention_last_run_ms": int(self.last_run_ms or 0),
            "retention_last_error": self.last_error,
            "retention_last_deleted_segments": int(self.last_deleted.get("segments", 0)),
            "retention_last_deleted_events": int(self.last_deleted.get("events", 0)),
            "retention_last_deleted_exports": int(self.last_deleted.get("exports", 0)),
            "retention_last_deleted_audit_logs": int(self.last_deleted.get("audit_logs", 0)),
            "retention_last_deleted_sessions": int(self.last_deleted.get("sessions", 0)),
            "retention_watermark_freed_bytes": int(self.last_watermark_freed_bytes),
        }

    # ---- run ----------------------------------------------------------

    def run_once(self) -> dict[str, Any]:
        with self._lock:
            started = now_ms()
            result: dict[str, Any] = {
                "segments": 0,
                "events": 0,
                "exports": 0,
                "temp_files": 0,
                "bytes_freed": 0,
                "watermark_freed_bytes": 0,
                "audit_logs": 0,
                "sessions": 0,
                "errors": 0,
            }
            errors: list[str] = []
            try:
                protected_paths, protected_ranges = self._protection(started)
                if self.record_retention_enabled:
                    cutoff = started - int(self.settings.record_retention_days * 86400 * 1000)
                    self._cleanup_segments(
                        cutoff, protected_paths, protected_ranges, started, result, errors
                    )
                if self.event_retention_enabled:
                    cutoff = started - int(self.settings.event_retention_days * 86400 * 1000)
                    self._cleanup_events(cutoff, result, errors)
                if self.export_retention_enabled:
                    cutoff = started - int(self.settings.export_retention_days * 86400 * 1000)
                    self._cleanup_exports(cutoff, result, errors)
                self._watermark_cleanup(
                    protected_paths, protected_ranges, started, result, errors
                )
                self._cleanup_temp_files(started, result, errors)
                self._cleanup_expired_sessions(started, result, errors)
                if self.audit_log_retention_enabled:
                    cutoff = started - int(
                        self.settings.audit_log_retention_days * 86400 * 1000
                    )
                    self._cleanup_audit_logs(cutoff, result, errors)
            except Exception as exc:
                errors.append(str(exc))
                LOGGER.exception("retention cleanup failed")
            result["errors"] = len(errors)
            self.last_run_ms = now_ms()
            self.last_deleted = {
                "segments": result["segments"],
                "events": result["events"],
                "exports": result["exports"],
                "temp_files": result["temp_files"],
                "bytes_freed": result["bytes_freed"],
                "audit_logs": result["audit_logs"],
                "sessions": result["sessions"],
            }
            self.last_watermark_freed_bytes = result["watermark_freed_bytes"]
            self.last_error = (
                f"{len(errors)} cleanup error(s): {errors[0]}"[:2000] if errors else None
            )
            if self.last_error:
                LOGGER.warning("retention finished with errors: %s", self.last_error)
            if any(
                result[key]
                for key in (
                    "segments",
                    "events",
                    "exports",
                    "temp_files",
                    "watermark_freed_bytes",
                    "audit_logs",
                    "sessions",
                )
            ):
                LOGGER.info(
                    "retention run: segments=%s events=%s exports=%s temp=%s bytes=%s "
                    "watermark_bytes=%s audit_logs=%s sessions=%s",
                    result["segments"],
                    result["events"],
                    result["exports"],
                    result["temp_files"],
                    result["bytes_freed"],
                    result["watermark_freed_bytes"],
                    result["audit_logs"],
                    result["sessions"],
                )
            return result

    # ---- protection ---------------------------------------------------

    def _protection(self, now: int) -> tuple[set[str], list[tuple[int, int]]]:
        protected_paths: set[str] = set()
        status = read_recorder_status(self.settings)
        if recorder_status_fresh(
            status, now=now, stale_seconds=self.settings.recorder_status_max_age_seconds
        ):
            if status and status.get("online") is True and status.get("last_segment_path"):
                protected_paths.add(str(status["last_segment_path"]))
        # If the pending-event ranges cannot be loaded we must not delete
        # anything this round: treating the failure as "no protected ranges"
        # would let retention remove recordings that pending events still need
        # (audit P1-06).  The exception aborts run_once() and is recorded in
        # the health error fields.
        protected_ranges = self.db.pending_event_ranges(self.settings.camera_id)
        protected_ranges += self.db.pending_export_ranges()
        return protected_paths, protected_ranges

    def _is_protected(
        self,
        row: dict[str, Any],
        protected_paths: set[str],
        protected_ranges: list[tuple[int, int]],
        now: int,
    ) -> bool:
        path = str(row.get("path") or "")
        if path in protected_paths:
            return True
        if (row.get("status") or "available") == "recording":
            return True
        try:
            start_ms = int(row.get("start_ms") or 0)
            end_ms = int(row.get("end_ms") or 0)
        except (TypeError, ValueError):
            return True
        if end_ms <= 0:
            return True
        active_grace_ms = max(self.settings.segment_seconds * 1000, 60_000)
        # Never delete a segment that is still being written / just finalized.
        if end_ms >= now - active_grace_ms:
            return True
        # Never delete recording coverage that a pending event still needs.
        margin = max(0, self.settings.range_gap_tolerance_ms)
        for range_start, range_end in protected_ranges:
            if start_ms < range_end + margin and end_ms > range_start - margin:
                return True
        return False

    # ---- low-level deletion -------------------------------------------

    def _unlink_media(self, path: Path) -> tuple[bool, int, str | None]:
        """Returns (deleted, bytes_freed, error_message)."""
        try:
            stat = path.stat()
        except FileNotFoundError:
            return False, 0, None
        except OSError as exc:
            return False, 0, f"{path}: {exc}"
        try:
            path.unlink()
        except FileNotFoundError:
            return False, 0, None
        except OSError as exc:
            return False, 0, f"{path}: {exc}"
        return True, int(stat.st_size), None

    def _unlink_sidecars(self, path: Path) -> None:
        for candidate in (
            Path(str(path) + ".json"),
            path.with_suffix(".json"),
            path.with_suffix(".meta.json"),
        ):
            try:
                if candidate.is_file():
                    candidate.unlink()
            except OSError:
                LOGGER.warning("could not remove sidecar %s", candidate)

    def _delete_segment(
        self,
        row: dict[str, Any],
        result: dict[str, Any],
        errors: list[str],
        *,
        now: int,
        protected_paths: set[str],
        cutoff_ms: int | None,
    ) -> int | None:
        """Delete one segment file + DB row inside a write transaction.

        The candidate list is only a hint: re-read the row and re-query the
        current pending-event / export ranges under ``BEGIN IMMEDIATE`` so a
        source that just became needed is never deleted.  Returns freed bytes
        on success, None when skipped or on error.
        """
        path = Path(str(row["path"]))
        conn = self.db.connect()
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT * FROM segments WHERE path = ?", (str(path),)
            ).fetchone()
            if current is None:
                conn.rollback()
                return None
            current_row = dict(current)
            if (current_row.get("status") or "available") not in (
                "available",
                "missing",
                "corrupted",
            ):
                LOGGER.info(
                    "retention skipped %s: segment status changed after selection", path.name
                )
                conn.rollback()
                return None
            if cutoff_ms is not None and int(current_row.get("end_ms") or 0) >= int(cutoff_ms):
                LOGGER.info(
                    "retention skipped %s: segment is no longer older than the cutoff", path.name
                )
                conn.rollback()
                return None
            ranges = self.db.pending_event_ranges(self.settings.camera_id, conn=conn)
            ranges += self.db.pending_export_ranges(conn=conn)
            if self._is_protected(current_row, protected_paths, ranges, now):
                LOGGER.info(
                    "retention skipped %s: protected by current recording/pending event/export",
                    path.name,
                )
                conn.rollback()
                return None
            deleted, size, error = self._unlink_media(path)
            if error:
                conn.rollback()
                errors.append(error)
                LOGGER.warning("retention could not delete recording %s: %s", path, error)
                return None
            self._unlink_sidecars(path)
            conn.execute("DELETE FROM segments WHERE path = ?", (str(path),))
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            errors.append(f"db delete segment {path.name}: {exc}")
            LOGGER.warning("retention could not remove DB row for %s: %s", path, exc)
            return None
        finally:
            conn.close()
        result["segments"] += 1
        result["bytes_freed"] += int(size)
        return int(size)

    # ---- retention passes ---------------------------------------------

    def _cleanup_segments(
        self,
        cutoff_ms: int,
        protected_paths: set[str],
        protected_ranges: list[tuple[int, int]],
        now: int,
        result: dict[str, Any],
        errors: list[str],
    ) -> None:
        try:
            rows = self.db.segments_older_than(self.settings.camera_id, cutoff_ms)
        except Exception as exc:
            errors.append(f"query old segments: {exc}")
            LOGGER.exception("could not query old segments")
            return
        for row in rows:
            if self._is_protected(row, protected_paths, protected_ranges, now):
                continue
            self._delete_segment(
                row,
                result,
                errors,
                now=now,
                protected_paths=protected_paths,
                cutoff_ms=cutoff_ms,
            )

    def _delete_event_row(
        self,
        row: dict[str, Any],
        result: dict[str, Any],
        errors: list[str],
        *,
        cutoff_ms: int | None = None,
        watermark: bool = False,
    ) -> None:
        event_id = str(row["id"])
        expected_revision = int(row.get("revision") or 1)
        event_dir = self.settings.event_dir
        freed = 0
        conn = self.db.connect()
        conn.isolation_level = None
        try:
            # Hold the SQLite write lock from re-validation through the DB
            # delete.  A concurrent API update (new revision, pending clip)
            # then either commits before our BEGIN and is seen here, or waits
            # until this cleanup is done -- it can never turn the row into a
            # new pending revision between our checks and the removal
            # (audit P1-03/P1-06).
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT * FROM events WHERE id = ?", (event_id,)
            ).fetchone()
            if current is None:
                conn.rollback()
                return
            if int(current["revision"] or 1) != expected_revision:
                conn.rollback()
                return
            if current["clip_status"] == "pending" or current["thumbnail_status"] == "pending":
                conn.rollback()
                return
            if cutoff_ms is not None and int(current["detection_end_ms"] or 0) >= int(cutoff_ms):
                conn.rollback()
                return

            candidates: list[Path] = [event_dir / "clips" / f"{event_id}.log"]
            if current["clip_path"]:
                candidates.append(Path(str(current["clip_path"])))
            if current["thumbnail_path"]:
                candidates.append(Path(str(current["thumbnail_path"])))
            failed = False
            for path in candidates:
                if not self._under(path, event_dir):
                    continue
                deleted, size, error = self._unlink_media(path)
                if error:
                    failed = True
                    errors.append(error)
                    LOGGER.warning("retention could not delete event file %s: %s", path, error)
                    continue
                if deleted:
                    freed += size
            if failed:
                # Keep the event row so the next run can retry; never leave an
                # orphan file behind a deleted row.
                conn.rollback()
                return
            conn.execute(
                "DELETE FROM events WHERE id = ? AND revision = ?",
                (event_id, expected_revision),
            )
            conn.commit()
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            errors.append(f"db delete event {event_id}: {exc}")
            LOGGER.warning("retention could not remove event %s: %s", event_id, exc)
            return
        finally:
            conn.close()
        result["events"] += 1
        result["bytes_freed"] += freed
        if watermark:
            result["watermark_freed_bytes"] += freed

    def _cleanup_events(self, cutoff_ms: int, result: dict[str, Any], errors: list[str]) -> None:
        try:
            rows = self.db.events_older_than(cutoff_ms)
        except Exception as exc:
            errors.append(f"query old events: {exc}")
            LOGGER.exception("could not query old events")
            return
        for row in rows:
            self._delete_event_row(row, result, errors, cutoff_ms=cutoff_ms)

    def _delete_export_row(
        self,
        row: dict[str, Any],
        result: dict[str, Any],
        errors: list[str],
        *,
        watermark: bool = False,
    ) -> None:
        job_id = str(row["id"])
        export_dir = self.settings.export_dir
        freed = 0
        failed = False
        for key in ("output_path", "log_path"):
            value = row.get(key)
            if not value:
                continue
            path = Path(str(value))
            if not self._under(path, export_dir):
                continue
            deleted, size, error = self._unlink_media(path)
            if error:
                failed = True
                errors.append(error)
                LOGGER.warning("retention could not delete export file %s: %s", path, error)
                continue
            if deleted:
                freed += size
        if failed:
            # Keep the export row so the next run can retry; never leave an
            # orphan file behind a deleted row.
            return
        try:
            self.db.delete_export_job(job_id)
        except Exception as exc:
            errors.append(f"db delete export {job_id}: {exc}")
            LOGGER.warning("retention could not remove export %s: %s", job_id, exc)
            return
        result["exports"] += 1
        result["bytes_freed"] += freed
        if watermark:
            result["watermark_freed_bytes"] += freed

    def _cleanup_exports(self, cutoff_ms: int, result: dict[str, Any], errors: list[str]) -> None:
        try:
            rows = self.db.exports_older_than(cutoff_ms)
        except Exception as exc:
            errors.append(f"query old exports: {exc}")
            LOGGER.exception("could not query old exports")
            return
        for row in rows:
            self._delete_export_row(row, result, errors)

    # ---- disk watermark -------------------------------------------------

    def _watermark_cleanup(
        self,
        protected_paths: set[str],
        protected_ranges: list[tuple[int, int]],
        now: int,
        result: dict[str, Any],
        errors: list[str],
    ) -> None:
        usage = self._disk_usage(self.settings)
        if usage is None:
            return
        target = self.watermark_target_bytes(usage.total)
        if target <= 0 or usage.free >= target:
            return
        free = int(usage.free)
        LOGGER.warning(
            "disk free %s bytes is below watermark %s bytes; cleaning oldest files",
            free,
            target,
        )

        def _refresh_or_stop() -> bool:
            """Re-measure free space; on failure stop the whole watermark pass.

            Keeping the previous (low) value would make the loop keep deleting
            even though we can no longer tell whether the target was reached
            (review R2).
            """
            nonlocal free
            current = self._disk_usage(self.settings)
            if current is None:
                errors.append(
                    "could not re-check disk free space; stopping watermark cleanup"
                )
                LOGGER.warning("retention watermark stopped: disk usage re-check failed")
                return False
            free = int(current.free)
            return True

        # 1) oldest recording segments
        if free < target:
            try:
                segments = self.db.segments_older_than(self.settings.camera_id, None)
            except Exception as exc:
                errors.append(f"query segments for watermark: {exc}")
                segments = []
            for row in segments:
                if free >= target:
                    break
                if self._is_protected(row, protected_paths, protected_ranges, now):
                    continue
                freed = self._delete_segment(
                    row,
                    result,
                    errors,
                    now=now,
                    protected_paths=protected_paths,
                    cutoff_ms=None,
                )
                if freed is not None:
                    result["watermark_freed_bytes"] += freed
                    if not _refresh_or_stop():
                        break
        # 2) oldest completed exports
        if free < target:
            try:
                exports = self.db.exports_older_than(None)
            except Exception as exc:
                errors.append(f"query exports for watermark: {exc}")
                exports = []
            for row in exports:
                if free >= target:
                    break
                self._delete_export_row(row, result, errors, watermark=True)
                if not _refresh_or_stop():
                    break
        # 3) oldest non-pending events (clip/thumbnail files + metadata)
        if free < target:
            try:
                events = self.db.events_older_than(None)
            except Exception as exc:
                errors.append(f"query events for watermark: {exc}")
                events = []
            for row in events:
                if free >= target:
                    break
                self._delete_event_row(row, result, errors, watermark=True)
                if not _refresh_or_stop():
                    break

    # ---- auth sessions / audit logs -----------------------------------

    def _cleanup_expired_sessions(
        self, now: int, result: dict[str, Any], errors: list[str]
    ) -> None:
        """Expired auth sessions are always pruned (cheap, bounded table)."""
        try:
            result["sessions"] = self.db.delete_expired_sessions(now)
        except Exception as exc:
            errors.append(f"cleanup expired sessions: {exc}")
            LOGGER.exception("could not delete expired auth sessions")

    def _cleanup_audit_logs(
        self, cutoff_ms: int, result: dict[str, Any], errors: list[str]
    ) -> None:
        try:
            result["audit_logs"] = self.db.delete_audit_logs_older_than(cutoff_ms)
        except Exception as exc:
            errors.append(f"cleanup old audit logs: {exc}")
            LOGGER.exception("could not delete old audit logs")

    # ---- stale temp files ---------------------------------------------

    @staticmethod
    def _tree_size(root: Path) -> int:
        total = 0
        try:
            for child in root.rglob("*"):
                try:
                    if child.is_file():
                        total += int(child.stat().st_size)
                except OSError:
                    continue
        except OSError:
            return total
        return total

    def _cleanup_temp_files(self, now: int, result: dict[str, Any], errors: list[str]) -> None:
        max_age_ms = max(60, self.settings.retention_temp_max_age_seconds) * 1000
        cache_clips = self.settings.cache_dir / "clips"
        # Work directories under cache/clips belong to an in-flight clip while
        # FFmpeg runs (up to CLIP_TIMEOUT_SECONDS); only clean them once they are
        # older than both the temp age and the clip timeout + margin.
        cache_dir_age_ms = max(
            max_age_ms, (max(1, self.settings.clip_timeout_seconds) + 60) * 1000
        )
        directories = (
            self.settings.export_dir,
            self.settings.event_dir / "clips",
            self.settings.event_dir / "thumbnails",
            cache_clips,
        )
        for directory in directories:
            try:
                entries = list(directory.iterdir())
            except OSError:
                continue
            for entry in entries:
                try:
                    stat = entry.stat()
                    age_ms = now - int(stat.st_mtime * 1000)
                    if entry.is_dir():
                        # Only cache/clips work directories are cleaned here;
                        # HLS session dirs and active job dirs are never touched.
                        if directory == cache_clips and age_ms >= cache_dir_age_ms:
                            size = self._tree_size(entry)
                            shutil.rmtree(entry, ignore_errors=True)
                            result["temp_files"] += 1
                            result["bytes_freed"] += size
                        continue
                    if not entry.is_file():
                        continue
                    name = entry.name
                    if not (
                        name.startswith(".tmp-")
                        or name.endswith(".tmp")
                        or ".thumb-" in name
                    ):
                        continue
                    if age_ms < max_age_ms:
                        continue
                except OSError:
                    continue
                deleted, size, error = self._unlink_media(entry)
                if error:
                    errors.append(error)
                    continue
                if deleted:
                    result["temp_files"] += 1
                    result["bytes_freed"] += size
