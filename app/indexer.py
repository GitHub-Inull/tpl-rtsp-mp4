from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Iterable

from .config import Settings
from .db import Database
from .probe import ProbeError, probe_keyframes, probe_media
from .utils import now_ms, resolve_segment_start_ms

LOGGER = logging.getLogger(__name__)
MEDIA_EXTENSIONS = {".mp4", ".m4v", ".mov"}


class RecordingIndexer:
    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_scan_ms: int | None = None
        self.last_error: str | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="recording-indexer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        if self.settings.index_on_start:
            self._safe_scan()
        while not self._stop.is_set():
            self._wake.wait(timeout=self.settings.index_interval_seconds)
            self._wake.clear()
            if self._stop.is_set():
                break
            self._safe_scan()

    def _safe_scan(self) -> None:
        try:
            self.scan_once()
            self.last_scan_ms = now_ms()
            self.last_error = None
        except Exception as exc:  # keep the indexer alive
            self.last_error = str(exc)
            LOGGER.exception("recording scan failed")

    def _iter_media_files(self) -> Iterable[Path]:
        root = self.settings.record_dir
        if not root.exists():
            return []
        files: list[Path] = []
        for path in root.rglob("*"):
            try:
                if path.is_file() and path.suffix.lower() in MEDIA_EXTENSIONS:
                    files.append(path)
            except OSError:
                continue
        # Recent files first: useful after a restart when the archive is large.
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        return files

    def scan_once(self) -> None:
        now = now_ms()
        stable_ms = self.settings.index_stable_seconds * 1000
        indexed = 0
        for path in self._iter_media_files():
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size <= 0:
                continue
            if now - int(stat.st_mtime * 1000) < stable_ms:
                continue

            existing = self.db.get_segment(str(path))
            if existing and existing.get("mtime_ns") == stat.st_mtime_ns and existing.get("size_bytes") == stat.st_size:
                continue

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
                continue

            duration_ms = int(info["duration_ms"])
            data = {
                "camera_id": self.settings.camera_id,
                "path": str(path),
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
            }
            self.db.upsert_segment(data)
            indexed += 1
            LOGGER.info(
                "indexed %s start=%s duration=%sms frames=%s keyframes=%s",
                path.name,
                start_ms,
                duration_ms,
                info.get("width"),
                len(keyframes),
            )
        if indexed:
            LOGGER.info("index scan complete: %s new/updated file(s)", indexed)
