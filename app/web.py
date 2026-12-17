from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import mimetypes
import shutil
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
from .media import (
    HlsBusyError,
    HlsManager,
    MediaError,
    RangeUnavailableError,
    resolve_range,
)
from .utils import now_ms, parse_time_value
from .worker import MediaWorker

LOGGER = logging.getLogger(__name__)

settings: Settings = load_settings()
ensure_directories(settings)
db = Database(settings.db_path)
db.init()
hls_manager = HlsManager(settings, db)
indexer = RecordingIndexer(settings, db)
worker = MediaWorker(settings, db, hls_manager)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.api_token:
        LOGGER.warning("API_TOKEN is not set; POST /api/events is unauthenticated")
    hls_manager.cleanup_startup()
    indexer.start()
    worker.start()
    LOGGER.info("NAS service ready camera=%s data=%s", settings.camera_id, settings.data_dir)
    try:
        yield
    finally:
        indexer.stop()
        worker.stop()
        hls_manager.close_all()
        LOGGER.info("NAS service stopped")


app = FastAPI(
    title="Trip RTSP / MP4 Archive Service",
    version="0.1.0",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---- models -------------------------------------------------------------


class PlayRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    camera_id: str | None = None
    start: Any
    end: Any
    transcode: bool = False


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
        "download_url": download_url,
    }


def _save_thumbnail(event_id: str, encoded: str) -> Path:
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
    path = thumb_dir / f"{event_id}{suffix}"
    path.write_bytes(raw)
    return path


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


# ---- basic / browser endpoints -----------------------------------------


@app.get("/")
def index_page():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "camera_id": settings.camera_id}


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
        "max_play_seconds": settings.max_play_seconds,
        "max_export_seconds": settings.max_export_seconds,
        "api_token_configured": bool(settings.api_token),
    }


@app.get("/api/status")
def status():
    return {
        "ok": True,
        "camera_id": settings.camera_id,
        "latest_end_ms": db.latest_segment_end(settings.camera_id),
        "indexer_last_scan_ms": indexer.last_scan_ms,
        "indexer_last_error": indexer.last_error,
        "server_time_ms": now_ms(),
    }


@app.post("/api/rescan")
def rescan():
    indexer.wake()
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
    for segment in segments:
        start = max(start_ms, int(segment["start_ms"]))
        end = min(end_ms, int(segment["end_ms"]))
        if end <= start:
            continue
        if merged and start <= merged[-1]["end_ms"] + 3000:
            merged[-1]["end_ms"] = max(merged[-1]["end_ms"], end)
        else:
            merged.append({"start_ms": start, "end_ms": end})
    return {"camera_id": settings.camera_id, "intervals": merged}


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


@app.get("/hls/{session_id}/{filename}")
def hls_file(session_id: str, filename: str):
    path = hls_manager.resolve_file(session_id, filename)
    if not path:
        raise HTTPException(status_code=404, detail="HLS file not found")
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


# ---- exports ------------------------------------------------------------


@app.post("/api/exports")
def create_export(body: ExportRequest):
    camera_id = _camera_id(body.camera_id)
    start_ms, end_ms = _parse_range(body.start, body.end, settings.max_export_seconds)
    try:
        resolve_range(db, camera_id, start_ms, end_ms)
    except RangeUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MediaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    import uuid as _uuid

    job_id = _uuid.uuid4().hex
    output_path = settings.export_dir / f"{job_id}.mp4"
    log_path = settings.export_dir / f"{job_id}.log"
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
        }
    )
    worker.wake()
    job = db.get_export_job(job_id)
    return _export_payload(job) if job else {"id": job_id}


@app.get("/api/exports")
def list_exports(limit: int = Query(default=50, ge=1, le=200)):
    return {"items": [_export_payload(row) for row in db.list_export_jobs(limit=limit)]}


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

    encoded_thumbnail = body.thumbnail_base64 or body.thumbnail
    existing = db.find_event_by_external(camera_id, external_id) if external_id else None
    event_id = existing["id"] if existing else uuid.uuid4().hex

    thumbnail_path: str | None = None
    if encoded_thumbnail:
        thumbnail_path = str(_save_thumbnail(event_id, encoded_thumbnail))

    payload_for_raw = body.model_dump(exclude={"thumbnail", "thumbnail_base64"}, exclude_none=True)
    raw_json = json.dumps(payload_for_raw, ensure_ascii=False, default=str)[:200000]

    caption_json = _json_text(body.caption_json)

    if existing:
        fields: dict[str, Any] = {"updated_at_ms": now_ms(), "raw_json": raw_json}
        if body.caption is not None:
            fields["caption"] = body.caption
            fields["caption_json"] = caption_json
            fields["model"] = body.model
            fields["prompt_version"] = body.prompt_version
        if body.person_count is not None:
            fields["person_count"] = body.person_count
        if body.confidence is not None:
            fields["confidence"] = body.confidence
        if body.source is not None:
            fields["source"] = body.source
        if start_ms != int(existing["detection_start_ms"]) or end_ms != int(existing["detection_end_ms"]):
            fields.update(
                {
                    "detection_start_ms": start_ms,
                    "detection_end_ms": end_ms,
                    "clip_start_ms": start_ms,
                    "clip_end_ms": end_ms,
                    "clip_status": "pending" if settings.event_clip_enabled else "disabled",
                    "clip_path": None,
                    "clip_error": None,
                }
            )
            if existing.get("thumbnail_source") != "external":
                fields.update({"thumbnail_path": None, "thumbnail_status": "pending"})
        if thumbnail_path:
            fields.update(
                {
                    "thumbnail_path": thumbnail_path,
                    "thumbnail_status": "ready",
                    "thumbnail_source": "external",
                }
            )
        db.update_event(event_id, fields)
        created = False
    else:
        data = {
            "id": event_id,
            "camera_id": camera_id,
            "external_id": external_id,
            "source": body.source,
            "detection_start_ms": start_ms,
            "detection_end_ms": end_ms,
            "clip_start_ms": start_ms,
            "clip_end_ms": end_ms,
            "clip_status": "pending" if settings.event_clip_enabled else "disabled",
            "thumbnail_path": thumbnail_path,
            "thumbnail_status": "ready" if thumbnail_path else "pending",
            "thumbnail_source": "external" if thumbnail_path else None,
            "caption": body.caption,
            "caption_json": caption_json,
            "model": body.model,
            "prompt_version": body.prompt_version,
            "person_count": body.person_count,
            "confidence": body.confidence,
            "raw_json": raw_json,
            "created_at_ms": now_ms(),
            "updated_at_ms": now_ms(),
        }
        db.insert_event(data)
        created = True

    worker.wake()
    row = db.get_event(event_id)
    return {"created": created, "event": _event_payload(row) if row else {"id": event_id}}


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
