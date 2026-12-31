from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import http.client
import json
import logging
import math
import mimetypes
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode, urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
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
    if bool(settings.yolo_service_url) != bool(settings.yolo_service_token):
        # Never print either value: the URL may contain credentials and the
        # token is internal-only.
        LOGGER.warning(
            "YOLO_SERVICE_URL and YOLO_SERVICE_TOKEN must both be set; YOLO features are disabled"
        )
    elif (
        settings.yolo_service_url
        and settings.yolo_service_token
        and not _yolo_configured()
    ):
        LOGGER.warning(
            "YOLO_SERVICE_URL is not a valid http(s) URL; YOLO features are disabled"
        )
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
    # Explicit playback-only opt-in: skip gaps beyond RANGE_GAP_TOLERANCE_MS
    # when some recordings still cover the request.  Default false preserves
    # the original strict behavior; exports/event clips do not accept this flag.
    allow_gaps: bool = False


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
    event_types: list[
        Literal["bed_motion", "other_person", "main_person_leave_area"]
    ] | None = None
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


class YoloManualCalibration(BaseModel):
    """Manual bed/person/other_person ROI submission.

    ``door_roi`` (and any other unknown field) is deliberately rejected.  The
    browser's session user is added server-side as ``actor``; it is never
    accepted from the request body.
    """

    model_config = ConfigDict(extra="forbid")
    bed_roi: list[Any] | None = None
    person_roi: list[Any]
    other_person_roi: list[Any] | None = None
    sofa_roi: list[Any] | None = None
    # Required lease frame identity.  The YOLO service issues an opaque,
    # per-process-epoch string ID (for example ``lease:<epoch>:<seq>``); never
    # accept a number or coerce it.  The strict pattern rejects path/control/
    # whitespace input before forwarding.
    frame_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^lease:[0-9a-f]{24}:[1-9][0-9]{0,8}$",
    )


class YoloAutoRecalibrateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool


class YoloProposalActionRequest(BaseModel):
    """Confirm/reject one exact pending proposal, never "whatever is current"."""

    model_config = ConfigDict(extra="forbid")
    proposal_id: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$"
    )


class EventCaptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    caption: str | None
    caption_json: Any = None


class EventRecaptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start_ms: int | None = None
    end_ms: int | None = None


# ---- YOLO service proxy helpers -----------------------------------------


_YOLO_UNSET = object()
_YOLO_AUDIT_TARGET = "yolo"
_YOLO_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_YOLO_MAX_CAPTION_CLIP_BYTES = 128 * 1024 * 1024
_YOLO_MAX_CAPTION_CHARS = 4000
_YOLO_MAX_CAPTION_JSON_BYTES = 32 * 1024
# The manual-calibration drawing freezes a leased current frame.  The YOLO
# service clamps this to camera.frame_lease_max_ttl_seconds (default 30 s) and
# reports the effective TTL in X-Yolo-Frame-Lease-Ttl; the UI uses the header.
_YOLO_FRAME_LEASE_SECONDS = 30


class YoloProxyError(Exception):
    """A YOLO service failure with an already-safe client-facing message."""

    def __init__(
        self, status_code: int, detail: str, upstream_status: int | None = None
    ) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.detail = str(detail)
        self.upstream_status = upstream_status


def _yolo_service_base() -> tuple[str, str, int, str] | None:
    """Return (scheme, host, port, base_path) for the configured service.

    The URL is configuration, not user input.  Any userinfo in it is dropped
    so the dedicated bearer token is the only credential sent.  A malformed or
    incomplete setting behaves exactly like an unconfigured service.
    """
    if not settings.yolo_service_configured:
        return None
    try:
        parsed = urlsplit(settings.yolo_service_url.strip())
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if scheme not in {"http", "https"} or not host:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    base_path = parsed.path.rstrip("/")
    return scheme, host, int(port), base_path


def _yolo_configured() -> bool:
    return _yolo_service_base() is not None


def _redact_yolo_text(value: Any, *, limit: int = 500) -> str:
    """Redact configured secrets/URLs and strip control characters."""
    text = str(value)
    token = settings.yolo_service_token
    if token:
        text = text.replace(token, "[redacted]")
    url = settings.yolo_service_url.strip()
    if url:
        text = text.replace(url, "[yolo-service]")
        base = url.rstrip("/")
        if base and base != url:
            text = text.replace(base, "[yolo-service]")
    # Never reflect URL userinfo (for example http://user:pass@host).
    text = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)([^/@\s]+@)", r"\1[redacted]@", text)
    text = _CONTROL_CHAR_RE.sub(" ", text)
    return text[: max(1, int(limit))]


def _yolo_forbidden_payload_key(key: Any) -> bool:
    name = str(key).lower()
    if name in {
        "token",
        "api_key",
        "apikey",
        "authorization",
        "password",
        "secret",
        "access_token",
        "refresh_token",
        "rtsp_url",
        "service_url",
        "base_url",
        "image",
        "jpeg",
        "jpg",
        "thumbnail",
    }:
        return True
    if "base64" in name or (name.startswith("image") and name.endswith("_data")):
        return True
    # Internal filesystem paths are not needed by the browser (this also
    # covers an event clip path if a service response ever included one).
    return name == "path" or name.endswith("_path")


