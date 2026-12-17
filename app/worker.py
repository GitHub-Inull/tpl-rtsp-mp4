from __future__ import annotations

import logging
import threading
from pathlib import Path

from .config import Settings
from .db import Database
from .media import (
    HlsManager,
    MediaError,
    RangeUnavailableError,
    extract_thumbnail,
    extract_thumbnail_from_segment,
    resolve_range,
    run_clip,
    update_export_progress,
)
from .utils import now_ms

LOGGER = logging.getLogger(__name__)


class MediaWorker:
    """Single media worker.

    A J3455 NAS should not run multiple heavy FFmpeg jobs at once. Exports have
    priority; event clip/thumbnail generation is processed between exports.
    HLS playback sessions are managed separately because they are user
    initiated.
    """

    def __init__(self, settings: Settings, db: Database, hls: HlsManager):
        self.settings = settings
        self.db = db
        self.hls = hls
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.db.requeue_interrupted_exports()
        self._thread = threading.Thread(target=self._run, name="media-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.hls.cleanup()
                did_work = False

                job = self.db.claim_next_export_job()
                if job:
                    self._process_export(job)
                    did_work = True

                if not did_work:
                    did_work = self._process_one_event()

                if not did_work:
                    self._wake.wait(timeout=2.0)
                    self._wake.clear()
            except Exception:
                LOGGER.exception("media worker iteration failed")
                self._stop.wait(2.0)

    # ---- exports ------------------------------------------------------

    def _process_export(self, job: dict) -> None:
        job_id = str(job["id"])
        output_path = Path(job.get("output_path") or (self.settings.export_dir / f"{job_id}.mp4"))
        log_path = Path(job.get("log_path") or (self.settings.export_dir / f"{job_id}.log"))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.db.update_export_job(job_id, {"status": "running", "progress": 0, "output_path": str(output_path), "log_path": str(log_path)})

            def progress(value: float) -> None:
                update_export_progress(self.db, job_id, value)

            self.run_clip_with_progress(
                camera_id=str(job["camera_id"]),
                start_ms=int(job["start_ms"]),
                end_ms=int(job["end_ms"]),
                exact=bool(job.get("exact")),
                height=int(job.get("height") or 0),
                output_path=output_path,
                log_path=log_path,
                progress_cb=progress,
            )
            self.db.update_export_job(
                job_id,
                {
                    "status": "done",
                    "progress": 1,
                    "output_path": str(output_path),
                    "finished_at_ms": now_ms(),
                    "error": None,
                },
            )
            LOGGER.info("export %s completed: %s", job_id, output_path)
        except Exception as exc:
            LOGGER.exception("export %s failed", job_id)
            self.db.update_export_job(
                job_id,
                {
                    "status": "failed",
                    "error": str(exc)[-4000:],
                    "finished_at_ms": now_ms(),
                },
            )

    def run_clip_with_progress(
        self,
        *,
        camera_id: str,
        start_ms: int,
        end_ms: int,
        exact: bool,
        height: int,
        output_path: Path,
        log_path: Path,
        progress_cb=None,
    ) -> tuple[int, int]:
        return run_clip(
            self.settings,
            self.db,
            camera_id=camera_id,
            start_ms=start_ms,
            end_ms=end_ms,
            exact=exact,
            height=height,
            output_path=output_path,
            log_path=log_path,
            preset=self.settings.export_preset,
            crf=self.settings.export_crf,
            progress_cb=progress_cb,
        )

    # ---- events -------------------------------------------------------

    def _process_one_event(self) -> bool:
        for event in self.db.pending_events(limit=50):
            try:
                if self._process_event(event):
                    return True
            except Exception:
                LOGGER.exception("event %s processing failed", event.get("id"))
        return False

    def _process_event(self, event: dict) -> bool:
        event_id = str(event["id"])
        camera_id = str(event["camera_id"])
        did_work = False

        event_clip_enabled = self.settings.event_clip_enabled
        if not event_clip_enabled and event.get("clip_status") == "pending":
            self.db.update_event(
                event_id,
                {"clip_status": "disabled", "clip_error": None},
            )
            event["clip_status"] = "disabled"
            did_work = True

        if event_clip_enabled and event.get("clip_status") == "pending":
            clip_start = int(event.get("clip_start_ms") or event["detection_start_ms"])
            clip_end = int(event.get("clip_end_ms") or event["detection_end_ms"])
            try:
                resolve_range(self.db, camera_id, clip_start, clip_end)
            except RangeUnavailableError:
                # The hour file containing this event has not been finalized
                # and indexed yet. Try again later.
                pass
            except MediaError as exc:
                self.db.update_event(
                    event_id,
                    {"clip_status": "failed", "clip_error": str(exc)[-2000:]},
                )
                did_work = True
            else:
                output_path = self.settings.event_dir / "clips" / f"{event_id}.mp4"
                log_path = self.settings.event_dir / "clips" / f"{event_id}.log"
                try:
                    actual_start, actual_end = run_clip(
                        self.settings,
                        self.db,
                        camera_id=camera_id,
                        start_ms=clip_start,
                        end_ms=clip_end,
                        exact=self.settings.event_clip_transcode,
                        height=self.settings.event_clip_height,
                        output_path=output_path,
                        log_path=log_path,
                        preset=self.settings.event_clip_preset,
                        crf=self.settings.event_clip_crf,
                    )
                    self.db.update_event(
                        event_id,
                        {
                            "clip_path": str(output_path),
                            "clip_status": "ready",
                            "clip_error": None,
                            "clip_start_ms": actual_start,
                            "clip_end_ms": actual_end,
                        },
                    )
                    event["clip_path"] = str(output_path)
                    event["clip_status"] = "ready"
                    event["clip_start_ms"] = actual_start
                    event["clip_end_ms"] = actual_end
                except Exception as exc:
                    LOGGER.exception("event clip %s failed", event_id)
                    self.db.update_event(
                        event_id,
                        {"clip_status": "failed", "clip_error": str(exc)[-2000:]},
                    )
                    event["clip_status"] = "failed"
                did_work = True

        if event.get("thumbnail_status") == "pending" and not event.get("thumbnail_path"):
            output_path = self.settings.event_dir / "thumbnails" / f"{event_id}.jpg"
            extracted = False

            clip_path_value = event.get("clip_path")
            if clip_path_value:
                clip_path = Path(str(clip_path_value))
                if clip_path.is_file() and event.get("clip_status") == "ready":
                    mid = max(0, (int(event.get("clip_end_ms") or 0) - int(event.get("clip_start_ms") or 0)) // 2)
                    try:
                        extract_thumbnail(
                            self.settings,
                            clip_path,
                            mid,
                            output_path,
                        )
                        extracted = True
                    except Exception as exc:
                        LOGGER.warning("thumbnail from clip %s failed: %s", event_id, exc)

            if not extracted:
                midpoint = (
                    int(event["detection_start_ms"]) + int(event["detection_end_ms"])
                ) // 2
                try:
                    extract_thumbnail_from_segment(
                        self.settings,
                        self.db,
                        camera_id,
                        midpoint,
                        output_path,
                    )
                    extracted = True
                except RangeUnavailableError:
                    pass
                except Exception as exc:
                    LOGGER.warning("thumbnail from recording %s failed: %s", event_id, exc)

            if extracted:
                self.db.update_event(
                    event_id,
                    {
                        "thumbnail_path": str(output_path),
                        "thumbnail_status": "ready",
                        "thumbnail_source": "generated",
                    },
                )
                did_work = True
            else:
                # Keep pending while the recording is not available. If the
                # source is available and ffmpeg failed, the next attempt can
                # try again; the UI shows a placeholder meanwhile.
                pass

        return did_work
