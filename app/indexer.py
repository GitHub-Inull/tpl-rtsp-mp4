from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Database
from .probe import ProbeError, probe_keyframes, probe_media
from .utils import now_ms, resolve_segment_start_ms

LOGGER = logging.getLogger(__name__)
MEDIA_EXTENSIONS = {".mp4", ".m4v", ".mov"}
_DATE_DIR_RE = re.compile(r"^\d{8}$")
_HEARTBEAT_SECONDS = 2.0


class RecordingIndexer:
    """Recording indexer with incremental recent-dir scanning, low-frequency
    full validation, missing-file invalidation/recovery and mount-outage
    protection.

    Status model (segments.status):
      available  indexed and playable; used by range resolution
      missing    file disappeared for INDEX_MISSING_CONFIRMATIONS full scans
      corrupted  file is stable on disk but can no longer be probed
      recording  reserved for a segment currently being written
    """

    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._started = False
        self._force_full = False
        self.last_scan_ms: int | None = None
        self.last_full_scan_ms: int | None = None
        self.last_error: str | None = None
        self.last_heartbeat_ms: int | None = None
        self.last_scan_mode: str | None = None
        self.last_mount_outage = False

    # ---- lifecycle ----------------------------------------------------

    def start(self) -> None:
        self._started = True
        self._stop.clear()
        self._wake.clear()
        self.last_heartbeat_ms = now_ms()
        self._thread = threading.Thread(target=self._run, name="recording-indexer", daemon=True)
        self._thread.start()
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, name="indexer-heartbeat", daemon=True
        )
        self._heartbeat_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for thread in (self._thread, self._heartbeat_thread):
            if thread:
                thread.join(timeout=5)

    def wake(self, full: bool = False) -> None:
        if full:
            self._force_full = True
        self._wake.set()

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            self.last_heartbeat_ms = now_ms()
            if self._stop.wait(_HEARTBEAT_SECONDS):
                break
            thread = self._thread
            if thread is not None and not thread.is_alive():
                break

    def is_healthy(self, now: int | None = None) -> bool:
        # Before lifespan start (tests importing the module without starting
        # the service) there is no failure to report yet.
        if not self._started:
            return True
        thread = self._thread
        if thread is None or not thread.is_alive():
            return False
        heartbeat = self.last_heartbeat_ms or 0
        if heartbeat <= 0:
            return False
        stamp = int(now if now is not None else now_ms())
        return (stamp - heartbeat) <= self.settings.indexer_heartbeat_stale_seconds * 1000

    def health_fields(self, now: int | None = None) -> dict[str, Any]:
        stamp = int(now if now is not None else now_ms())
        return {
            "indexer_healthy": self.is_healthy(stamp),
            "indexer_last_scan_ms": int(self.last_scan_ms or 0),
            "indexer_last_full_scan_ms": int(self.last_full_scan_ms or 0),
            "indexer_last_error": self.last_error,
            "indexer_last_scan_mode": self.last_scan_mode,
            "indexer_mount_outage": bool(self.last_mount_outage),
        }

    # ---- loop ---------------------------------------------------------

    def _run(self) -> None:
        if self.settings.index_on_start:
            self._safe_scan(full=True)
        else:
            # Normalise existing near-contiguous boundaries even when the
            # startup scan is disabled.
            self._snap_boundaries(None)
        interval_ms = self.settings.index_full_scan_interval_seconds * 1000
        next_full_ms = now_ms() + interval_ms if interval_ms > 0 else None
        while not self._stop.is_set():
            self._wake.wait(timeout=self.settings.index_interval_seconds)
            self._wake.clear()
            if self._stop.is_set():
                break
            now = now_ms()
            force_full = self._force_full
            self._force_full = False
            full = force_full or (next_full_ms is not None and now >= next_full_ms)
            self._safe_scan(full=full)
            if full and interval_ms > 0:
                next_full_ms = now_ms() + interval_ms

    def _safe_scan(self, full: bool) -> None:
        try:
            stats = self.scan_once(full=full)
            self.last_scan_ms = now_ms()
            self.last_scan_mode = stats.get("mode")
            if full:
                self.last_full_scan_ms = self.last_scan_ms
            self.last_mount_outage = bool(stats.get("mount_outage"))
            self.last_error = stats.get("last_probe_error") or stats.get("last_scan_error")
        except Exception as exc:  # keep the indexer alive
            self.last_error = str(exc)[:2000]
            LOGGER.exception("recording scan failed")

    def _snap_boundaries(self, since_ms: int | None = None) -> int:
        """Snap ms-level boundary gaps/overlaps (SEGMENT_BOUNDARY_SNAP_MS)."""
        snap_ms = int(getattr(self.settings, "segment_boundary_snap_ms", 0) or 0)
        if snap_ms <= 0:
            return 0
        try:
            changed = self.db.snap_segment_boundaries(
                self.settings.camera_id, snap_ms, since_ms=since_ms
            )
        except Exception:
            LOGGER.exception("could not snap segment boundaries")
            return 0
        if changed:
            LOGGER.info(
                "snapped %s near-contiguous segment boundar(ies) (<=%sms)",
                changed,
                snap_ms,
            )
        return changed

    # ---- scanning -----------------------------------------------------

    def _iter_media_files(
        self, *, full: bool, recent_cutoff_ms: int, cutoff_day: str
    ) -> tuple[list[tuple[Path, os.stat_result]], list[str]]:
        root = self.settings.record_dir
        found: list[tuple[Path, os.stat_result]] = []
        traversal_errors: list[str] = []

        def _onerror(exc: OSError) -> None:
            traversal_errors.append(str(exc))

        for dirpath, dirnames, filenames in os.walk(root, onerror=_onerror):
            if not full:
                dirnames[:] = [
                    name
                    for name in dirnames
                    if not (_DATE_DIR_RE.match(name) and name < cutoff_day)
                ]
            base = Path(dirpath)
            for name in filenames:
                path = base / name
                if path.suffix.lower() not in MEDIA_EXTENSIONS:
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if not full:
                    in_recent_dir = any(
                        _DATE_DIR_RE.match(part) and part >= cutoff_day
                        for part in path.parts
                    )
                    if not in_recent_dir and int(stat.st_mtime * 1000) < recent_cutoff_ms:
                        continue
                found.append((path, stat))
        # Recent files first: useful after a restart when the archive is large.
        found.sort(key=lambda item: item[1].st_mtime_ns, reverse=True)
        return found, traversal_errors

    @staticmethod
    def _path_in_recent_date_dir(path_str: str, cutoff_day: str) -> bool:
        for part in Path(path_str).parts:
            if _DATE_DIR_RE.match(part) and part >= cutoff_day:
                return True
        return False

    @staticmethod
    def _sidecar_mtime_ns(path: Path) -> int:
        best = 0
        candidates = (
            Path(str(path) + ".json"),
            path.with_suffix(".json"),
            path.with_suffix(".meta.json"),
        )
        for candidate in candidates:
            try:
                if candidate.is_file():
                    value = int(candidate.stat().st_mtime_ns)
                    if value > best:
                        best = value
            except OSError:
                continue
        return best

    def _refresh_timing(
        self,
        path: Path,
        existing: dict[str, Any],
        sidecar_mtime_ns: int,
        now: int,
    ) -> bool:
        """Update start/end after a sidecar change (or recover a missing file
        whose stat is unchanged) without running ffprobe again."""
        duration_ms = int(existing.get("duration_ms") or 0)
        if duration_ms <= 0:
            return False
        try:
            start_ms = int(resolve_segment_start_ms(path, duration_ms))
        except (OSError, ValueError):
            return False
        end_ms = start_ms + duration_ms
        return self.db.refresh_segment_timing(
            str(path),
            start_ms=start_ms,
            end_ms=end_ms,
            sidecar_mtime_ns=sidecar_mtime_ns,
            indexed_at_ms=now,
        )

    def scan_once(self, full: bool = True) -> dict[str, Any]:
        """Run one scan pass.

        ``full=True`` traverses the whole archive and validates missing files.
        ``full=False`` only looks at recent date directories / recently
        modified files (fast path used between periodic full scans).
        Direct callers (including tests) default to a full scan.
        """
        now = now_ms()
        mode = "full" if full else "incremental"
        stats: dict[str, Any] = {
            "mode": mode,
            "indexed": 0,
            "missing_marked": 0,
            "recovered": 0,
            "corrupted": 0,
            "scanned_files": 0,
            "mount_outage": False,
            "boundaries_snapped": 0,
            "last_probe_error": None,
            "last_scan_error": None,
        }
        camera_id = self.settings.camera_id
        root = self.settings.record_dir
        camera_dir = self.settings.record_camera_dir
        if not root.is_dir():
            LOGGER.warning(
                "recording root %s is unavailable; index preserved (no files marked missing)",
                root,
            )
            stats["mount_outage"] = True
            stats["last_scan_error"] = f"recording root is unavailable: {root}"
            return stats

        stable_ms = self.settings.index_stable_seconds * 1000
        confirmations = max(1, self.settings.index_missing_confirmations)
        recent_cutoff_ms = now - self.settings.index_recent_days * 86400 * 1000
        cutoff_day = datetime.fromtimestamp(
            recent_cutoff_ms / 1000, tz=timezone.utc
        ).strftime("%Y%m%d")

        existing_rows = {
            str(row["path"]): row for row in self.db.segment_summaries(camera_id)
        }
        found, traversal_errors = self._iter_media_files(
            full=full, recent_cutoff_ms=recent_cutoff_ms, cutoff_day=cutoff_day
        )
        stats["scanned_files"] = len(found)
        found_paths = {str(path) for path, _stat in found}
        camera_dir_ok = camera_dir.is_dir()

        # ---- missing-file invalidation --------------------------------
        if full:
            scope_rows = list(existing_rows.values())
        else:
            scope_rows = [
                row
                for row in existing_rows.values()
                if int(row.get("start_ms") or 0) >= recent_cutoff_ms
                or self._path_in_recent_date_dir(str(row.get("path") or ""), cutoff_day)
            ]
        missing_candidates = [
            row
            for row in scope_rows
            if str(row.get("path")) not in found_paths
            and (row.get("status") or "available") != "missing"
        ]

        mount_outage = bool(traversal_errors) or not camera_dir_ok
        if missing_candidates:
            existing_in_scope = len(scope_rows)
            if existing_in_scope > 0 and not found_paths:
                mount_outage = True
            if (
                existing_in_scope >= 10
                and len(missing_candidates)
                > self.settings.index_missing_max_ratio * existing_in_scope
            ):
                mount_outage = True
            if not camera_dir_ok:
                LOGGER.warning(
                    "camera recording directory %s is unavailable; deferring missing-file invalidation",
                    camera_dir,
                )
            elif mount_outage:
                LOGGER.warning(
                    "possible recording mount outage (%s candidate(s) missing of %s, %s file(s) found); "
                    "deferring missing-file invalidation",
                    len(missing_candidates),
                    existing_in_scope,
                    len(found_paths),
                )
        stats["mount_outage"] = mount_outage

        if missing_candidates and not mount_outage:
            for row in missing_candidates:
                path_str = str(row["path"])
                new_count = int(row.get("missing_count") or 0) + 1
                if new_count >= confirmations:
                    if self.db.set_segment_status(
                        path_str, "missing", missing_count=new_count, indexed_at_ms=now
                    ):
                        stats["missing_marked"] += 1
                        LOGGER.warning(
                            "recording %s is missing after %s scan(s); excluded from range resolution",
                            Path(path_str).name,
                            new_count,
                        )
                else:
                    self.db.update_segment_missing_count(path_str, new_count)

        # ---- index / recover / sidecar refresh -------------------------
        probe_errors: list[str] = []
        for path, stat in found:
            path_str = str(path)
            if stat.st_size <= 0:
                continue
            if now - int(stat.st_mtime * 1000) < stable_ms:
                continue
            existing = existing_rows.get(path_str)
            sidecar_mtime = self._sidecar_mtime_ns(path)
            same_stat = bool(
                existing
                and existing.get("size_bytes") == stat.st_size
                and existing.get("mtime_ns") == stat.st_mtime_ns
            )
            if same_stat:
                existing_status = existing.get("status") or "available"
                sidecar_same = existing.get("sidecar_mtime_ns") == sidecar_mtime
                if existing_status == "available":
                    if sidecar_same:
                        if int(existing.get("missing_count") or 0) != 0:
                            self.db.update_segment_missing_count(path_str, 0)
                        continue
                    if self._refresh_timing(path, existing, sidecar_mtime, now):
                        stats["indexed"] += 1
                        LOGGER.info("re-indexed %s after sidecar update", path.name)
                        continue
                elif existing_status == "missing":
                    # The file reappeared with the same stat: trust the data
                    # that was validated when it was first indexed.
                    if sidecar_same:
                        if self.db.set_segment_status(
                            path_str, "available", missing_count=0, indexed_at_ms=now
                        ):
                            stats["recovered"] += 1
                            LOGGER.info("recording %s is available again", path.name)
                        continue
                    if self._refresh_timing(path, existing, sidecar_mtime, now):
                        stats["recovered"] += 1
                        stats["indexed"] += 1
                        LOGGER.info(
                            "recording %s recovered after sidecar update", path.name
                        )
                        continue
                # Fall through to a full probe when stat changed, the segment was
                # marked corrupted (never recover without a successful probe), or
                # the fast refresh was not possible.

            try:
                info = probe_media(self.settings, path)
                start_ms = resolve_segment_start_ms(path, info["duration_ms"])
                keyframes = probe_keyframes(
                    self.settings,
                    path,
                    start_offset_ms=int(info.get("start_time_ms") or 0),
                )
            except (ProbeError, OSError, ValueError) as exc:
                LOGGER.warning("could not index %s: %s", path, exc)
                probe_errors.append(f"{path.name}: {exc}")
                if existing:
                    new_count = int(existing.get("missing_count") or 0) + 1
                    if new_count >= confirmations:
                        self.db.set_segment_status(
                            path_str, "corrupted", missing_count=new_count, indexed_at_ms=now
                        )
                        stats["corrupted"] += 1
                    else:
                        self.db.update_segment_missing_count(path_str, new_count)
                continue

            duration_ms = int(info["duration_ms"])
            data = {
                "camera_id": camera_id,
                "path": path_str,
                "start_ms": int(start_ms),
                "duration_ms": duration_ms,
                "end_ms": int(start_ms) + duration_ms,
                "size_bytes": int(stat.st_size),
                "mtime_ns": int(stat.st_mtime_ns),
                "video_codec": info.get("video_codec"),
                "width": info.get("width"),
                "height": info.get("height"),
                "fps": info.get("fps"),
                "pix_fmt": info.get("pix_fmt"),
                "audio_codec": info.get("audio_codec"),
                "audio_sample_rate": info.get("audio_sample_rate"),
                "audio_channels": info.get("audio_channels"),
                "keyframes_ms": json.dumps(keyframes),
                "indexed_at_ms": now,
                "status": "available",
                "missing_count": 0,
                "sidecar_mtime_ns": sidecar_mtime,
            }
            self.db.upsert_segment(data)
            stats["indexed"] += 1
            if existing and (existing.get("status") or "available") != "available":
                stats["recovered"] += 1
            LOGGER.info(
                "indexed %s start=%s duration=%sms frames=%s keyframes=%s",
                path.name,
                start_ms,
                duration_ms,
                info.get("width"),
                len(keyframes),
            )

        # Snap ms-level boundary gaps/overlaps after indexing so exact/event
        # clips see contiguous coverage where the recorder really was
        # contiguous. Real gaps beyond the snap distance remain real gaps.
        snap_ms = int(getattr(self.settings, "segment_boundary_snap_ms", 0) or 0)
        if snap_ms > 0:
            since_ms = None if full else max(0, recent_cutoff_ms - snap_ms - 60_000)
            stats["boundaries_snapped"] = self._snap_boundaries(since_ms)

        if probe_errors:
            stats["last_probe_error"] = (
                f"{len(probe_errors)} file(s) could not be indexed: {probe_errors[0]}"
            )[:2000]
        if traversal_errors:
            stats["last_scan_error"] = (
                f"scan traversal error(s): {traversal_errors[0]}"
            )[:2000]
        if stats["indexed"] or stats["missing_marked"] or stats["recovered"] or stats["corrupted"]:
            LOGGER.info(
                "index scan complete (%s): indexed=%s recovered=%s missing=%s corrupted=%s",
                mode,
                stats["indexed"],
                stats["recovered"],
                stats["missing_marked"],
                stats["corrupted"],
            )
        return stats
