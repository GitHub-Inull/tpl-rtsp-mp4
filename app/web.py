from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import mimetypes
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict

from .config import Settings, ensure_directories, load_settings
from .db import Database
from .indexer import RecordingIndexer
from .live import (
    LiveHlsManager,
    LiveStartError,
    LiveTimeoutError,
    LiveUnavailableError,
)
from .media import (
    HlsBusyError,
    HlsManager,
    HlsTimeoutError,
    MediaError,
    RangeUnavailableError,
    extract_thumbnail,
    resolve_range,
)
from .retention import RetentionManager, read_recorder_status, recorder_status_fresh
from .utils import now_ms, parse_time_value
from .worker import MediaWorker

LOGGER = logging.getLogger(__name__)

settings: Settings = load_settings()
ensure_directories(settings)
db = Database(settings.db_path)
db.init()
hls_manager = HlsManager(settings, db)
live_manager = LiveHlsManager(settings)
indexer = RecordingIndexer(settings, db)
worker = MediaWorker(settings, db, hls_manager)
retention = RetentionManager(settings, db)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.api_token:
        LOGGER.warning("API_TOKEN is not set; POST /api/events is unauthenticated")
    hls_manager.cleanup_startup()
    live_manager.cleanup_startup()
    live_manager.start()
    indexer.start()
    worker.start()
    retention.start()
    LOGGER.info("NAS service ready camera=%s data=%s", settings.camera_id, settings.data_dir)
    try:
        yield
    finally:
        retention.stop()
        indexer.stop()
        worker.stop()
        hls_manager.close_all()
        live_manager.close_all()
        LOGGER.info("NAS service stopped")