def _yolo_public_payload(value: Any, depth: int = 0) -> Any:
    """Bound and redact a YOLO service response before returning it to a client."""
    if depth > 8:
        return None
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if len(result) >= 200:
                break
            if _yolo_forbidden_payload_key(key):
                continue
            result[str(key)] = _yolo_public_payload(item, depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_yolo_public_payload(item, depth + 1) for item in list(value)[:200]]
    if isinstance(value, str):
        return _redact_yolo_text(value, limit=8000)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _redact_yolo_text(value, limit=1000)


def _yolo_http_request(
    method: str,
    path: str,
    *,
    headers: dict[str, str],
    body: bytes | None,
    timeout: float,
) -> tuple[int, dict[str, str], bytes]:
    """Perform one internal YOLO HTTP request.

    Kept as a small module-level seam so tests can substitute a fake service
    without opening a socket.  Redirects are never followed by http.client, so
    the internal bearer token cannot be forwarded to a redirected host.
    """
    base = _yolo_service_base()
    if base is None:
        raise YoloProxyError(503, "YOLO service is not configured")
    scheme, host, port, base_path = base
    target = base_path + path
    connection: http.client.HTTPConnection
    if scheme == "https":
        connection = http.client.HTTPSConnection(host, port, timeout=timeout)
    else:
        connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request(method.upper(), target, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read(_YOLO_MAX_RESPONSE_BYTES + 1)
        if len(raw) > _YOLO_MAX_RESPONSE_BYTES:
            raise YoloProxyError(502, "YOLO service response is too large")
        response_headers = {
            str(name).lower(): str(value) for name, value in response.getheaders()
        }
        return int(response.status), response_headers, raw
    except YoloProxyError:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        # Do not include the exception text: it can contain internal host
        # details.  The request never reaches the browser/logs with a token.
        raise YoloProxyError(502, "YOLO service is unreachable") from None
    finally:
        try:
            connection.close()
        except Exception:
            pass


def _yolo_api_call(
    method: str,
    path: str,
    *,
    payload: Any = _YOLO_UNSET,
    raw_body: bytes | None = None,
    content_type: str | None = None,
    timeout: float | None = None,
    accept: str = "application/json",
) -> tuple[int, dict[str, str], bytes]:
    if not _yolo_configured():
        raise YoloProxyError(503, "YOLO service is not configured")
    if payload is not _YOLO_UNSET and raw_body is not None:
        raise ValueError("payload and raw_body are mutually exclusive")
    headers = {
        "Authorization": f"Bearer {settings.yolo_service_token}",
        "Accept": accept,
        "Connection": "close",
    }
    body: bytes | None = raw_body
    if payload is not _YOLO_UNSET:
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif content_type:
        headers["Content-Type"] = content_type
    effective_timeout = (
        float(timeout)
        if timeout is not None
        else float(settings.yolo_service_timeout_seconds)
    )
    try:
        return _yolo_http_request(
            method, path, headers=headers, body=body, timeout=effective_timeout
        )
    except YoloProxyError:
        raise
    except Exception:
        raise YoloProxyError(502, "YOLO service is unreachable") from None


def _yolo_detail_from_response(data: bytes) -> str | None:
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    detail = payload.get("detail")
    if isinstance(detail, str):
        return _redact_yolo_text(detail, limit=500) or None
    return None


def _yolo_raise_for_http_status(status: int, data: bytes) -> None:
    detail = _yolo_detail_from_response(data)
    if status in {401, 403}:
        # Do not turn an internal-token mismatch into a browser 401: that
        # would look like the NAS session expired and could prompt a login loop.
        raise YoloProxyError(
            502, "YOLO service rejected the proxy credentials", status
        )
    if status in {400, 404, 409, 410, 413, 415, 422, 502, 503}:
        if not detail:
            detail = (
                "YOLO service is unavailable"
                if status == 503
                else "YOLO service rejected the request"
            )
        raise YoloProxyError(status, detail, status)
    if status == 429:
        raise YoloProxyError(503, "YOLO service is busy", status)
    if status >= 500:
        raise YoloProxyError(502, "YOLO service error", status)
    raise YoloProxyError(502, detail or "YOLO service rejected the request", status)


def _yolo_json_call(
    method: str,
    path: str,
    *,
    payload: Any = _YOLO_UNSET,
    raw_body: bytes | None = None,
    content_type: str | None = None,
    timeout: float | None = None,
) -> Any:
    status, _headers, data = _yolo_api_call(
        method,
        path,
        payload=payload,
        raw_body=raw_body,
        content_type=content_type,
        timeout=timeout,
    )
    if status != 200:
        if status >= 400:
            _yolo_raise_for_http_status(status, data)
        raise YoloProxyError(502, "YOLO service returned an unexpected response", status)
    if not data:
        return {}
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise YoloProxyError(502, "YOLO service returned invalid JSON", status) from None


def _yolo_audit_detail(payload: Any, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    detail: dict[str, Any] = dict(extra or {})
    if isinstance(payload, dict):
        if isinstance(payload.get("auto_recalibrate"), bool):
            detail["auto_recalibrate"] = payload["auto_recalibrate"]
        for key in ("current", "current_calibration"):
            current = payload.get(key)
            if isinstance(current, dict) and isinstance(current.get("version"), int):
                detail["version"] = current["version"]
        for key in ("pending", "pending_proposal"):
            if key in payload:
                detail["pending"] = payload.get(key) is not None
    return detail


def _yolo_proxy_action(
    request: Request,
    *,
    action: str,
    path: str,
    payload: Any,
    timeout: float | None = None,
    extra: dict[str, Any] | None = None,
) -> Any:
    """POST to YOLO, audit the outcome, and return a sanitized payload."""
    base_extra = dict(extra or {})
    try:
        upstream = _yolo_json_call("POST", path, payload=payload, timeout=timeout)
    except YoloProxyError as exc:
        detail = dict(base_extra)
        detail.update(
            {
                "error": _redact_yolo_text(exc.detail, limit=500),
                "upstream_status": exc.upstream_status,
            }
        )
        _audit(
            request,
            action=action,
            target=_YOLO_AUDIT_TARGET,
            detail=detail,
            success=False,
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    except Exception:
        LOGGER.exception("YOLO proxy action failed action=%s", action)
        detail = dict(base_extra)
        detail["error"] = "internal_error"
        _audit(
            request,
            action=action,
            target=_YOLO_AUDIT_TARGET,
            detail=detail,
            success=False,
        )
        raise HTTPException(
            status_code=502, detail="YOLO service request failed"
        ) from None
    safe = _yolo_public_payload(upstream)
    _audit(
        request,
        action=action,
        target=_YOLO_AUDIT_TARGET,
        detail=_yolo_audit_detail(safe, base_extra),
        success=True,
    )
    return safe


def _yolo_roi(value: Any, name: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise HTTPException(
            status_code=422, detail=f"{name} must be [x0, y0, x1, y1]"
        )
    coordinates: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise HTTPException(
                status_code=422, detail=f"{name} coordinates must be numbers"
            )
        number = float(item)
        if not math.isfinite(number) or number < 0.0 or number > 1.0:
            raise HTTPException(
                status_code=422,
                detail=f"{name} coordinates must be normalized 0..1",
            )
        coordinates.append(number)
    x0, y0, x1, y1 = coordinates
    if x1 <= x0 or y1 <= y0:
        raise HTTPException(
            status_code=422, detail=f"{name} must have x1 > x0 and y1 > y0"
        )
    return coordinates


def _normalize_caption_text(value: str) -> str | None:
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", " ", text)
    text = text.strip()
    if not text:
        return None
    return text[:_YOLO_MAX_CAPTION_CHARS]


def _validated_event_clip_path(row: dict[str, Any]) -> Path:
    """Resolve an event clip from the DB record, confined to EVENT_DIR."""
    if row.get("clip_status") != "ready" or not row.get("clip_path"):
        raise HTTPException(status_code=409, detail="event clip is not ready")
    try:
        event_root = settings.event_dir.resolve()
        path = Path(str(row["clip_path"])).resolve()
        path.relative_to(event_root)
    except (OSError, ValueError):
        raise HTTPException(status_code=409, detail="event clip is not ready") from None
    if not path.is_file():
        raise HTTPException(status_code=409, detail="event clip is not ready")
    return path


def _caption_multipart(
    clip: bytes, start_ms: int | None, end_ms: int | None
) -> tuple[bytes, str]:
    """Build a multipart/form-data body for YOLO /caption/clip."""
    boundary = uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in (("start_ms", start_ms), ("end_ms", end_ms)):
        if value is None:
            continue
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{int(value)}\r\n"
            ).encode("ascii")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="event-clip.mp4"\r\n'
            "Content-Type: video/mp4\r\n\r\n"
        ).encode("ascii")
    )
    chunks.append(clip)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


# ---- helpers ------------------------------------------------------------


def require_api_token(request: Request, authorization: str | None = Header(default=None)) -> None:
    # POST /api/events is authenticated by API_TOKEN, not by a browser
    # session.  The audit actor is therefore api-token/anonymous, never the
    # (possibly present) session user.
    request.state.audit_actor = "anonymous"
    token = settings.api_token
    if not isinstance(token, str):
        # Defense in depth: Settings.api_token is always a str, but a custom
        # caller supplying a number (for example a YAML-parsed value) must not
        # silently turn the numeric token into its scientific-notation str().
        token = "" if token is None else str(token)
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
    event_types: list[str] | None = None
    if row.get("event_types"):
        try:
            parsed_types = json.loads(row["event_types"])
            if isinstance(parsed_types, list) and all(
                isinstance(item, str)
                and item in {"bed_motion", "other_person", "main_person_leave_area"}
                for item in parsed_types
            ):
                event_types = parsed_types
        except Exception:
            event_types = None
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
        "caption_source": row.get("caption_source"),
        "caption_version": int(row.get("caption_version") or 0),
        "event_types": event_types,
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


_MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024


def _decode_thumbnail(encoded: str) -> tuple[bytes, str]:
    text = encoded.strip()
    if text.startswith("data:"):
        _, _, text = text.partition(",")
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="thumbnail is not valid base64") from exc
    if not raw:
        raise HTTPException(status_code=400, detail="thumbnail is empty")
    if len(raw) > _MAX_THUMBNAIL_BYTES:
        raise HTTPException(status_code=413, detail="thumbnail is larger than 2 MB")

    if raw.startswith(b"\xff\xd8"):
        suffix = ".jpg"
    elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
        suffix = ".png"
    elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        suffix = ".webp"
    else:
        suffix = ".jpg"
    return raw, suffix


