from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import sqlite3
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from .auth import (
    DUMMY_PASSWORD_HASH,
    SESSION_COOKIE_NAME,
    LoginAttemptLimiter,
    generate_session_token,
    hash_password,
    hash_session_token,
    is_reserved_username,
    is_valid_password,
    is_valid_username,
    verify_password,
)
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

# Observability for best-effort audit writes (also exposed in /api/health).
_audit_write_failures = 0
_audit_write_failures_lock = threading.Lock()

# Blocked-login audit rows are aggregated per (IP + username) in short time
# buckets: the first blocked attempt inserts one row; later attempts in the
# same bucket only increment an in-memory count that is persisted when the
# bucket rolls over (or on shutdown).  This keeps 429 bursts from writing one
# row per request.
_BLOCKED_LOGIN_AUDIT_BUCKET_MS = 60_000
_blocked_login_audit_lock = threading.Lock()
_blocked_login_audit_open: dict[str, dict[str, Any]] = {}

settings: Settings = load_settings()
ensure_directories(settings)
db = Database(settings.db_path)
db.init()
hls_manager = HlsManager(settings, db)
live_manager = LiveHlsManager(settings)
indexer = RecordingIndexer(settings, db)
worker = MediaWorker(settings, db, hls_manager)
retention = RetentionManager(settings, db)
login_limiter = LoginAttemptLimiter(
    settings.auth_max_failed_attempts, settings.auth_lockout_seconds
)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
# The SPA HTML is deliberately NOT under the public /static mount (M4).  The
# public static tree only contains login.html and the CSS/JS/HLS assets.
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
_LOGIN_FALLBACK_HTML = (
    "<!doctype html><html lang=\"zh\"><head><meta charset=\"utf-8\">"
    "<title>登录</title></head><body><h1>登录</h1>"
    "<p>登录页面文件尚未安装（static/login.html）。</p></body></html>"
)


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
        try:
            # Persist final counts of the last blocked-login audit bucket.
            await run_in_threadpool(_flush_blocked_login_audits, now_ms(), force=True)
        except Exception:
            LOGGER.exception("could not flush blocked-login audit counts")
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


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """Return minimal validation errors; never echo submitted input values.

    FastAPI's default handler includes Pydantic's ``input`` (and sometimes
    ``ctx``), which can reflect mistyped credentials back into client/proxy
    logs.  Only loc/msg/type are kept.  The authentication middleware still
    applies the private/no-store cache policy to this 422 response.
    """
    detail = []
    for error in exc.errors():
        detail.append(
            {
                "loc": list(error.get("loc") or []),
                "msg": str(error.get("msg") or "invalid value"),
                "type": str(error.get("type") or "value_error"),
            }
        )
    return JSONResponse(status_code=422, content={"detail": detail})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Generic 500 response (no traceback/detail leak) with private cache headers.

    ServerErrorMiddleware sits outside the request-time authentication
    middleware, so this handler applies the no-store policy itself.
    """
    LOGGER.exception(
        "unhandled error on %s %s", request.method, _request_path(request)
    )
    response = JSONResponse(
        status_code=500, content={"detail": "internal server error"}
    )
    _apply_private_no_store(response)
    return response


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


class SetupRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    username: str
    password: str


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    username: str
    password: str


class PasswordChangeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    current_password: str
    new_password: str


class CreateUserRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    username: str
    password: str


class ResetPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    new_password: str


# ---- helpers ------------------------------------------------------------


def require_api_token(request: Request, authorization: str | None = Header(default=None)) -> None:
    # POST /api/events is authenticated by API_TOKEN, not by a browser
    # session.  The audit actor is therefore api-token/anonymous, never the
    # (possibly present) session user.
    request.state.audit_actor = "anonymous"
    token = settings.api_token
    if not token:
        return
    if not authorization or not authorization.lower().startswith("bearer "):
        _audit(
            request,
            action="event.ingest",
            actor="anonymous",
            detail={"reason": "missing_token"},
            success=False,
        )
        raise HTTPException(status_code=401, detail="missing bearer token")
    supplied = authorization.split(" ", 1)[1].strip()
    if not hmac.compare_digest(supplied, token):
        _audit(
            request,
            action="event.ingest",
            actor="anonymous",
            detail={"reason": "invalid_token"},
            success=False,
        )
        raise HTTPException(status_code=401, detail="invalid bearer token")
    request.state.audit_actor = "api-token"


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


# ---- authentication / session / audit helpers ---------------------------


_XRW_HEADER = "X-Requested-With"
_XRW_VALUE = "XMLHttpRequest"
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_PUBLIC_GET_PATHS = {"/login", "/api/health", "/api/auth/status", "/favicon.ico"}
_PUBLIC_POST_PATHS = {"/api/setup", "/api/login", "/api/logout", "/api/events"}
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]+")
_EVENT_DETAIL_RE = re.compile(r"^/api/events/([^/]+)$")
_EVENT_CLIP_RE = re.compile(r"^/api/events/([^/]+)/clip$")
_EXPORT_DOWNLOAD_RE = re.compile(r"^/api/exports/([^/]+)/download$")
_PLAY_SESSION_RE = re.compile(r"^/api/play/([^/]+)$")
_USERNAME_RULE = (
    "username must be 3-32 characters of A-Z, a-z, 0-9, underscore, dot or dash"
)
_RESERVED_USERNAME_RULE = "username is reserved for audit identities"
_PASSWORD_RULE = "password must be 8-200 characters"


def _request_path(request: Request) -> str:
    """Return the effective route path (same rule as Starlette's router).

    Starlette strips a non-empty ASGI ``root_path`` prefix from
    ``scope["path"]`` before matching routes (``get_route_path``).  The auth,
    CSRF and audit guards must use exactly that effective path; otherwise a
    mounted prefix can make the guard and the router disagree.
    """
    scope = request.scope
    raw = scope.get("path")
    path = str(raw) if raw is not None else str(request.url.path or "/")
    root_path = str(scope.get("root_path") or "")
    if not root_path:
        return path
    if not path.startswith(root_path):
        return path
    if path == root_path:
        return ""
    if path[len(root_path)] == "/":
        return path[len(root_path) :]
    return path


def _login_redirect_url(request: Request) -> str:
    prefix = str(request.scope.get("root_path") or "").rstrip("/")
    if prefix.startswith("/"):
        return f"{prefix}/login"
    return "/login"


def _clean_text(value: Any, limit: int) -> str | None:
    """Remove control characters (log injection) and bound the length."""
    if value is None:
        return None
    text = _CONTROL_CHAR_RE.sub(" ", str(value)).strip()
    if not text:
        return None
    return text[: max(1, int(limit))]


def _client_ip(request: Request) -> str:
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    return _clean_text(host or "unknown", 64) or "unknown"


def _user_agent_fingerprint(request: Request) -> str | None:
    """Store only a hash of the (untrusted) User-Agent, never the raw value."""
    value = request.headers.get("user-agent")
    if not value:
        return None
    digest = hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()
    return f"sha256:{digest}"


_SAFE_AUDIT_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def _audit_identifier(value: Any) -> str | None:
    """Keep safe route/query identifiers, hash anything else.

    Audit targets (event ids, export ids, session ids, camera ids from a
    query) can originate from URLs.  They are not trusted free text: only a
    strict identifier shape is persisted verbatim, otherwise a one-way hash is
    stored so secrets/control data never reach audit storage or its API.
    """
    if value is None:
        return None
    text = str(value)
    if _SAFE_AUDIT_ID_RE.fullmatch(text):
        return text
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    return f"sha256:{digest[:32]}"


def _audit_login_target(username: Any) -> str:
    """Login failures only keep a valid (and non-reserved) username."""
    if is_valid_username(username) and not is_reserved_username(username):
        return str(username)
    return "invalid"


def _record_audit_write_failure() -> None:
    global _audit_write_failures
    with _audit_write_failures_lock:
        _audit_write_failures += 1


def _audit_write_failure_count() -> int:
    with _audit_write_failures_lock:
        return _audit_write_failures


def _is_safe_static_path(path: str) -> bool:
    if not path.startswith("/static/"):
        return False
    rest = path[len("/static/") :]
    # Reject percent-encoding, NUL and backslashes as well: the public static
    # allowlist must never depend on how a server decodes the URL.  The real
    # assets use plain names, so canonical requests are unaffected.
    if not rest or "%" in rest or "\x00" in rest or "\\" in rest:
        return False
    # Reject dot segments and empty segments so /static/../api/... (or a
    # percent-decoded variant) can never be treated as public.
    parts = rest.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    # The main SPA template lives outside the public static tree (M4).  Only
    # login.html is an allowed public HTML alias; any stale/extra HTML file in
    # static/ must not be anonymously readable.
    filename = parts[-1].lower()
    if filename.endswith((".html", ".htm")) and filename != "login.html":
        return False
    return True


def _is_cacheable_public_static(path: str) -> bool:
    """Public CSS/JS/HLS assets may keep their cache headers.

    HTML (including login.html), error responses and anything that requires a
    session are never shared-cacheable.
    """
    if not _is_safe_static_path(path):
        return False
    filename = path.rsplit("/", 1)[-1].lower()
    return not filename.endswith((".html", ".htm"))


def _is_cacheable_public_request(method: str, path: str) -> bool:
    return method.upper() in {"GET", "HEAD"} and _is_cacheable_public_static(path)


_PRIVATE_NO_STORE_HEADERS = {
    "Cache-Control": "private, no-store",
    "Pragma": "no-cache",
    "Expires": "0",
}


def _apply_private_no_store(response: Any) -> None:
    for name, value in _PRIVATE_NO_STORE_HEADERS.items():
        response.headers[name] = value


def _apply_cache_policy(method: str, path: str, response: Any) -> None:
    """Overwrite cache headers for everything except cacheable public assets.

    This runs in the authentication middleware so it applies uniformly to
    FileResponse media (including 200/206), thumbnails, HLS/live segments,
    event clips, export downloads, pages, API JSON and redirects/errors.

    Public CSS/JS/HLS assets are marked ``no-cache`` so the browser keeps the
    response's ETag/Last-Modified and revalidates it.  This avoids a stale
    cached app.js/style.css continuing to send old API requests after a
    deploy.  They are never marked private/no-store; HTML and all session or
    auth responses remain private/no-store.
    """
    if _is_cacheable_public_request(method, path) and response.status_code < 400:
        response.headers["Cache-Control"] = "no-cache"
        return
    _apply_private_no_store(response)


def _is_public_request(method: str, path: str) -> bool:
    method = method.upper()
    if method in {"GET", "HEAD"}:
        return path in _PUBLIC_GET_PATHS or _is_safe_static_path(path)
    if method == "POST":
        return path in _PUBLIC_POST_PATHS
    return False


def _is_media_path(path: str) -> bool:
    return (
        path == "/api"
        or path.startswith("/api/")
        or path.startswith("/hls/")
        or path.startswith("/live/")
    )


def _session_token(request: Request) -> str | None:
    raw = request.headers.get("cookie") or ""
    for part in raw.split(";"):
        name, separator, value = part.strip().partition("=")
        if not separator or name.strip() != SESSION_COOKIE_NAME:
            continue
        token = value.strip().strip('"')
        if token:
            return token
    return None


def _user_from_session(session: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(session["user_id"]),
        "username": session["username"],
        "created_at_ms": int(session["user_created_at_ms"]),
        "last_login_ms": session.get("user_last_login_ms"),
    }


def _user_public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "created_at_ms": int(row["created_at_ms"]),
        "last_login_ms": row.get("last_login_ms"),
    }


def _json_detail(detail: Any) -> str | None:
    if detail is None:
        return None
    if isinstance(detail, str):
        text = detail
    else:
        try:
            text = json.dumps(detail, ensure_ascii=False, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            text = json.dumps({"unserializable": True})
    if len(text) > 8000:
        text = json.dumps({"truncated": True, "original_length": len(text)})
    return text


def _default_audit_actor(request: Request) -> str:
    actor = getattr(request.state, "audit_actor", None)
    if actor:
        return str(actor)
    user = getattr(request.state, "user", None)
    if user:
        return str(user["username"])
    return "anonymous"


def _audit(
    request: Request,
    *,
    action: str,
    actor: str | None = None,
    target: str | None = None,
    detail: Any = None,
    success: bool = True,
) -> int | None:
    """Best-effort audit write.  Never raises into the request path.

    Returns the inserted audit row id, or None when the write failed.  The
    User-Agent is persisted only as a hash; targets are validated/hashed.
    """
    try:
        return db.insert_audit_log(
            action=action,
            actor=_clean_text(actor if actor is not None else _default_audit_actor(request), 64)
            or "anonymous",
            target=_audit_identifier(target),
            detail=_json_detail(detail),
            ip=_client_ip(request),
            user_agent=_user_agent_fingerprint(request),
            success=bool(success),
            ts_ms=now_ms(),
        )
    except Exception:
        _record_audit_write_failure()
        LOGGER.exception("audit log write failed action=%s", action)
        return None


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.auth_session_ttl_seconds,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.auth_cookie_secure,
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.auth_cookie_secure,
    )


def _response_sets_session_cookie(response: Any) -> bool:
    prefix = (SESSION_COOKIE_NAME + "=").lower().encode("latin-1")
    try:
        raw_headers = getattr(response, "raw_headers", None) or []
        for name, value in raw_headers:
            if bytes(name).lower() == b"set-cookie" and bytes(value).lower().startswith(prefix):
                return True
    except Exception:
        pass
    try:
        headers = getattr(response, "headers", None)
        if headers is not None:
            for value in headers.getlist("set-cookie"):
                if value.lower().startswith(prefix.decode("latin-1")):
                    return True
    except Exception:
        pass
    return False


def _login_key(request: Request, username: Any) -> str:
    normalized = _clean_text(username, 128) or ""
    return f"{_client_ip(request)}|{normalized.casefold()}"


def _blocked_login_bucket(now: int) -> int:
    return int(now) // _BLOCKED_LOGIN_AUDIT_BUCKET_MS


def _update_audit_detail_best_effort(audit_id: int, detail: Any) -> None:
    try:
        if not db.update_audit_log_detail(audit_id, _json_detail(detail)):
            LOGGER.warning("audit aggregate row %s no longer exists", audit_id)
    except Exception:
        _record_audit_write_failure()
        LOGGER.exception("audit log aggregate update failed row=%s", audit_id)


def _flush_blocked_login_audits(now: int, *, force: bool = False) -> None:
    """Persist final counts for closed blocked-login buckets.

    The first blocked attempt of a bucket inserted one row immediately.  Later
    attempts in the same bucket only incremented an in-memory count; it is
    written here when the bucket rolls over (or at shutdown).  A blocked burst
    therefore causes one insert per bucket, not one insert per 429.
    """
    current = _blocked_login_bucket(now)
    closed: list[dict[str, Any]] = []
    with _blocked_login_audit_lock:
        for key, state in list(_blocked_login_audit_open.items()):
            if force or state["bucket"] < current:
                closed.append(state)
                _blocked_login_audit_open.pop(key, None)
    for state in closed:
        if state.get("audit_id") is not None and state["count"] > 1:
            detail = dict(state["detail_base"])
            detail["count"] = int(state["count"])
            _update_audit_detail_best_effort(int(state["audit_id"]), detail)


def _note_blocked_login_audit(
    request: Request, key: str, target: str, now: int
) -> None:
    """Aggregate one blocked login attempt into the current time bucket."""
    # A request may reach here with an open bucket from an earlier time slice;
    # persist that earlier count before replacing/inserting.
    _flush_blocked_login_audits(now)
    current = _blocked_login_bucket(now)
    detail_base = {
        "reason": "rate_limited",
        "window_ms": _BLOCKED_LOGIN_AUDIT_BUCKET_MS,
    }
    with _blocked_login_audit_lock:
        existing = _blocked_login_audit_open.get(key)
        if existing is not None and existing["bucket"] == current:
            existing["count"] += 1
            return
        state = {
            "bucket": current,
            "count": 1,
            "audit_id": None,
            "detail_base": detail_base,
        }
        _blocked_login_audit_open[key] = state

    audit_id = _audit(
        request,
        action="auth.login.blocked",
        actor="anonymous",
        target=target,
        detail={**detail_base, "count": 1},
        success=False,
    )
    with _blocked_login_audit_lock:
        if _blocked_login_audit_open.get(key) is state:
            state["audit_id"] = audit_id


def _optional_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def require_session(request: Request) -> dict[str, Any]:
    """Defense-in-depth dependency for endpoints that need the current user.

    The middleware already rejects unauthenticated requests; this makes a
    misconfigured route fail closed as well.
    """
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="authentication required")
    return user


def _audit_read_spec(request: Request, response: Response) -> tuple[str, str | None, Any] | None:
    """Map authenticated read/stop requests to audit actions.

    Only the stable read/stop actions are recorded here; actions that need
    precise target/detail (login, setup, play.start, export.create, rescan,
    event.ingest, user management, ...) are recorded explicitly in endpoints.
    """
    method = request.method.upper()
    path = _request_path(request)
    if method == "GET":
        if path == "/api/events":
            # The UI polls events every 15 seconds.  Only explicit user
            # open/refresh requests carry audit=1; quiet polling does not, so
            # it must not flood audit_logs.
            if request.query_params.get("audit") != "1":
                return None
            params = request.query_params
            return (
                "event.list",
                None,
                {
                    "limit": _optional_int(params.get("limit")),
                    "offset": _optional_int(params.get("offset")),
                    "query_present": bool(params.get("q")),
                },
            )
        match = _EVENT_DETAIL_RE.fullmatch(path)
        if match:
            return "event.view", match.group(1), None
        match = _EVENT_CLIP_RE.fullmatch(path)
        if match:
            return "event.clip", match.group(1), None
        match = _EXPORT_DOWNLOAD_RE.fullmatch(path)
        if match:
            return "export.download", match.group(1), None
        if path == "/api/segments":
            # Same rule as event.list: explicit open/refresh only.
            if request.query_params.get("audit") != "1":
                return None
            params = request.query_params
            return (
                "segment.list",
                params.get("camera_id") or settings.camera_id,
                {
                    "limit": _optional_int(params.get("limit")),
                    "offset": _optional_int(params.get("offset")),
                },
            )
        return None
    if method == "DELETE":
        match = _PLAY_SESSION_RE.fullmatch(path)
        if match:
            return "play.stop", match.group(1), None
        if path == "/api/live":
            return "live.stop", "live", None
    return None


@app.middleware("http")
async def authentication_middleware(request: Request, call_next):
    method = request.method.upper()
    path = _request_path(request)
    token = _session_token(request)
    cookie_present = bool(token)
    session_valid = False
    token_hash: str | None = None
    user: dict[str, Any] | None = None
    if token:
        token_hash = hash_session_token(token)
        try:
            # Never run SQLite on the event loop.  A base-timeout read can
            # block, so it runs in the threadpool.
            session = await run_in_threadpool(db.get_session, token_hash)
        except Exception:
            LOGGER.exception("session lookup failed")
            session = None
        if session:
            # A legacy account whose name collides with the anonymous/device
            # audit namespace must not keep a working session either.
            if is_reserved_username(session["username"]):
                session = None
            else:
                session_valid = True
                user = _user_from_session(session)

    request.state.user = user
    request.state.session_token_hash = token_hash if session_valid else None
    request.state.authenticated = session_valid
    request.state.audit_actor = None

    # CSRF marker is required for every state-changing request except the
    # API_TOKEN device ingress POST /api/events.  Checked before the session
    # gate so a missing marker is always a 403.
    if method in _UNSAFE_METHODS and not (method == "POST" and path == "/api/events"):
        if request.headers.get(_XRW_HEADER) != _XRW_VALUE:
            response = JSONResponse(
                {"detail": "X-Requested-With: XMLHttpRequest header required"},
                status_code=403,
            )
            if cookie_present and not session_valid:
                _clear_session_cookie(response)
            _apply_cache_policy(method, path, response)
            return response

    if not _is_public_request(method, path) and user is None:
        if _is_media_path(path):
            response = JSONResponse(
                {"detail": "authentication required"}, status_code=401
            )
        else:
            response = RedirectResponse(url=_login_redirect_url(request), status_code=302)
        if cookie_present:
            _clear_session_cookie(response)
        _apply_cache_policy(method, path, response)
        return response

    response = await call_next(request)
    _apply_cache_policy(method, path, response)

    # Expired/unknown token: drop the stale cookie unless the endpoint just
    # issued a fresh session cookie (login/setup).  A response carrying a
    # Set-Cookie must never be shared-cacheable (e.g. public static asset
    # requested with an expired cookie).
    if cookie_present and not session_valid and not _response_sets_session_cookie(response):
        try:
            _clear_session_cookie(response)
            _apply_private_no_store(response)
        except Exception:
            LOGGER.exception("could not clear stale session cookie")

    if user is not None:
        try:
            spec = _audit_read_spec(request, response)
            if spec is not None:
                action, target, detail = spec
                audit_detail: dict[str, Any] = dict(detail) if isinstance(detail, dict) else {}
                # Record the actual outcome (at least the HTTP status) instead
                # of only inferring success from < 400.
                audit_detail["status"] = int(response.status_code)
                await run_in_threadpool(
                    _audit,
                    request,
                    action=action,
                    actor=str(user["username"]),
                    target=target,
                    detail=audit_detail,
                    success=response.status_code < 400,
                )
        except Exception:
            LOGGER.exception("read audit middleware failed")
    return response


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
    # Best-effort audit writes drop (short timeout) instead of blocking a
    # request; expose the process-local failure count for observability.
    payload["audit_write_failures"] = _audit_write_failure_count()
    payload["server_time_ms"] = now
    return payload


# ---- basic / browser endpoints -----------------------------------------


@app.get("/login")
def login_page():
    page = STATIC_DIR / "login.html"
    if page.is_file():
        return FileResponse(page)
    # The login page is owned by the frontend implementation.  Keep /login
    # reachable (and public) even if that asset has not been installed yet.
    return HTMLResponse(_LOGIN_FALLBACK_HTML)


@app.get("/")
def index_page():
    page = TEMPLATES_DIR / "index.html"
    if not page.is_file():
        raise HTTPException(status_code=404, detail="index template not found")
    return FileResponse(page)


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


# ---- authentication / user management / audit endpoints -----------------


@app.get("/api/auth/status")
def auth_status(request: Request):
    user = getattr(request.state, "user", None)
    return {
        "setup_required": db.count_users() == 0,
        "authenticated": user is not None,
        "username": user["username"] if user else None,
    }


@app.post("/api/setup")
def setup(body: SetupRequest, request: Request, response: Response):
    # Existing users always win, even if the supplied data is malformed: the
    # endpoint is only an initial-installation action.
    if db.count_users() > 0:
        raise HTTPException(status_code=409, detail="setup has already been completed")
    if is_reserved_username(body.username):
        raise HTTPException(status_code=422, detail=_RESERVED_USERNAME_RULE)
    if not is_valid_username(body.username):
        raise HTTPException(status_code=422, detail=_USERNAME_RULE)
    if not is_valid_password(body.password):
        raise HTTPException(status_code=422, detail=_PASSWORD_RULE)
    password_hash = hash_password(body.password)
    stamp = now_ms()
    token = generate_session_token()
    token_hash = hash_session_token(token)
    # User + first session + last_login are created in one transaction.  The
    # first user is not visible to another login (and thus cannot have its
    # password rotated/revoked) until the setup session also exists.
    user = db.create_first_user_and_session(
        body.username,
        password_hash,
        token_hash=token_hash,
        expires_at_ms=stamp + settings.auth_session_ttl_seconds * 1000,
        created_at_ms=stamp,
        ip=_client_ip(request),
        user_agent=_user_agent_fingerprint(request),
        now_ms_value=stamp,
    )
    if user is None:
        # Another request created the first user between the count and the
        # transactional insert (its transaction won).
        raise HTTPException(status_code=409, detail="setup has already been completed")
    _set_session_cookie(response, token)
    _audit(
        request,
        action="auth.setup",
        actor=user["username"],
        target=str(user["id"]),
        detail={"username": user["username"]},
    )
    return {"user": _user_public(user)}


@app.post("/api/login")
def login(body: LoginRequest, request: Request, response: Response):
    username = body.username
    password = body.password
    stamp = now_ms()
    _flush_blocked_login_audits(stamp)
    key = _login_key(request, username)
    attempted = _audit_login_target(username)
    # Atomically reserve an attempt slot; concurrent requests for the same
    # key cannot all race past a separate pre-check.
    if not login_limiter.try_acquire(key, now_ms=stamp):
        _note_blocked_login_audit(request, key, attempted, stamp)
        raise HTTPException(
            status_code=429, detail="too many failed login attempts; try again later"
        )
    completed = False
    try:
        # Valid usernames are at most 32 characters; anything longer cannot
        # match and is not even sent to SQLite (avoids large parameter/lookup).
        user = db.get_user_by_username(username) if 0 < len(username) <= 64 else None
        if user is not None and is_reserved_username(user["username"]):
            # Legacy/reserved identity: never authenticate as anonymous/device
            # namespace.  New accounts with these names are rejected on create.
            user = None
        if user is None:
            # Spend comparable work for unknown usernames (no user enumeration
            # via response text or obvious timing differences).
            if len(password) <= 200:
                verify_password(password, DUMMY_PASSWORD_HASH)
            valid = False
        else:
            valid = len(password) <= 200 and verify_password(password, user["password_hash"])
        if not valid:
            login_limiter.complete_failure(key, now_ms=stamp)
            completed = True
            _audit(
                request,
                action="auth.login.failure",
                actor="anonymous",
                target=attempted,
                detail={"reason": "invalid_credentials"},
                success=False,
            )
            # Identical response for unknown user / wrong password.
            raise HTTPException(status_code=401, detail="invalid username or password")

        # The password was verified against the hash read above.  Session
        # insertion re-checks that exact hash in one write transaction, so a
        # concurrent password change/reset cannot leave a newly issued session
        # alive after revoking old ones.
        token = generate_session_token()
        token_hash = hash_session_token(token)
        fresh = db.create_session_for_password(
            token_hash,
            int(user["id"]),
            stamp + settings.auth_session_ttl_seconds * 1000,
            expected_password_hash=user["password_hash"],
            created_at_ms=stamp,
            ip=_client_ip(request),
            user_agent=_user_agent_fingerprint(request),
        )
        if fresh is None:
            # The credential version changed between verification and insert.
            login_limiter.complete_failure(key, now_ms=stamp)
            completed = True
            _audit(
                request,
                action="auth.login.failure",
                actor="anonymous",
                target=attempted,
                detail={"reason": "invalid_credentials"},
                success=False,
            )
            raise HTTPException(status_code=401, detail="invalid username or password")

        login_limiter.complete_success(key)
        completed = True
        _set_session_cookie(response, token)
        _audit(
            request,
            action="auth.login.success",
            actor=fresh["username"],
            target=str(fresh["id"]),
            detail={"username": fresh["username"]},
        )
        return {"user": _user_public(fresh)}
    finally:
        if not completed:
            # Unexpected error: release the reservation without counting it as
            # a failed credential check.
            login_limiter.cancel(key, now_ms=stamp)


@app.post("/api/logout")
def logout(request: Request, response: Response):
    user = getattr(request.state, "user", None)
    token_hash = getattr(request.state, "session_token_hash", None)
    if user is not None and token_hash:
        db.delete_session(token_hash)
        _audit(
            request,
            action="auth.logout",
            actor=user["username"],
            target=str(user["id"]),
            detail={"username": user["username"]},
        )
    _clear_session_cookie(response)
    return {"ok": True}


@app.get("/api/me")
def me(request: Request, user: dict[str, Any] = Depends(require_session)):
    return {"user": _user_public(user)}


@app.post("/api/me/password")
def change_own_password(
    body: PasswordChangeRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    if not is_valid_password(body.new_password):
        raise HTTPException(status_code=422, detail=_PASSWORD_RULE)
    row = db.get_user(user["id"])
    if not row:
        raise HTTPException(status_code=401, detail="authentication required")
    if len(body.current_password) > 200 or not verify_password(
        body.current_password, row["password_hash"]
    ):
        _audit(
            request,
            action="user.password.change",
            target=str(user["id"]),
            detail={"reason": "invalid_current_password"},
            success=False,
        )
        raise HTTPException(status_code=400, detail="current password is incorrect")
    new_hash = hash_password(body.new_password)
    # Compare-and-swap against the hash we just verified; if a concurrent
    # reset/change won, do not overwrite it.  The password update and the
    # revocation of every other session commit in the same transaction.
    changed = db.change_user_password(
        user["id"],
        new_hash,
        expected_password_hash=row["password_hash"],
        keep_token_hash=request.state.session_token_hash,
    )
    if not changed:
        _audit(
            request,
            action="user.password.change",
            target=str(user["id"]),
            detail={"reason": "stale_password"},
            success=False,
        )
        raise HTTPException(
            status_code=409,
            detail="password was changed concurrently; please try again",
        )
    _audit(
        request,
        action="user.password.change",
        target=str(user["id"]),
        detail={"username": user["username"]},
    )
    return {"ok": True}


@app.get("/api/users")
def list_users(user: dict[str, Any] = Depends(require_session)):
    users = db.list_users()
    return {"items": users, "total": len(users)}


@app.post("/api/users", status_code=201)
def create_user(body: CreateUserRequest, request: Request, user: dict[str, Any] = Depends(require_session)):
    if is_reserved_username(body.username):
        raise HTTPException(status_code=422, detail=_RESERVED_USERNAME_RULE)
    if not is_valid_username(body.username):
        raise HTTPException(status_code=422, detail=_USERNAME_RULE)
    if not is_valid_password(body.password):
        raise HTTPException(status_code=422, detail=_PASSWORD_RULE)
    password_hash = hash_password(body.password)
    try:
        created = db.create_user(body.username, password_hash)
    except sqlite3.IntegrityError:
        # users.username is UNIQUE COLLATE NOCASE (including case variants).
        _audit(
            request,
            action="user.create",
            target=None,
            detail={
                "reason": "duplicate_username",
                "username": _clean_text(body.username, 32),
            },
            success=False,
        )
        raise HTTPException(status_code=409, detail="username already exists")
    _audit(
        request,
        action="user.create",
        target=str(created["id"]),
        detail={"username": created["username"]},
    )
    return {"user": _user_public(created)}


@app.delete("/api/users/{user_id}")
def delete_user(
    user_id: int, request: Request, user: dict[str, Any] = Depends(require_session)
):
    target = db.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="user not found")
    result = db.delete_user_guarded(user_id, int(user["id"]))
    if result == "self":
        _audit(
            request,
            action="user.delete",
            target=str(user_id),
            detail={"reason": "self_delete"},
            success=False,
        )
        raise HTTPException(status_code=400, detail="you cannot delete your own account")
    if result == "last":
        _audit(
            request,
            action="user.delete",
            target=str(user_id),
            detail={"reason": "last_user"},
            success=False,
        )
        raise HTTPException(status_code=409, detail="cannot delete the last user")
    if result == "not_found":
        raise HTTPException(status_code=404, detail="user not found")
    _audit(
        request,
        action="user.delete",
        target=str(user_id),
        detail={"username": target["username"]},
    )
    return {"ok": True}


@app.post("/api/users/{user_id}/password")
def reset_user_password(
    user_id: int,
    body: ResetPasswordRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    # Changing your own password through this admin reset path would bypass
    # the current-password check.  Self-service is /api/me/password only.
    if int(user_id) == int(user["id"]):
        _audit(
            request,
            action="user.password.reset",
            target=str(user_id),
            detail={"reason": "self_reset_forbidden"},
            success=False,
        )
        raise HTTPException(
            status_code=400,
            detail="use /api/me/password to change your own password (current password required)",
        )
    target = db.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="user not found")
    if not is_valid_password(body.new_password):
        raise HTTPException(status_code=422, detail=_PASSWORD_RULE)
    new_hash = hash_password(body.new_password)
    # Update the password and revoke ALL target sessions in one transaction.
    if not db.reset_user_password(user_id, new_hash):
        raise HTTPException(status_code=404, detail="user not found")
    _audit(
        request,
        action="user.password.reset",
        target=str(user_id),
        detail={"username": target["username"]},
    )
    return {"ok": True}


def _parse_optional_time(value: str | None, label: str) -> int | None:
    if value is None or value == "":
        return None
    try:
        return parse_time_value(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"invalid {label} time: {exc}") from exc


@app.get("/api/audit-logs")
def list_audit_logs(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    action: str | None = None,
    actor: str | None = None,
    since: str | None = None,
    until: str | None = None,
    user: dict[str, Any] = Depends(require_session),
):
    since_ms = _parse_optional_time(since, "since")
    until_ms = _parse_optional_time(until, "until")
    rows = db.list_audit_logs(
        limit=limit,
        offset=offset,
        action=action,
        actor=actor,
        since_ms=since_ms,
        until_ms=until_ms,
    )
    items = []
    for row in rows:
        item = dict(row)
        item["success"] = bool(row.get("success"))
        items.append(item)
    return {
        "items": items,
        "total": db.count_audit_logs(
            action=action, actor=actor, since_ms=since_ms, until_ms=until_ms
        ),
        "limit": limit,
        "offset": offset,
    }


@app.post("/api/rescan")
def rescan(request: Request, user: dict[str, Any] = Depends(require_session)):
    indexer.wake(full=True)
    _audit(
        request,
        action="rescan",
        target=settings.camera_id,
        detail={"camera_id": settings.camera_id, "full": True},
    )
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
def play(body: PlayRequest, request: Request, user: dict[str, Any] = Depends(require_session)):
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
    _audit(
        request,
        action="play.start",
        target=session.session_id,
        detail={
            "camera_id": camera_id,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "transcode": bool(result.get("transcode")),
            "session_id": session.session_id,
        },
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
def start_live(request: Request, user: dict[str, Any] = Depends(require_session)):
    try:
        result = live_manager.ensure()
    except LiveUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except LiveTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except LiveStartError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except MediaError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    _audit(
        request,
        action="live.start",
        target=_clean_text(result.get("session_id"), 128) or settings.camera_id,
        detail={
            "camera_id": settings.camera_id,
            "session_id": result.get("session_id"),
            "transcode": bool(result.get("transcode")),
        },
    )
    return result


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
def create_export(body: ExportRequest, request: Request, user: dict[str, Any] = Depends(require_session)):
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
    payload = _export_payload(job) if job else {"id": job_id}
    _audit(
        request,
        action="export.create",
        target=job_id,
        detail={
            "camera_id": camera_id,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "exact": exact,
            "height": max(0, int(body.height or 0)),
        },
    )
    return payload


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
def ingest_event(body: EventIn, request: Request):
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
    event_id = str(result.get("id"))
    _audit(
        request,
        action="event.ingest",
        target=event_id,
        # Never log external free text (source/external_id/caption) or the
        # thumbnail payload.  Only internal identifiers and trusted values.
        detail={
            "camera_id": camera_id,
            "created": bool(result.get("created")),
            "revision": int(row.get("revision") or 1) if row else None,
        },
    )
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