app = FastAPI(
    title="Trip RTSP / MP4 Archive Service",
    version="0.2.0",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---- models -------------------------------------------------------------


class PlayRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    camera_id: str | None = None
    start: Any
    end: Any
    # None => use PLAYBACK_TRANSCODE; explicit False disables transcode even
    # when the environment default is enabled.
    transcode: bool | None = None


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    camera_id: str | None = None
    start: Any
    end: Any
    exact: bool = False
    height: int = 0


class EventIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    camera_id: str | None = None
    event_id: str | None = None
    external_id: str | None = None
    start: Any
    end: Any
    caption: str | None = None
    caption_json: Any = None
    model: str | None = None
    prompt_version: str | None = None
    person_count: int | None = None
    confidence: float | None = None
    source: str | None = None
    thumbnail_base64: str | None = None
    thumbnail: str | None = None


# ---- helpers ------------------------------------------------------------


def require_api_token(authorization: str | None = Header(default=None)) -> None:
    token = settings.api_token
    if not token:
        return
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    supplied = authorization.split(" ", 1)[1].strip()
    if not hmac.compare_digest(supplied, token):
        raise HTTPException(status_code=401, detail="invalid bearer token")


def _camera_id(value: str | None) -> str:
    camera_id = (value or settings.camera_id).strip()
    if camera_id != settings.camera_id:
        raise HTTPException(
            status_code=400,
            detail=f"this deployment is configured for camera {settings.camera_id}",
        )
    return camera_id


def _parse_range(start_value: Any, end_value: Any, max_seconds: int) -> tuple[int, int]:
    try:
        start_ms = parse_time_value(start_value)
        end_ms = parse_time_value(end_value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"invalid time: {exc}") from exc
    if end_ms <= start_ms:
        raise HTTPException(status_code=422, detail="end must be after start")
    if end_ms - start_ms > max_seconds * 1000:
        raise HTTPException(status_code=422, detail=f"range exceeds {max_seconds} seconds")
    return start_ms, end_ms


def _event_payload(row: dict) -> dict:
    event_id = row["id"]
    thumbnail_path = row.get("thumbnail_path")
    clip_path = row.get("clip_path")
    has_thumbnail = bool(thumbnail_path and Path(str(thumbnail_path)).is_file())
    has_clip = bool(clip_path and Path(str(clip_path)).is_file() and row.get("clip_status") == "ready")
    caption_json = None
    if row.get("caption_json"):
        try:
            caption_json = json.loads(row["caption_json"])
        except Exception:
            caption_json = None
    return {
        "id": event_id,
        "camera_id": row.get("camera_id"),
        "external_id": row.get("external_id"),
        "source": row.get("source"),
        "detection_start_ms": row.get("detection_start_ms"),
        "detection_end_ms": row.get("detection_end_ms"),
        "clip_start_ms": row.get("clip_start_ms"),
        "clip_end_ms": row.get("clip_end_ms"),
        "caption": row.get("caption"),
        "caption_json": caption_json,
        "model": row.get("model"),
        "prompt_version": row.get("prompt_version"),
        "person_count": row.get("person_count"),
        "confidence": row.get("confidence"),
        "clip_status": row.get("clip_status"),
        "thumbnail_status": row.get("thumbnail_status"),
        "clip_error": row.get("clip_error"),
        "has_clip": has_clip,
        "has_thumbnail": has_thumbnail,
        "thumbnail_url": f"/api/events/{event_id}/thumbnail" if has_thumbnail else None,
        "clip_url": f"/api/events/{event_id}/clip" if has_clip else None,
        "revision": int(row.get("revision") or 1),
        "retry_count": int(row.get("retry_count") or 0),
        "next_retry_at_ms": row.get("next_retry_at_ms"),
        "last_attempt_ms": row.get("last_attempt_ms"),
        "failure_reason": row.get("failure_reason"),
        "created_at_ms": row.get("created_at_ms"),
        "updated_at_ms": row.get("updated_at_ms"),
    }


def _export_payload(row: dict) -> dict:
    job_id = row["id"]
    output_path = row.get("output_path")
    done = bool(row.get("status") == "done" and output_path and Path(str(output_path)).is_file())
    download_url = f"/api/exports/{job_id}/download" if done else None
    return {
        "id": job_id,
        "camera_id": row.get("camera_id"),
        "start_ms": row.get("start_ms"),
        "end_ms": row.get("end_ms"),
        "exact": bool(row.get("exact")),
        "height": row.get("height") or 0,
        "status": row.get("status"),
        "progress": float(row.get("progress") or 0.0),
        "error": row.get("error"),
        "created_at_ms": row.get("created_at_ms"),
        "started_at_ms": row.get("started_at_ms"),
        "finished_at_ms": row.get("finished_at_ms"),
        "actual_start_ms": row.get("actual_start_ms"),
        "actual_end_ms": row.get("actual_end_ms"),
        "download_url": download_url,
    }


def _segment_payload(row: dict) -> dict:
    """Browser-safe view of one indexed MP4 segment.

    The on-disk path stays server-side; the UI gets an id-based thumbnail URL
    and real timestamps for playback/export.
    """
    path = Path(str(row.get("path") or ""))
    has_file = bool(path.is_file())
    size_bytes = 0
    try:
        size_bytes = int(path.stat().st_size) if has_file else int(row.get("size_bytes") or 0)
    except (OSError, TypeError, ValueError):
        size_bytes = int(row.get("size_bytes") or 0)
    segment_id = int(row["id"])
    return {
        "id": segment_id,
        "camera_id": row.get("camera_id"),
        "start_ms": int(row.get("start_ms") or 0),
        "end_ms": int(row.get("end_ms") or 0),
        "duration_ms": int(row.get("duration_ms") or 0),
        "status": row.get("status") or "available",
        "has_file": has_file,
        "size_bytes": size_bytes,
        "video_codec": row.get("video_codec"),
        "width": row.get("width"),
        "height": row.get("height"),
        "thumbnail_url": (
            f"/api/segments/{segment_id}/thumbnail"
            if has_file and (row.get("status") or "available") == "available"
            else None
        ),
    }


def _save_thumbnail(encoded: str) -> Path:
    text = encoded.strip()
    if text.startswith("data:"):
        _, _, text = text.partition(",")
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="thumbnail is not valid base64") from exc
    if not raw:
        raise HTTPException(status_code=400, detail="thumbnail is empty")
    if len(raw) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="thumbnail is larger than 2 MB")

    if raw.startswith(b"\xff\xd8"):
        suffix = ".jpg"
    elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
        suffix = ".png"
    elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        suffix = ".webp"
    else:
        suffix = ".jpg"

    thumb_dir = settings.event_dir / "thumbnails"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    # Each uploaded thumbnail gets its own file so a concurrent/older event
    # revision can never overwrite a newer one. Written atomically.
    path = thumb_dir / f"{uuid.uuid4().hex}{suffix}"
    temp_path = thumb_dir / f".tmp-{uuid.uuid4().hex}{suffix}"
    try:
        temp_path.write_bytes(raw)
        os.replace(temp_path, path)
    finally:
        try:
            temp_path.unlink()
        except OSError:
            pass
    return path