def _save_thumbnail_bytes(raw: bytes, suffix: str) -> Path:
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


def _save_thumbnail(encoded: str) -> Path:
    raw, suffix = _decode_thumbnail(encoded)
    return _save_thumbnail_bytes(raw, suffix)


def _existing_thumbnail_matches(path_value: Any, raw: bytes) -> bool:
    """Return True when an existing event thumbnail has exactly these bytes.

    Used by the idempotent event ingest path so a device retry does not write
    a duplicate file or replace a thumbnail unnecessarily.  Only paths inside
    EVENT_DIR are considered.
    """
    if not path_value:
        return False
    try:
        event_root = settings.event_dir.resolve()
        candidate = Path(str(path_value)).resolve()
        candidate.relative_to(event_root)
        if not candidate.is_file() or candidate.stat().st_size != len(raw):
            return False
        return candidate.read_bytes() == raw
    except (OSError, ValueError):
        return False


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
    latest_end: int | None = None
    pending_events = 0
    pending_exports = 0
    try:
        # Ping remains a public diagnostic seam used by health tests and
        # operational probes; health_summary then avoids three extra opens.
        database_ok = bool(db.ping())
        if database_ok:
            health = db.health_summary(settings.camera_id)
            pending_events = int(health.get("pending_events") or 0)
            pending_exports = int(health.get("pending_exports") or 0)
            raw_latest = health.get("latest_segment_end")
            latest_end = int(raw_latest) if raw_latest is not None else None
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
            allow_gaps=body.allow_gaps,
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
            "allow_gaps": bool(result.get("allow_gaps")),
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


