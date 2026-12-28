from __future__ import annotations

import logging
import math
import os
import threading
import uuid
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Database
from .media import (
    OUTPUT_END_TOLERANCE_MS,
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
_HEARTBEAT_SECONDS = 2.0


def _frame_rounding_tolerance_ms(segments: list[dict[str, Any]]) -> int:
    """Small end margin for event clips, derived from the source frame rate.

    Event completeness must not inherit the 500 ms source-gap tolerance.  A
    frame boundary can still make a correctly encoded clip a fraction of a
    frame short, so allow two frames (capped at the general output tolerance).
    """
    fps = 0.0
    for segment in segments:
        try:
            fps = float(segment.get("fps") or 0)
        except (TypeError, ValueError):
            fps = 0.0
        if fps > 0:
            break
    if fps <= 0:
        return OUTPUT_END_TOLERANCE_MS
    return max(50, min(OUTPUT_END_TOLERANCE_MS, int(math.ceil(2000.0 / fps))))


class MediaWorker:
    """Single media worker.

    A J3455 NAS should not run multiple heavy FFmpeg jobs at once. Exports and
    event clip/thumbnail generation are scheduled fairly: when both are pending
    the worker alternates between them, so a continuous stream of exports cannot
    starve event processing (and vice versa). HLS playback sessions are managed
    separately because they are user initiated.

    Event queue semantics:
      * ``pending_events`` only returns events whose retry backoff elapsed;
        never-attempted events sort before due retries, so a backlog of
        permanently missing events never starves new ones.
      * A temporary "recording not available yet" condition schedules a retry
        with exponential backoff (``next_retry_at_ms``) and keeps the event
        pending. The event stays pending until it succeeds or is failed.
      * Historical gaps (the indexed timeline already extends past the event)
        fail permanently after ``EVENT_MISSING_CONFIRMATIONS`` attempts.
        Events at/after the recording frontier keep waiting (bounded by
        ``EVENT_MAX_RETRIES`` and ``EVENT_MAX_WAIT_SECONDS``) because the next
        segment may still be written.
      * FFmpeg generation/verification failures (``MediaError``) fail the
        pending clip/thumbnail with the error; source-coverage problems
        (``RangeUnavailableError``, incl. ``IncompleteSourceError``) keep
        waiting/retrying and never mark the event ready.
      * Every commit is revision-checked; if the event's detection time changed
        while FFmpeg was running, the output is discarded and the event is
        regenerated from the new revision. Clips/thumbnails are written to
        temp files and atomically renamed into place.
    """

    def __init__(self, settings: Settings, db: Database, hls: HlsManager):
        self.settings = settings
        self.db = db
        self.hls = hls
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._started = False
        self.last_heartbeat_ms: int | None = None
        self._last_kind: str | None = None

    # ---- lifecycle ----------------------------------------------------

    def start(self) -> None:
        self.db.requeue_interrupted_exports()
        self._started = True
        self._stop.clear()
        self._wake.clear()
        self.last_heartbeat_ms = now_ms()
        self._thread = threading.Thread(target=self._run, name="media-worker", daemon=True)
        self._thread.start()
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat_loop, name="worker-heartbeat", daemon=True
        )
        self._heartbeat_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for thread in (self._thread, self._heartbeat_thread):
            if thread:
                thread.join(timeout=5)

    def wake(self) -> None:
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
        return (stamp - heartbeat) <= self.settings.worker_heartbeat_stale_seconds * 1000

    def health_fields(self, now: int | None = None) -> dict[str, Any]:
        stamp = int(now if now is not None else now_ms())
        return {
            "worker_healthy": self.is_healthy(stamp),
            "worker_last_heartbeat_ms": int(self.last_heartbeat_ms or 0),
        }

    # ---- main loop ----------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.hls.cleanup()
                event_due = bool(self.db.pending_events(limit=1))
                export_available = self.db.has_queued_exports()
                did_work = False

                if event_due and export_available:
                    choose_event = self._last_kind != "event"
                elif event_due:
                    choose_event = True
                elif export_available:
                    choose_event = False
                else:
                    self._wake.wait(timeout=2.0)
                    self._wake.clear()
                    continue

                if choose_event:
                    did_work = self._process_one_event()
                    if did_work:
                        self._last_kind = "event"
                    elif export_available:
                        job = self.db.claim_next_export_job()
                        if job:
                            self._process_export(job)
                            did_work = True
                            self._last_kind = "export"
                else:
                    job = self.db.claim_next_export_job()
                    if job:
                        self._process_export(job)
                        did_work = True
                        self._last_kind = "export"
                    else:
                        did_work = self._process_one_event()
                        if did_work:
                            self._last_kind = "event"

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
            self.db.update_export_job(
                job_id,
                {
                    "status": "running",
                    "progress": 0,
                    "output_path": str(output_path),
                    "log_path": str(log_path),
                },
            )

            def progress(value: float) -> None:
                update_export_progress(self.db, job_id, value)

            actual_start, actual_end = self.run_clip_with_progress(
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
                    "actual_start_ms": int(actual_start),
                    "actual_end_ms": int(actual_end),
                },
            )
            LOGGER.info(
                "export %s completed: %s actual=[%s,%s]",
                job_id,
                output_path,
                actual_start,
                actual_end,
            )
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
        progressed = False
        candidates = self.db.pending_events(limit=50)
        for candidate in candidates:
            event_id = str(candidate["id"])
            # Re-read: the event may have been updated (revision/caption/time)
            # between selection and processing.
            event = self.db.get_event(event_id)
            if not event:
                continue
            if event.get("clip_status") != "pending" and event.get("thumbnail_status") != "pending":
                continue
            try:
                outcome = self._process_event(event)
            except Exception:
                LOGGER.exception("event %s processing failed", event_id)
                outcome = self._handle_unexpected(event)
            if outcome == "worked":
                return True
            if outcome in ("progressed", "stale"):
                progressed = True
        return progressed

    # ---- event helpers ------------------------------------------------

    def _backoff_ms(self, retry_count: int) -> int:
        base_ms = max(0, self.settings.event_retry_base_seconds) * 1000
        if base_ms <= 0:
            return 0
        max_ms = max(0, self.settings.event_retry_max_seconds) * 1000
        delay = base_ms * (2 ** min(max(0, int(retry_count)), 10))
        if max_ms > 0:
            delay = min(delay, max_ms)
        return int(delay)

    def _wait_exhausted(self, event: dict[str, Any], now: int) -> bool:
        max_wait_seconds = max(0, self.settings.event_max_wait_seconds)
        if max_wait_seconds <= 0:
            return False
        try:
            created = int(event.get("created_at_ms") or now)
        except (TypeError, ValueError):
            created = now
        return (now - created) >= max_wait_seconds * 1000

    def _classify_missing(
        self,
        event: dict[str, Any],
        detail: str,
        event_end_ms: int,
        retry_count: int,
        now: int,
    ) -> tuple[bool, str]:
        """Decide whether a missing-recording condition is permanent.

        A range that reaches the indexed recording frontier may still be
        fulfilled by the segment currently being written, so it keeps waiting
        (bounded by retries / max wait). A historical range that the indexed
        timeline already passes, yet is not covered, is a permanent gap and
        fails after EVENT_MISSING_CONFIRMATIONS attempts.
        """
        max_retries = max(1, self.settings.event_max_retries)
        confirmations = max(1, self.settings.event_missing_confirmations)
        attempts = int(retry_count) + 1
        tolerance = max(0, self.settings.range_gap_tolerance_ms)
        try:
            latest = self.db.latest_segment_end(str(event["camera_id"]))
        except Exception:
            latest = None
        frontier_wait = latest is None or int(event_end_ms) > int(latest) - tolerance
        if frontier_wait:
            if attempts > max_retries:
                return (
                    True,
                    f"recording_missing_timeout: gave up after {attempts} attempts waiting for recording; {detail}",
                )
            if self._wait_exhausted(event, now):
                return (
                    True,
                    f"recording_missing_timeout: waited {self.settings.event_max_wait_seconds}s for recording; {detail}",
                )
            return False, "waiting_for_recording"
        if attempts >= confirmations:
            return (
                True,
                f"recording_missing: recording does not cover event range; {detail}",
            )
        return False, "waiting_for_recording"

    @staticmethod
    def _safe_unlink(path: Path | str) -> None:
        try:
            Path(path).unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            LOGGER.warning("could not remove temporary file %s: %s", path, exc)

    @staticmethod
    def _image_suffix(path: Path) -> str:
        try:
            with open(path, "rb") as handle:
                head = handle.read(12)
        except OSError:
            return ".jpg"
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return ".png"
        if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
            return ".webp"
        return ".jpg"

    def _handle_unexpected(self, event: dict[str, Any]) -> str:
        """Persist a retry/failure after an unexpected processing exception."""
        try:
            event_id = str(event["id"])
            revision = int(event.get("revision") or 1)
            now = now_ms()
            retry_count = int(event.get("retry_count") or 0)
            if retry_count + 1 >= max(1, self.settings.event_max_retries) or self._wait_exhausted(
                event, now
            ):
                ok = self.db.fail_event(
                    event_id,
                    revision,
                    retry_count=retry_count + 1,
                    error="unexpected event processing error",
                    failure_reason="processing_failed: unexpected error",
                    now=now,
                )
            else:
                ok = self.db.schedule_event_retry(
                    event_id,
                    revision,
                    retry_count=retry_count + 1,
                    next_retry_at_ms=now + self._backoff_ms(retry_count),
                    failure_reason="processing_failed: unexpected error",
                    now=now,
                )
            return "progressed" if ok else "stale"
        except Exception:
            LOGGER.exception("could not persist event retry state")
            return "noop"

    def _process_event(self, event: dict[str, Any]) -> str:
        event_id = str(event["id"])
        camera_id = str(event["camera_id"])
        revision = int(event.get("revision") or 1)
        settings = self.settings
        did_work = False
        stale = False
        source_failure: tuple[str, str, int] | None = None
        processing_failure: tuple[str, str] | None = None

        clip_pending = event.get("clip_status") == "pending"
        thumb_pending = (
            event.get("thumbnail_status") == "pending" and not event.get("thumbnail_path")
        )

        # 1) Event clips disabled by configuration: settle pending clips.
        if not settings.event_clip_enabled and clip_pending:
            ok = self.db.commit_event_clip(
                event_id,
                revision,
                {
                    "clip_status": "disabled",
                    "clip_error": None,
                    "last_attempt_ms": now_ms(),
                    "retry_count": 0,
                    "next_retry_at_ms": None,
                    "failure_reason": None,
                },
            )
            if not ok:
                return "stale"
            event["clip_status"] = "disabled"
            clip_pending = False
            did_work = True

        # 2) Event clip.
        if clip_pending and settings.event_clip_enabled:
            clip_start = int(event.get("clip_start_ms") or event["detection_start_ms"])
            clip_end = int(event.get("clip_end_ms") or event["detection_end_ms"])
            clips_dir = settings.event_dir / "clips"
            clips_dir.mkdir(parents=True, exist_ok=True)
            temp_path = clips_dir / f".tmp-{event_id}-{uuid.uuid4().hex}.mp4"
            log_path = clips_dir / f"{event_id}.log"
            try:
                # Events require gap-free source coverage regardless of the
                # encoding mode.  The 500 ms tolerance is only for playback /
                # fast export, never for marking an event clip ready.
                segments = resolve_range(
                    self.db,
                    camera_id,
                    clip_start,
                    clip_end,
                    tolerance_ms=0,
                    exact=True,
                )
            except RangeUnavailableError as exc:
                source_failure = ("clip", str(exc), clip_end)
            except MediaError as exc:
                processing_failure = ("clip", str(exc))
            else:
                end_tolerance = _frame_rounding_tolerance_ms(segments)
                try:
                    actual_start, actual_end = run_clip(
                        settings,
                        self.db,
                        camera_id=camera_id,
                        start_ms=clip_start,
                        end_ms=clip_end,
                        exact=settings.event_clip_mode == "exact",
                        require_gap_free=True,
                        end_tolerance_ms=end_tolerance,
                        height=settings.event_clip_height,
                        output_path=temp_path,
                        log_path=log_path,
                        preset=settings.event_clip_preset,
                        crf=settings.event_clip_crf,
                    )
                except RangeUnavailableError as exc:
                    self._safe_unlink(temp_path)
                    source_failure = ("clip", str(exc), clip_end)
                except MediaError as exc:
                    self._safe_unlink(temp_path)
                    processing_failure = ("clip", str(exc))
                except Exception as exc:
                    self._safe_unlink(temp_path)
                    LOGGER.exception("event clip %s failed", event_id)
                    processing_failure = ("clip", str(exc))
                else:
                    try:
                        actual_start = int(actual_start)
                        actual_end = int(actual_end)
                    except (TypeError, ValueError):
                        # Never publish by back-filling the requested times.
                        self._safe_unlink(temp_path)
                        processing_failure = (
                            "clip",
                            "clip returned unparseable actual start/end",
                        )
                    else:
                        # Never mark ready unless the output really covers the
                        # event within frame-rounding tolerance.
                        if (
                            actual_start > clip_start + end_tolerance
                            or actual_end < clip_end - end_tolerance
                        ):
                            self._safe_unlink(temp_path)
                            source_failure = (
                                "clip",
                                f"clip output [{actual_start},{actual_end}] does not cover requested [{clip_start},{clip_end}]",
                                clip_end,
                            )
                        else:
                            current = self.db.get_event(event_id)
                            if not current or int(current.get("revision") or 1) != revision:
                                self._safe_unlink(temp_path)
                                stale = True
                            else:
                                final_path = clips_dir / f"{event_id}.mp4"
                                try:
                                    os.replace(temp_path, final_path)
                                except OSError as exc:
                                    self._safe_unlink(temp_path)
                                    processing_failure = (
                                        "clip",
                                        f"could not accept clip file: {exc}",
                                    )
                                else:
                                    ok = self.db.commit_event_clip(
                                        event_id,
                                        revision,
                                        {
                                            "clip_path": str(final_path),
                                            "clip_status": "ready",
                                            "clip_error": None,
                                            "clip_start_ms": actual_start,
                                            "clip_end_ms": actual_end,
                                            "retry_count": 0,
                                            "next_retry_at_ms": None,
                                            "last_attempt_ms": now_ms(),
                                            "failure_reason": None,
                                        },
                                    )
                                    if ok:
                                        did_work = True
                                        clip_pending = False
                                        event["clip_path"] = str(final_path)
                                        event["clip_status"] = "ready"
                                        event["clip_start_ms"] = actual_start
                                        event["clip_end_ms"] = actual_end
                                    else:
                                        # Revision changed in the tiny window between
                                        # the check and the commit. The new revision's
                                        # row has clip pending and no file pointer, so
                                        # the stale file cannot be served; the next
                                        # pass regenerates it.
                                        stale = True
        if stale:
            return "stale"

        # 3) Thumbnail. Skipped when the recording source is unavailable for
        #    the clip (the same recording is needed for extraction); still
        #    attempted when the clip failed for an unrelated FFmpeg reason, or
        #    when the clip is already ready (extract from the clip).
        if thumb_pending and source_failure is None:
            clip_ready = event.get("clip_status") == "ready" and bool(event.get("clip_path"))
            mid_ms = (int(event["detection_start_ms"]) + int(event["detection_end_ms"])) // 2
            thumb_dir = settings.event_dir / "thumbnails"
            thumb_dir.mkdir(parents=True, exist_ok=True)
            temp_thumb = thumb_dir / f".tmp-{event_id}-{uuid.uuid4().hex}.jpg"
            extracted = False
            thumb_error: str | None = None
            try:
                if clip_ready:
                    clip_path = Path(str(event["clip_path"]))
                    if clip_path.is_file():
                        clip_start = int(event.get("clip_start_ms") or event["detection_start_ms"])
                        clip_end = int(event.get("clip_end_ms") or event["detection_end_ms"])
                        offset_ms = max(0, (clip_end - clip_start) // 2)
                        try:
                            extract_thumbnail(settings, clip_path, offset_ms, temp_thumb)
                            extracted = True
                        except Exception as exc:
                            thumb_error = str(exc)
                            LOGGER.warning("thumbnail from clip %s failed: %s", event_id, exc)
                if not extracted:
                    try:
                        extract_thumbnail_from_segment(
                            settings, self.db, camera_id, mid_ms, temp_thumb
                        )
                        extracted = True
                    except RangeUnavailableError as exc:
                        if not clip_ready:
                            source_failure = (
                                "thumbnail",
                                str(exc),
                                int(event["detection_end_ms"]),
                            )
                    except Exception as exc:
                        thumb_error = str(exc)
                        LOGGER.warning(
                            "thumbnail from recording %s failed: %s", event_id, exc
                        )
                if extracted:
                    suffix = self._image_suffix(temp_thumb)
                    final_thumb = thumb_dir / f"{event_id}{suffix}"
                    current = self.db.get_event(event_id)
                    if not current or int(current.get("revision") or 1) != revision:
                        self._safe_unlink(temp_thumb)
                        stale = True
                    else:
                        try:
                            os.replace(temp_thumb, final_thumb)
                        except OSError as exc:
                            self._safe_unlink(temp_thumb)
                            thumb_error = f"could not accept thumbnail file: {exc}"
                            extracted = False
                        else:
                            fields: dict[str, Any] = {
                                "thumbnail_path": str(final_thumb),
                                "thumbnail_status": "ready",
                                "thumbnail_source": "generated",
                                "last_attempt_ms": now_ms(),
                            }
                            if event.get("clip_status") != "pending":
                                fields.update(
                                    {
                                        "retry_count": 0,
                                        "next_retry_at_ms": None,
                                        "failure_reason": None,
                                    }
                                )
                            ok = self.db.commit_event_thumbnail(event_id, revision, fields)
                            if ok:
                                did_work = True
                                thumb_pending = False
                                event["thumbnail_path"] = str(final_thumb)
                                event["thumbnail_status"] = "ready"
                            else:
                                stale = True
                elif thumb_error is not None and source_failure is None:
                    processing_failure = processing_failure or ("thumbnail", thumb_error)
            finally:
                self._safe_unlink(temp_thumb)
        if stale:
            return "stale"

        # 4) Outcome: inspect the authoritative row, because successful commits
        #    may have reset retry state in the database.
        now = now_ms()
        row = self.db.get_event(event_id)
        if not row:
            return "noop"
        if int(row.get("revision") or 1) != revision:
            return "stale"
        pending_left = row.get("clip_status") == "pending" or (
            row.get("thumbnail_status") == "pending" and not row.get("thumbnail_path")
        )
        if not pending_left:
            return "worked" if did_work else "noop"
        current_retry = int(row.get("retry_count") or 0)
        if source_failure is not None:
            kind, detail, event_end = source_failure
            permanent, reason = self._classify_missing(
                event, detail, event_end, current_retry, now
            )
            if permanent:
                ok = self.db.fail_event(
                    event_id,
                    revision,
                    retry_count=current_retry + 1,
                    error=detail,
                    failure_reason=reason,
                    now=now,
                )
            else:
                ok = self.db.schedule_event_retry(
                    event_id,
                    revision,
                    retry_count=current_retry + 1,
                    next_retry_at_ms=now + self._backoff_ms(current_retry),
                    failure_reason=f"{reason}: {detail}"[:4000],
                    now=now,
                )
            return "progressed" if ok else "stale"
        if processing_failure is not None:
            # Generation/verification failures (FFmpeg error, output check,
            # clip timeout) are not solved by waiting for more recordings, so
            # the pending item fails with an explicit explanation instead of
            # spinning in the scheduler. Range/source problems are handled by
            # the retry branch above.
            kind, detail = processing_failure
            reason = f"processing_failed: {kind}: {detail}"[:4000]
            ok = self.db.fail_event(
                event_id,
                revision,
                retry_count=current_retry + 1,
                error=detail,
                failure_reason=reason,
                now=now,
            )
            return "progressed" if ok else "stale"
        # Pending work remains but nothing was attempted (defensive): back off
        # instead of spinning on the same event.
        ok = self.db.schedule_event_retry(
            event_id,
            revision,
            retry_count=current_retry + 1,
            next_retry_at_ms=now + self._backoff_ms(current_retry),
            failure_reason="no_progress: pending event work could not be processed this pass",
            now=now,
        )
        return "progressed" if ok else "stale"