def _remove_old_thumbnail(previous_path: str | None) -> None:
    if not previous_path:
        return
    path = Path(previous_path)
    try:
        event_root = settings.event_dir.resolve()
        resolved = path.resolve()
        resolved.relative_to(event_root)
    except (OSError, ValueError):
        return
    try:
        if resolved.is_file():
            resolved.unlink()
    except OSError as exc:
        LOGGER.warning("could not remove replaced thumbnail %s: %s", path, exc)


def _json_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _export_download_name(row: dict) -> str:
    start_ms = int(row.get("start_ms") or 0)
    end_ms = int(row.get("end_ms") or 0)
    start = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    end = datetime.fromtimestamp(end_ms / 1000, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{row.get('camera_id', 'camera')}_{start}_{end}.mp4"


# ---- health / recorder status helpers -----------------------------------


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _recorder_health(now: int) -> dict[str, Any]:
    status = read_recorder_status(settings) or {}
    fresh = recorder_status_fresh(
        status, now=now, stale_seconds=settings.recorder_status_max_age_seconds
    )
    online = bool(fresh and status.get("online") is True)
    updated_at_ms = _int_or_zero(status.get("updated_at_ms"))
    last_write_at_ms = _int_or_zero(status.get("last_write_at_ms"))
    max_write_age_ms = settings.recorder_max_write_age_seconds * 1000
    recording = bool(
        online
        and status.get("recording") is True
        and last_write_at_ms > 0
        and (now - last_write_at_ms) <= max_write_age_ms
    )
    last_segment_path = str(status.get("last_segment_path") or "")
    current_segment_bytes = 0
    if online and last_segment_path:
        try:
            candidate = Path(last_segment_path)
            if candidate.is_file():
                current_segment_bytes = int(candidate.stat().st_size)
        except OSError:
            current_segment_bytes = 0
    last_error = str(status.get("last_error") or "")
    consecutive_failures = _int_or_zero(status.get("consecutive_failures"))
    # The recorder keeps last_error after a successful reconnect (contract:
    # "most recent FFmpeg failure"). Only surface it while the recorder is
    # actually unhealthy so the UI does not show a stale error after recovery.
    visible_error = (
        last_error
        if last_error and (not online or not recording or consecutive_failures > 0)
        else ""
    )
    return {
        "recorder_online": online,
        "recording": recording,
        "last_write_at_ms": last_write_at_ms,
        "current_segment_bytes": current_segment_bytes,
        "recorder_updated_at_ms": updated_at_ms,
        "recorder_last_error": visible_error,
        "recorder_last_error_history": last_error,
        "recorder_last_error_at_ms": _int_or_zero(status.get("last_error_at_ms")),
        "recorder_consecutive_failures": consecutive_failures,
        "recorder_next_retry_at_ms": _int_or_zero(status.get("next_retry_at_ms")),
        "last_segment_path": last_segment_path,
        "last_segment_started_at_ms": _int_or_zero(status.get("last_segment_started_at_ms")),
        "ffmpeg_pid": _int_or_zero(status.get("ffmpeg_pid")),
    }


def _health_payload() -> dict[str, Any]:
    """Health snapshot shared by /api/health and /api/status.

    ``ok`` reflects the web service's own responsibilities: database reachable
    and both background threads alive with fresh heartbeats. Recorder health is
    reported separately (``recorder_online`` / ``recording``) so web-only
    containers are not marked unhealthy merely because the camera/recorder is
    down, while Docker health checks for recorder/all-in-one can combine both.
    """
    now = now_ms()
    database_ok = False
    try:
        database_ok = db.ping()
    except Exception:
        LOGGER.exception("health database ping failed")
    latest_end: int | None = None
    pending_events = 0
    pending_exports = 0
    if database_ok:
        try:
            pending_events = db.count_pending_events()
            pending_exports = db.count_pending_exports()
            latest_end = db.latest_segment_end(settings.camera_id)
        except Exception:
            LOGGER.exception("health database query failed")
            database_ok = False
    indexer_fields = indexer.health_fields(now)
    worker_fields = worker.health_fields(now)
    retention_fields = retention.health_fields()
    recorder_fields = _recorder_health(now)
    payload: dict[str, Any] = {
        "ok": bool(
            database_ok
            and worker_fields["worker_healthy"]
            and indexer_fields["indexer_healthy"]
        ),
        "camera_id": settings.camera_id,
        "database": bool(database_ok),
    }
    payload.update(recorder_fields)
    payload.update(
        {
            "last_segment_end_ms": int(latest_end or 0),
            "latest_end_ms": int(latest_end) if latest_end is not None else None,
            "pending_events": int(pending_events),
            "pending_exports": int(pending_exports),
        }
    )
    payload.update(indexer_fields)
    payload.update(worker_fields)
    payload.update(retention_fields)
    payload["server_time_ms"] = now
    return payload


# ---- basic / browser endpoints -----------------------------------------


@app.get("/")
def index_page():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health():
    # Always HTTP 200 while the web process can answer; health checks inspect
    # the JSON fields (ok / database / recorder_online / ...).
    return _health_payload()


@app.get("/api/info")
def info():
    return {
        "camera_id": settings.camera_id,
        "camera_name": settings.camera_name,
        "server_time_ms": now_ms(),
        "latest_end_ms": db.latest_segment_end(settings.camera_id),
        "segment_seconds": settings.segment_seconds,
        "event_clip_enabled": settings.event_clip_enabled,
        "playback_transcode_default": settings.playback_transcode,
        "transcode_height": settings.transcode_height,
        "live_available": bool(settings.live_rtsp_url),
        "live_transcode": bool(settings.live_transcode),
        "max_play_seconds": settings.max_play_seconds,
        "max_export_seconds": settings.max_export_seconds,
        "range_gap_tolerance_ms": settings.range_gap_tolerance_ms,
        "api_token_configured": bool(settings.api_token),
    }


@app.get("/api/status")
def status():
    # Backwards-compatible superset: old fields plus the rich health fields.
    payload = _health_payload()
    payload.setdefault("latest_end_ms", None)
    return payload


@app.post("/api/rescan")
def rescan():
    indexer.wake(full=True)
    return {"accepted": True}


@app.get("/api/coverage")
def coverage(
    from_: str | None = Query(default=None, alias="from"),
    to: str | None = Query(default=None),
):
    end_ms = parse_time_value(to) if to else now_ms()
    start_ms = parse_time_value(from_) if from_ else end_ms - 24 * 3600 * 1000
    if end_ms <= start_ms:
        raise HTTPException(status_code=422, detail="to must be after from")
    segments = db.segments_overlapping(settings.camera_id, start_ms, end_ms)
    merged: list[dict] = []
    tolerance = max(0, settings.range_gap_tolerance_ms)
    for segment in segments:
        start = max(start_ms, int(segment["start_ms"]))
        end = min(end_ms, int(segment["end_ms"]))
        if end <= start:
            continue
        if merged and start <= merged[-1]["end_ms"] + tolerance:
            merged[-1]["end_ms"] = max(merged[-1]["end_ms"], end)
        else:
            merged.append({"start_ms": start, "end_ms": end})
    return {"camera_id": settings.camera_id, "intervals": merged}


# ---- segment browser ----------------------------------------------------


@app.get("/api/segments")
def list_segments(
    limit: int = Query(default=12, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    camera_id: str | None = Query(default=None),
):
    camera = _camera_id(camera_id)
    rows = db.list_segments_page(camera, limit=limit, offset=offset)
    return {
        "camera_id": camera,
        "items": [_segment_payload(row) for row in rows],
        "limit": limit,
        "offset": offset,
        "total": db.count_segments(camera),
    }


@app.get("/api/segments/{segment_id}/thumbnail")
def segment_thumbnail(segment_id: int):
    row = db.get_segment_by_id(segment_id)
    if not row or (row.get("status") or "available") != "available":
        raise HTTPException(status_code=404, detail="segment not found")
    source = Path(str(row.get("path") or ""))
    if not source.is_file():
        raise HTTPException(status_code=404, detail="segment file not found")

    cache_dir = settings.cache_dir / "segment-thumbnails"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{int(segment_id)}.jpg"
    if cached.is_file() and cached.stat().st_size > 0:
        return FileResponse(
            cached,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    duration_ms = max(0, int(row.get("duration_ms") or row.get("end_ms", 0) - row.get("start_ms", 0)))
    offset_ms = min(1000, max(0, duration_ms - 1000))
    temp = cache_dir / f".{int(segment_id)}-{uuid.uuid4().hex}.jpg"
    try:
        try:
            extract_thumbnail(settings, source, offset_ms, temp, width=320)
        except MediaError as exc:
            LOGGER.warning("segment thumbnail failed id=%s: %s", segment_id, exc)
            raise HTTPException(status_code=503, detail="segment thumbnail unavailable") from exc
        if not temp.is_file() or temp.stat().st_size <= 0:
            raise HTTPException(status_code=503, detail="segment thumbnail unavailable")
        os.replace(temp, cached)
    finally:
        try:
            temp.unlink()
        except OSError:
            pass
    return FileResponse(
        cached,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ---- playback / HLS -----------------------------------------------------


@app.post("/api/play")
def play(body: PlayRequest):
    camera_id = _camera_id(body.camera_id)
    start_ms, end_ms = _parse_range(body.start, body.end, settings.max_play_seconds)
    try:
        session = hls_manager.create_session(
            camera_id=camera_id,
            start_ms=start_ms,
            end_ms=end_ms,
            transcode=body.transcode,
        )
    except RangeUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except HlsBusyError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except HlsTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except MediaError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    result = hls_manager.info(session.session_id) or {}
    result.update(
        {
            "session_id": session.session_id,
            "requested_start_ms": start_ms,
            "requested_end_ms": end_ms,
            "playlist_url": f"/hls/{session.session_id}/index.m3u8",
        }
    )
    return result


@app.get("/api/play/{session_id}")
def play_info(session_id: str):
    result = hls_manager.info(session_id)
    if not result:
        raise HTTPException(status_code=404, detail="playback session not found")
    return result


@app.delete("/api/play/{session_id}")
def delete_play(session_id: str):
    hls_manager.delete_session(session_id)
    return {"deleted": True}


# ---- live RTSP preview --------------------------------------------------


@app.get("/api/live")
def live_status():
    return live_manager.status()


@app.post("/api/live/start")
def start_live():
    try:
        return live_manager.ensure()
    except LiveUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LiveTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except LiveStartError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except MediaError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.delete("/api/live")
def stop_live():
    live_manager.stop()
    return {"stopped": True}


def _hls_file_response(path: Path) -> FileResponse:
    suffix = path.suffix.lower()
    if suffix == ".m3u8":
        media_type = "application/vnd.apple.mpegurl"
        cache = "no-store"
    elif suffix == ".m4s":
        media_type = "video/iso.segment"
        cache = "public, max-age=3600"
    elif suffix == ".mp4":
        media_type = "video/mp4"
        cache = "public, max-age=3600"
    else:
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        cache = "public, max-age=3600"
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": cache})


@app.get("/hls/{session_id}/{filename}")
def hls_file(session_id: str, filename: str):
    path = hls_manager.resolve_file(session_id, filename)
    if not path:
        raise HTTPException(status_code=404, detail="HLS file not found")
    return _hls_file_response(path)


@app.get("/live/{session_id}/{filename}")
def live_file(session_id: str, filename: str):
    path = live_manager.resolve_file(session_id, filename)
    if not path:
        raise HTTPException(status_code=404, detail="live HLS file not found")
    return _hls_file_response(path)


# ---- exports ------------------------------------------------------------


def _validate_export_range(camera_id: str, start_ms: int, end_ms: int, exact: bool) -> None:
    try:
        resolve_range(
            db,
            camera_id,
            start_ms,
            end_ms,
            tolerance_ms=settings.range_gap_tolerance_ms,
            exact=exact,
        )
    except RangeUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MediaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/exports")
def create_export(body: ExportRequest):
    camera_id = _camera_id(body.camera_id)
    start_ms, end_ms = _parse_range(body.start, body.end, settings.max_export_seconds)
    exact = bool(body.exact)
    _validate_export_range(camera_id, start_ms, end_ms, exact)

    job_id = uuid.uuid4().hex
    output_path = settings.export_dir / f"{job_id}.mp4"
    log_path = settings.export_dir / f"{job_id}.log"
    # Insert the job in a non-claimable "validating" state first.  Retention
    # protects the source range of validating/queued exports, so the re-check
    # below is race-free: a source deleted between the first check and the
    # insert is caught here, and a source deleted afterwards is protected by
    # the job row itself.
    db.create_export_job(
        {
            "id": job_id,
            "camera_id": camera_id,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "exact": body.exact,
            "height": max(0, int(body.height or 0)),
            "output_path": str(output_path),
            "log_path": str(log_path),
            "created_at_ms": now_ms(),
        },
        status="validating",
    )
    try:
        _validate_export_range(camera_id, start_ms, end_ms, exact)
    except HTTPException:
        db.delete_export_job(job_id)
        raise
    db.update_export_job(job_id, {"status": "queued"})
    worker.wake()
    job = db.get_export_job(job_id)
    return _export_payload(job) if job else {"id": job_id}


@app.get("/api/exports")
def list_exports(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    rows = db.list_export_jobs(limit=limit, offset=offset)
    return {
        "items": [_export_payload(row) for row in rows],
        "limit": limit,
        "offset": offset,
        "total": db.count_export_jobs(),
    }


@app.get("/api/exports/{job_id}")
def get_export(job_id: str):
    job = db.get_export_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="export job not found")
    return _export_payload(job)


@app.get("/api/exports/{job_id}/download")
def download_export(job_id: str):
    job = db.get_export_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="export job not found")
    if job.get("status") != "done":
        raise HTTPException(status_code=409, detail=f"export is {job.get('status')}")
    path = Path(str(job.get("output_path") or ""))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="export file is missing")
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=_export_download_name(job),
    )


# ---- events -------------------------------------------------------------


@app.post("/api/events", dependencies=[Depends(require_api_token)])
def ingest_event(body: EventIn):
    camera_id = _camera_id(body.camera_id)
    start_ms, end_ms = _parse_range(body.start, body.end, settings.max_export_seconds)
    external_id = (body.event_id or body.external_id or "").strip() or None
    provided = set(body.model_fields_set)

    encoded_thumbnail = body.thumbnail_base64 or body.thumbnail
    thumbnail_path: str | None = None
    if encoded_thumbnail:
        thumbnail_path = str(_save_thumbnail(encoded_thumbnail))

    payload_for_raw = body.model_dump(exclude={"thumbnail", "thumbnail_base64"}, exclude_none=True)
    raw_json = json.dumps(payload_for_raw, ensure_ascii=False, default=str)[:200000]

    data: dict[str, Any] = {
        "camera_id": camera_id,
        "external_id": external_id,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "source": body.source,
        "caption": body.caption,
        "caption_json": _json_text(body.caption_json),
        "model": body.model,
        "prompt_version": body.prompt_version,
        "person_count": body.person_count,
        "confidence": body.confidence,
        "raw_json": raw_json,
        "thumbnail_path": thumbnail_path,
    }
    # caption / caption_json / model / prompt_version / person_count /
    # confidence / source are updated independently, and only when the request
    # actually carried that field (an omitted field never clears a stored one).
    optional_provided = {
        name
        for name in provided
        if name
        in {
            "caption",
            "caption_json",
            "model",
            "prompt_version",
            "person_count",
            "confidence",
            "source",
        }
    }
    result = db.ingest_event(
        data,
        optional_provided,
        event_clip_enabled=settings.event_clip_enabled,
    )
    _remove_old_thumbnail(result.get("previous_thumbnail_path"))
    worker.wake()
    row = result.get("row")
    return {
        "created": bool(result.get("created")),
        "event": _event_payload(row) if row else {"id": result.get("id")},
    }


@app.get("/api/events")
def list_events(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    q: str | None = None,
):
    rows = db.list_events(limit=limit, offset=offset, query=q)
    return {
        "items": [_event_payload(row) for row in rows],
        "limit": limit,
        "offset": offset,
        "total": db.count_events(query=q),
    }


@app.get("/api/events/{event_id}")
def get_event(event_id: str):
    row = db.get_event(event_id)
    if not row:
        raise HTTPException(status_code=404, detail="event not found")
    return _event_payload(row)


@app.get("/api/events/{event_id}/thumbnail")
def event_thumbnail(event_id: str):
    row = db.get_event(event_id)
    if not row or not row.get("thumbnail_path"):
        raise HTTPException(status_code=404, detail="thumbnail not available")
    path = Path(str(row["thumbnail_path"]))
    if not path.is_file():
        raise HTTPException(status_code=404, detail="thumbnail file is missing")
    media_type = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-store"})


@app.get("/api/events/{event_id}/clip")
def event_clip(event_id: str):
    row = db.get_event(event_id)
    if not row or not row.get("clip_path"):
        raise HTTPException(status_code=404, detail="event clip is not ready")
    path = Path(str(row["clip_path"]))
    if not path.is_file() or row.get("clip_status") != "ready":
        raise HTTPException(status_code=404, detail="event clip is not ready")
    return FileResponse(
        path,
        media_type="video/mp4",
        headers={
            "Content-Disposition": f'inline; filename="{event_id}.mp4"',
            "Cache-Control": "public, max-age=3600",
        },
    )