_YOLO_EVENT_INGEST_LOCKS: dict[str, "_EventIngestLock"] = {}
_YOLO_EVENT_INGEST_LOCKS_GUARD = threading.Lock()
_YOLO_EVENT_INGEST_LOCKS_MAX = 256


class _EventIngestLock:
    """Lock plus a reference count for every holder and waiter.

    The registry must not evict a lock object while any request has taken it
    (even if it has not acquired the lock yet).  ``in_use`` counts both holders
    and waiters, so the last user is the only one that may remove the key.
    """

    __slots__ = ("lock", "in_use")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.in_use = 0


@contextmanager
def _event_ingest_lock(camera_id: str, external_id: str | None):
    """Serialize one ``(camera_id, external_id)`` ingest in this process.

    SQLite serializes the row write, but the NAS also writes the thumbnail file
    and the event.ingest audit row outside that transaction.  The per-key lock
    covers the whole request so two overlapping retries cannot both create a
    thumbnail or both audit.  The registry protects active entries with a
    reference count, so capacity pressure can never split the same key onto
    two lock objects.

    This is process-local; multi-process same-key side effects are a documented
    deployment limitation.
    """
    if not external_id:
        yield
        return
    key = f"{camera_id}\x00{external_id}"
    with _YOLO_EVENT_INGEST_LOCKS_GUARD:
        entry = _YOLO_EVENT_INGEST_LOCKS.get(key)
        if entry is None:
            if len(_YOLO_EVENT_INGEST_LOCKS) >= _YOLO_EVENT_INGEST_LOCKS_MAX:
                # Evict only completely unused entries.  A lock that is held
                # or awaited has in_use > 0 and must never be removed.  Never
                # exceed the configured maximum in normal operation; if all
                # entries are in use, let the registry grow rather than split
                # an active key.
                for stale_key, stale in list(_YOLO_EVENT_INGEST_LOCKS.items()):
                    if stale.in_use == 0:
                        _YOLO_EVENT_INGEST_LOCKS.pop(stale_key, None)
                        if len(_YOLO_EVENT_INGEST_LOCKS) < _YOLO_EVENT_INGEST_LOCKS_MAX:
                            break
            entry = _EventIngestLock()
            _YOLO_EVENT_INGEST_LOCKS[key] = entry
        entry.in_use += 1
    acquired = False
    try:
        entry.lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            entry.lock.release()
        with _YOLO_EVENT_INGEST_LOCKS_GUARD:
            entry.in_use -= 1
            if entry.in_use == 0 and _YOLO_EVENT_INGEST_LOCKS.get(key) is entry:
                _YOLO_EVENT_INGEST_LOCKS.pop(key, None)


@app.post("/api/events", dependencies=[Depends(require_api_token)])
def ingest_event(body: EventIn, request: Request):
    camera_id = _camera_id(body.camera_id)
    start_ms, end_ms = _parse_range(body.start, body.end, settings.max_export_seconds)
    external_id = (body.event_id or body.external_id or "").strip() or None
    provided = set(body.model_fields_set)

    # Serialize the complete ingest side effects for one event key.  The
    # SQLite upsert itself is atomic, but a concurrent duplicate would otherwise
    # also create a second thumbnail file and a second event.ingest audit row
    # before discovering the row already exists.
    with _event_ingest_lock(camera_id, external_id):
        encoded_thumbnail = body.thumbnail_base64 or body.thumbnail
        thumbnail_path: str | None = None
        if encoded_thumbnail:
            try:
                thumbnail_raw, thumbnail_suffix = _decode_thumbnail(encoded_thumbnail)
            except HTTPException as exc:
                if exc.status_code != 413:
                    raise
                # A device-supplied peak frame above the NAS storage limit must
                # not make the whole event fail.  The NAS keeps the event and
                # can extract a smaller thumbnail from recorded media later.
                LOGGER.warning("event thumbnail omitted: larger than 2 MiB")
                thumbnail_raw = None
                thumbnail_suffix = ""
            if thumbnail_raw is not None:
                existing_event = (
                    db.find_event_by_external(camera_id, external_id)
                    if external_id
                    else None
                )
                if existing_event and _existing_thumbnail_matches(
                    existing_event.get("thumbnail_path"), thumbnail_raw
                ):
                    thumbnail_path = str(existing_event["thumbnail_path"])
                else:
                    thumbnail_path = str(
                        _save_thumbnail_bytes(thumbnail_raw, thumbnail_suffix)
                    )

        payload_for_raw = body.model_dump(
            exclude={"thumbnail", "thumbnail_base64"}, exclude_none=True
        )
        raw_json = json.dumps(payload_for_raw, ensure_ascii=False, default=str)[:200000]

        data: dict[str, Any] = {
            "camera_id": camera_id,
            "external_id": external_id,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "source": body.source,
            "caption": body.caption,
            "caption_json": _json_text(body.caption_json),
            "event_types": _json_text(body.event_types),
            "model": body.model,
            "prompt_version": body.prompt_version,
            "person_count": body.person_count,
            "confidence": body.confidence,
            "raw_json": raw_json,
            "thumbnail_path": thumbnail_path,
        }
        # caption / caption_json / model / prompt_version / person_count /
        # confidence / source / event_types are updated independently, and only
        # when the request actually carried that field (an omitted field never
        # clears a stored one).  Caption updates are additionally protected in
        # the DB once a human edit or re-caption has taken ownership.
        optional_provided = {
            name
            for name in provided
            if name
            in {
                "caption",
                "caption_json",
                "event_types",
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
        if result.get("created") or result.get("changed"):
            worker.wake()
        row = result.get("row")
        event_id = str(result.get("id"))
        if result.get("created") or result.get("changed"):
            _audit(
                request,
                action="event.ingest",
                target=event_id,
                # Never log external free text (source/external_id/caption) or
                # the thumbnail payload.  Only internal identifiers and trusted
                # values.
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


# ---- event caption editing / recaption ----------------------------------


@app.post("/api/events/{event_id}/caption")
def update_event_caption(
    event_id: str,
    body: EventCaptionRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    """Edit only the human-visible caption; never touches media/time state."""
    row = db.get_event(event_id)
    if not row:
        _audit(
            request,
            action="event.caption",
            target=event_id,
            detail={"reason": "not_found"},
            success=False,
        )
        raise HTTPException(status_code=404, detail="event not found")

    caption = body.caption
    if caption is not None:
        if len(caption) > _YOLO_MAX_CAPTION_CHARS:
            _audit(
                request,
                action="event.caption",
                target=event_id,
                detail={"reason": "caption_too_long"},
                success=False,
            )
            raise HTTPException(
                status_code=422,
                detail=f"caption must be at most {_YOLO_MAX_CAPTION_CHARS} characters",
            )
        caption = _normalize_caption_text(caption)

    caption_json_changed = "caption_json" in body.model_fields_set
    caption_json_text: str | None = None
    if caption_json_changed:
        caption_json_text = _json_text(body.caption_json)
        if (
            caption_json_text is not None
            and len(caption_json_text.encode("utf-8")) > _YOLO_MAX_CAPTION_JSON_BYTES
        ):
            _audit(
                request,
                action="event.caption",
                target=event_id,
                detail={"reason": "caption_json_too_large"},
                success=False,
            )
            raise HTTPException(
                status_code=422,
                detail=f"caption_json must be at most {_YOLO_MAX_CAPTION_JSON_BYTES} bytes",
            )

    row = db.update_event_caption_manual(
        event_id,
        caption,
        caption_json_text,
        update_caption_json=caption_json_changed,
    )
    if not row:
        _audit(
            request,
            action="event.caption",
            target=event_id,
            detail={"reason": "not_found"},
            success=False,
        )
        raise HTTPException(status_code=404, detail="event not found")
    _audit(
        request,
        action="event.caption",
        target=event_id,
        # Never store caption free text in the audit log.
        detail={
            "caption_length": len(caption) if caption else 0,
            "caption_json_changed": bool(caption_json_changed),
            "caption_version": int(row.get("caption_version") or 0),
        },
    )
    return {"event": _event_payload(row)}


@app.post("/api/events/{event_id}/recaption")
def recaption_event(
    event_id: str,
    request: Request,
    body: EventRecaptionRequest | None = None,
    user: dict[str, Any] = Depends(require_session),
):
    """Re-caption a ready event clip through the internal YOLO service.

    Only the caption (and optional structured caption JSON returned by the
    service) is updated.  Event times, thumbnail, revision and clip state are
    left untouched, and the clip path never reaches the browser or audit log.
    """
    start_ms = body.start_ms if body else None
    end_ms = body.end_ms if body else None

    def fail(status_code: int, message: str, **detail: Any) -> None:
        audit_detail: dict[str, Any] = {
            "start_ms": start_ms,
            "end_ms": end_ms,
            **detail,
        }
        _audit(
            request,
            action="event.recaption",
            target=event_id,
            detail=audit_detail,
            success=False,
        )
        raise HTTPException(status_code=status_code, detail=message)

    row = db.get_event(event_id)
    if not row:
        fail(404, "event not found", reason="not_found")

    if start_ms is not None and start_ms < 0:
        fail(422, "start_ms must be >= 0", reason="invalid_range")
    if end_ms is not None and end_ms < 0:
        fail(422, "end_ms must be >= 0", reason="invalid_range")
    if end_ms is not None and start_ms is None and end_ms <= 0:
        fail(422, "end_ms must be greater than 0", reason="invalid_range")
    if start_ms is not None and end_ms is not None and end_ms <= start_ms:
        fail(422, "end_ms must be after start_ms", reason="invalid_range")
    max_range_ms = settings.max_export_seconds * 1000
    if start_ms is not None and start_ms > max_range_ms:
        fail(
            422,
            f"recaption range exceeds {settings.max_export_seconds} seconds",
            reason="invalid_range",
        )
    if end_ms is not None and end_ms > max_range_ms:
        fail(
            422,
            f"recaption range exceeds {settings.max_export_seconds} seconds",
            reason="invalid_range",
        )

    # Capture the media and description identity before the (possibly slow)
    # YOLO call; the final write is conditional on all of it still matching.
    expected_revision = int(row.get("revision") or 1)
    expected_caption_version = int(row.get("caption_version") or 0)
    expected_clip_path = str(row.get("clip_path") or "")
    expected_clip_start_ms = row.get("clip_start_ms")
    expected_clip_end_ms = row.get("clip_end_ms")

    try:
        clip_path = _validated_event_clip_path(row)
    except HTTPException as exc:
        fail(exc.status_code, str(exc.detail), reason="clip_not_ready")

    try:
        clip_stat = clip_path.stat()
    except OSError:
        fail(409, "event clip is not ready", reason="clip_not_ready")
    clip_size = clip_stat.st_size
    clip_mtime_ns = clip_stat.st_mtime_ns
    if clip_size > _YOLO_MAX_CAPTION_CLIP_BYTES:
        fail(413, "event clip is too large for recaption", reason="clip_too_large")

    try:
        with clip_path.open("rb") as handle:
            clip_bytes = handle.read(_YOLO_MAX_CAPTION_CLIP_BYTES + 1)
    except OSError:
        fail(409, "event clip is not ready", reason="clip_not_ready")
    if len(clip_bytes) > _YOLO_MAX_CAPTION_CLIP_BYTES:
        fail(413, "event clip is too large for recaption", reason="clip_too_large")

    multipart_body, content_type = _caption_multipart(clip_bytes, start_ms, end_ms)
    try:
        payload = _yolo_json_call(
            "POST",
            "/caption/clip",
            raw_body=multipart_body,
            content_type=content_type,
            timeout=settings.yolo_caption_timeout_seconds,
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("caption"), str):
            raise YoloProxyError(502, "YOLO caption response is invalid")
        caption = _normalize_caption_text(payload["caption"])
        if caption is None:
            raise YoloProxyError(502, "YOLO caption response was empty")
        caption_json_supplied = "caption_json" in payload
        caption_json_text: str | None = None
        if caption_json_supplied:
            caption_json_text = _json_text(payload["caption_json"])
            if (
                caption_json_text is not None
                and len(caption_json_text.encode("utf-8"))
                > _YOLO_MAX_CAPTION_JSON_BYTES
            ):
                raise YoloProxyError(502, "YOLO caption response is too large")
        # If the service returns only text, the old structured caption belongs
        # to the old description and is cleared.  This matches the documented
        # /caption/clip response (caption + frames).
        frames_value = payload.get("frames")
        try:
            frames = int(frames_value) if frames_value is not None else 0
        except (TypeError, ValueError):
            frames = 0
    except YoloProxyError as exc:
        fail(
            exc.status_code,
            exc.detail,
            reason="upstream_error",
            upstream_status=exc.upstream_status,
            error=_redact_yolo_text(exc.detail, limit=500),
        )
    except Exception:
        LOGGER.exception("recaption processing failed event=%s", event_id)
        fail(502, "YOLO service request failed", reason="internal_error")

    # The file itself must not have been replaced while the request was in
    # flight, in addition to the DB revision/clip/caption-version checks.
    try:
        current_stat = clip_path.stat()
    except OSError:
        fail(
            409,
            "event clip changed during recaption; refresh and review",
            reason="clip_changed",
        )
    if (
        current_stat.st_size != clip_size
        or current_stat.st_mtime_ns != clip_mtime_ns
    ):
        fail(
            409,
            "event clip changed during recaption; refresh and review",
            reason="clip_changed",
        )

    if not db.update_event_caption_recaption_cas(
        event_id,
        caption,
        caption_json_text,
        expected_revision=expected_revision,
        expected_caption_version=expected_caption_version,
        expected_clip_path=expected_clip_path,
        expected_clip_start_ms=expected_clip_start_ms,
        expected_clip_end_ms=expected_clip_end_ms,
    ):
        fail(
            409,
            "event changed during recaption; refresh and review",
            reason="conflict",
        )
    row = db.get_event(event_id)
    if not row:
        fail(404, "event not found", reason="not_found")
    _audit(
        request,
        action="event.recaption",
        target=event_id,
        detail={
            "start_ms": start_ms,
            "end_ms": end_ms,
            "frames": frames,
            "caption_length": len(caption),
            "caption_json_updated": True,
            "caption_json_supplied": caption_json_supplied,
            "caption_version": int(row.get("caption_version") or 0),
        },
    )
    return {"event": _event_payload(row), "frames": frames}


# ---- YOLO monitor proxy --------------------------------------------------


@app.get("/api/yolo/status", dependencies=[Depends(require_session)])
def yolo_status():
    if not _yolo_configured():
        return {"configured": False, "available": False, "running": False}
    try:
        payload = _yolo_json_call("GET", "/status")
    except YoloProxyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=502, detail="YOLO service returned an invalid status response"
        )
    safe = _yolo_public_payload(payload)
    safe["configured"] = True
    safe.setdefault("available", True)
    # The NAS never rewrites an event camera ID.  Show the YOLO service's
    # event/stream labels next to this deployment's CAMERA_ID so an operator
    # can align them during deployment.
    safe["web_camera_id"] = settings.camera_id
    event_camera_id = safe.get("event_camera_id")
    safe["camera_id_mismatch"] = (
        bool(str(event_camera_id) != settings.camera_id)
        if isinstance(event_camera_id, str) and event_camera_id
        else None
    )
    return safe


_YOLO_FRAME_ID_RE = re.compile(r"^lease:[0-9a-f]{24}:(?:[1-9][0-9]{0,8}|frame:[1-9][0-9]{0,11})$")
_YOLO_LEASE_ID_RE = re.compile(r"^lease:[0-9a-f]{24}:[1-9][0-9]{0,8}$")


def _yolo_frame_id_value(value: Any) -> str | None:
    """Return a safe YOLO lease/frame ID string, or None.

    IDs are opaque strings with a per-process epoch (for example
    ``lease:<epoch>:<seq>``); the NAS never coerces them to numbers.
    """
    if isinstance(value, bool) or not isinstance(value, str):
        return None
    text = value.strip()
    if not text or not text.startswith("lease:"):
        return None
    return text if _YOLO_FRAME_ID_RE.fullmatch(text) else None


def _yolo_preview_success_headers(
    upstream_headers: dict[str, str],
    *,
    include_lease: bool = False,
) -> dict[str, str]:
    response_headers = {
        "Cache-Control": "private, no-store",
        "Pragma": "no-cache",
        "Expires": "0",
        "X-Content-Type-Options": "nosniff",
    }
    raw_frame_id = upstream_headers.get("x-yolo-frame-id")
    frame_id = _yolo_frame_id_value(raw_frame_id)
    if include_lease:
        # Only a per-lease epoch/sequence ID may back a manual calibration;
        # ordinary preview IDs (``...:frame:<n>``) and malformed values are not
        # valid leases.
        if frame_id is None or not _YOLO_LEASE_ID_RE.fullmatch(frame_id):
            raise YoloProxyError(502, "YOLO service returned an invalid frame ID")
    if frame_id is not None:
        # The UI binds a manual ROI save to the exact leased frame it drew.
        # Forward the opaque service-issued string verbatim (never invent or
        # coerce a frame ID on the NAS side).
        response_headers["X-Yolo-Frame-Id"] = frame_id
    if (upstream_headers.get("x-yolo-frame-stale") or "").strip() == "1":
        response_headers["X-Yolo-Frame-Stale"] = "1"
    if include_lease and response_headers.get("X-Yolo-Frame-Stale") == "1":
        # A stale/disconnected current preview can be shown as a snapshot but
        # must never be treated as a valid manual-calibration lease.
        raise HTTPException(
            status_code=409,
            detail="camera frame is stale or disconnected; refresh preview",
        )
    if include_lease and (upstream_headers.get("x-yolo-frame-lease") or "").strip() == "1":
        response_headers["X-Yolo-Frame-Lease"] = "1"
        ttl = (upstream_headers.get("x-yolo-frame-lease-ttl") or "").strip()
        try:
            ttl_value = float(ttl)
        except ValueError:
            ttl_value = -1.0
        if math.isfinite(ttl_value) and 0 < ttl_value <= 3600:
            response_headers["X-Yolo-Frame-Lease-Ttl"] = f"{ttl_value:g}"
    return response_headers


def _yolo_fetch_preview(
    query: dict[str, str]
) -> tuple[bytes, dict[str, str]]:
    """Fetch a JPEG preview and return (jpeg, upstream_headers).

    Only an exact 200 image/jpeg with a JPEG SOI marker is a success.  The
    upstream headers are used only for safe frame/lease metadata.
    """
    path = "/preview" + (f"?{urlencode(query)}" if query else "")
    try:
        status, headers, data = _yolo_api_call(
            "GET",
            path,
            timeout=settings.yolo_preview_timeout_seconds,
            accept="image/jpeg",
        )
    except YoloProxyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    if status != 200:
        if status >= 400:
            try:
                _yolo_raise_for_http_status(status, data)
            except YoloProxyError as exc:
                raise HTTPException(
                    status_code=exc.status_code, detail=exc.detail
                ) from None
        raise HTTPException(
            status_code=502,
            detail="YOLO preview did not return a successful JPEG response",
        )
    content_type = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type != "image/jpeg" or not data.startswith(b"\xff\xd8"):
        raise HTTPException(
            status_code=502, detail="YOLO preview did not return a JPEG image"
        )
    return data, headers


def _yolo_preview_response(
    data: bytes,
    upstream_headers: dict[str, str],
    *,
    include_lease: bool = False,
) -> Response:
    try:
        response_headers = _yolo_preview_success_headers(
            upstream_headers, include_lease=include_lease
        )
    except YoloProxyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    return Response(
        content=data,
        media_type="image/jpeg",
        headers=response_headers,
    )


@app.get("/api/yolo/preview", dependencies=[Depends(require_session)])
def yolo_preview(
    variant: str | None = Query(default=None, pattern=r"^(current|pending|raw)$"),
    proposal_id: str | None = Query(
        default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$"
    ),
):
    query: dict[str, str] = {}
    if variant:
        query["variant"] = variant
    if proposal_id and variant == "pending":
        query["proposal_id"] = proposal_id
    data, headers = _yolo_fetch_preview(query)
    return _yolo_preview_response(data, headers)


@app.post("/api/yolo/preview/lease", dependencies=[Depends(require_session)])
def yolo_preview_lease():
    """Lease the exact current frame the operator will draw on.

    The caller must use the returned X-Yolo-Frame-Id in the subsequent manual
    calibration request.  YOLO TTLs are bounded (default 30 s) and a lease is
    single-use on successful manual apply.
    """
    if not _yolo_configured():
        raise HTTPException(status_code=503, detail="YOLO service is not configured")
    query = {
        "variant": "current",
        "lease_seconds": str(_YOLO_FRAME_LEASE_SECONDS),
    }
    data, headers = _yolo_fetch_preview(query)
    if (headers.get("x-yolo-frame-stale") or "").strip() == "1":
        raise HTTPException(
            status_code=409,
            detail="camera frame is stale or disconnected; refresh preview",
        )
    response = _yolo_preview_response(data, headers, include_lease=True)
    if response.headers.get("X-Yolo-Frame-Lease") != "1" or "X-Yolo-Frame-Id" not in response.headers:
        raise HTTPException(
            status_code=502,
            detail="YOLO service did not create a frame lease",
        )
    return response


@app.post("/api/yolo/calibration/api")
def yolo_calibration_api(
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    return _yolo_proxy_action(
        request,
        action="yolo.calibration.api",
        path="/calibration/propose/api",
        payload={"actor": user["username"]},
    )


@app.post("/api/yolo/calibration/manual")
def yolo_calibration_manual(
    body: YoloManualCalibration,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    try:
        bed_roi = (
            None
            if body.bed_roi is None
            else _yolo_roi(body.bed_roi, "bed_roi")
        )
        person_roi = _yolo_roi(body.person_roi, "person_roi")
        other_roi = (
            None
            if body.other_person_roi is None
            else _yolo_roi(body.other_person_roi, "other_person_roi")
        )
        sofa_roi = (
            None
            if body.sofa_roi is None
            else _yolo_roi(body.sofa_roi, "sofa_roi")
        )
    except HTTPException as exc:
        _audit(
            request,
            action="yolo.calibration.manual",
            target=_YOLO_AUDIT_TARGET,
            detail={"reason": "invalid_roi", "error": _redact_yolo_text(exc.detail)},
            success=False,
        )
        raise
    payload: dict[str, Any] = {
        "bed_roi": bed_roi,
        "person_roi": person_roi,
        "other_person_roi": other_roi,
        "sofa_roi": sofa_roi,
        "actor": user["username"],
        "frame_id": body.frame_id.strip(),
    }
    return _yolo_proxy_action(
        request,
        action="yolo.calibration.manual",
        path="/calibration/manual",
        payload=payload,
    )


@app.post("/api/yolo/calibration/confirm")
def yolo_calibration_confirm(
    body: YoloProposalActionRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    return _yolo_proxy_action(
        request,
        action="yolo.calibration.confirm",
        path="/calibration/confirm",
        payload={
            "proposal_id": body.proposal_id,
            "actor": user["username"],
        },
    )


@app.post("/api/yolo/calibration/reject")
def yolo_calibration_reject(
    body: YoloProposalActionRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    return _yolo_proxy_action(
        request,
        action="yolo.calibration.reject",
        path="/calibration/reject",
        payload={
            "proposal_id": body.proposal_id,
            "actor": user["username"],
        },
    )


@app.post("/api/yolo/auto-recalibrate")
def yolo_auto_recalibrate(
    body: YoloAutoRecalibrateRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    return _yolo_proxy_action(
        request,
        action="yolo.auto_recalibrate",
        path="/auto-recalibrate",
        payload={"enabled": bool(body.enabled)},
        extra={"enabled": bool(body.enabled)},
    )
