"""Internal FastAPI application for the YOLO monitoring service.

All endpoints require ``Authorization: Bearer <YOLO_SERVICE_TOKEN>``.  The
token is read from the environment; if it is missing the service refuses to
start and existing app instances reject requests with 503.  Error responses
are static safe strings (never echo request bodies, tokens or image data).
"""

from __future__ import annotations

import argparse
import hmac
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from email import policy as email_policy
from email.parser import BytesParser
from typing import Any

from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, StrictBool
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import ConfigError, ServiceSettings, load_config, service_token
from .errors import (
    PayloadTooLargeError,
    ServiceError,
    UnavailableError,
    UnsupportedMediaTypeError,
    ValidationError,
)
from .service import MonitorService, build_default_service

LOGGER = logging.getLogger("yolo_monitor.app")
INT_FIELD_PATTERN = re.compile(r"^[0-9]{1,9}$")


class ActorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor: str | None = None


class ManualCalibrationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # At least one of bed_roi / sofa_roi is required; the area the main person
    # lies in is the effective one (effective_area may name it explicitly).
    bed_roi: Any = None
    person_roi: Any
    other_person_roi: Any = None
    sofa_roi: Any = None
    effective_area: str | None = None
    actor: str | None = None
    frame_id: str


class ProposalActionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal_id: str
    actor: str | None = None


class AutoRecalibrateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


def _auth_error() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="unauthorized",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _require_auth(
    request: Request,
    authorization: str | None = Header(default=None),
) -> None:
    settings: ServiceSettings = request.app.state.settings
    expected = service_token(settings)
    if not expected:
        raise HTTPException(status_code=503, detail="service token is not configured")
    if not isinstance(authorization, str) or not authorization.lower().startswith("bearer "):
        raise _auth_error()
    supplied = authorization[7:].strip()
    if not supplied or not hmac.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8")
    ):
        raise _auth_error()


async def _read_limited_body(request: Request, limit: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > limit:
                raise PayloadTooLargeError("request is too large")
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise PayloadTooLargeError("request is too large")
        if chunk:
            chunks.append(chunk)
    return b"".join(chunks)


def _parse_optional_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not INT_FIELD_PATTERN.fullmatch(text):
        raise ValidationError(f"{name} must be a non-negative integer")
    return int(text)


def _parse_clip_multipart(content_type: str, raw: bytes) -> tuple[bytes, str | None, str | None]:
    try:
        header = (
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n"
        ).encode("latin-1")
    except UnicodeEncodeError:
        raise ValidationError("invalid multipart request") from None
    try:
        message = BytesParser(policy=email_policy.default).parsebytes(header + raw)
    except Exception:
        raise ValidationError("invalid multipart request") from None
    if not message.is_multipart():
        raise ValidationError("invalid multipart request")
    file_bytes: bytes | None = None
    start_raw: str | None = None
    end_raw: str | None = None
    try:
        for part in message.iter_parts():
            if part.get_content_maintype() == "multipart":
                continue
            name = part.get_param("name", header="content-disposition")
            if not isinstance(name, str):
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            if name == "file":
                if file_bytes is None:
                    file_bytes = payload
            elif name == "start_ms":
                start_raw = payload.decode("utf-8", "replace")[:64].strip()
            elif name == "end_ms":
                end_raw = payload.decode("utf-8", "replace")[:64].strip()
    except Exception:
        raise ValidationError("invalid multipart request") from None
    if not file_bytes:
        raise ValidationError("clip file is required")
    return file_bytes, start_raw, end_raw


def _build_router() -> APIRouter:
    router = APIRouter(dependencies=[Depends(_require_auth)])

    @router.get("/health")
    def health(request: Request) -> dict[str, Any]:
        return request.app.state.service.get_health()

    @router.get("/status")
    def status(request: Request) -> dict[str, Any]:
        return request.app.state.service.get_status()

    @router.get("/preview")
    def preview(
        request: Request,
        variant: str = "current",
        proposal_id: str | None = None,
        lease_seconds: float | None = None,
    ) -> Response:
        jpeg, frame_id, lease_ttl, stale = request.app.state.service.get_preview_with_lease(
            variant, proposal_id, lease_seconds
        )
        headers = {
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
        }
        if frame_id is not None:
            headers["X-Yolo-Frame-Id"] = str(frame_id)
        if lease_ttl is not None:
            headers["X-Yolo-Frame-Lease"] = "1"
            headers["X-Yolo-Frame-Lease-Ttl"] = f"{lease_ttl:g}"
        if stale:
            headers["X-Yolo-Frame-Stale"] = "1"
        return Response(content=jpeg, media_type="image/jpeg", headers=headers)

    @router.get("/calibration")
    def calibration(request: Request) -> dict[str, Any]:
        return request.app.state.service.get_calibration()

    @router.post("/calibration/propose/api")
    def propose_api(
        request: Request, body: ActorBody | None = Body(default=None)
    ) -> dict[str, Any]:
        actor = body.actor if body is not None else None
        return request.app.state.service.propose_api(actor)

    @router.post("/calibration/manual")
    def calibration_manual(
        request: Request, body: ManualCalibrationBody
    ) -> dict[str, Any]:
        return request.app.state.service.apply_manual(
            body.bed_roi,
            body.person_roi,
            body.other_person_roi,
            sofa_roi=body.sofa_roi,
            effective_area=body.effective_area,
            actor=body.actor,
            frame_id=body.frame_id,
        )

    @router.post("/calibration/confirm")
    def calibration_confirm(
        request: Request, body: ProposalActionBody
    ) -> dict[str, Any]:
        return request.app.state.service.confirm(body.actor, body.proposal_id)

    @router.post("/calibration/reject")
    def calibration_reject(
        request: Request, body: ProposalActionBody
    ) -> dict[str, Any]:
        return request.app.state.service.reject(body.proposal_id)

    @router.post("/auto-recalibrate")
    def auto_recalibrate(
        request: Request, body: AutoRecalibrateBody
    ) -> dict[str, Any]:
        return request.app.state.service.set_auto_recalibrate(body.enabled)

    @router.post("/caption/clip")
    async def caption_clip(request: Request) -> dict[str, Any]:
        service: MonitorService = request.app.state.service
        settings: ServiceSettings = request.app.state.settings
        if not service.caption_configured:
            raise UnavailableError("caption API is not configured")
        content_type = request.headers.get("content-type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "multipart/form-data":
            raise UnsupportedMediaTypeError("multipart form data is required")
        limit = int(settings.vision.max_clip_bytes) + 1_048_576
        raw = await _read_limited_body(request, limit)
        file_bytes, start_raw, end_raw = _parse_clip_multipart(content_type, raw)
        start_ms = _parse_optional_int(start_raw, "start_ms")
        end_ms = _parse_optional_int(end_raw, "end_ms")
        if start_ms is not None and end_ms is not None and end_ms <= start_ms:
            raise ValidationError("end_ms must be greater than start_ms")
        return await run_in_threadpool(
            service.caption_clip, file_bytes, start_ms, end_ms
        )

    return router


def create_app(settings: ServiceSettings, service: MonitorService, *, require_token: bool = True) -> FastAPI:
    if require_token and not service_token(settings):
        raise ConfigError("YOLO_SERVICE_TOKEN is not configured")

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        del application
        if getattr(service, "auto_start", False):
            service.start()
        try:
            yield
        finally:
            if getattr(service, "auto_start", False):
                service.stop()

    app = FastAPI(
        title="yolo-monitor",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.service = service

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        del request, exc
        return JSONResponse(status_code=422, content={"detail": "invalid request"})

    @app.exception_handler(ServiceError)
    async def _service_handler(request: Request, exc: ServiceError) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=int(exc.status_code), content={"detail": str(exc)}
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        del request
        detail = exc.detail if isinstance(exc.detail, str) else "error"
        return JSONResponse(
            status_code=int(exc.status_code),
            content={"detail": detail},
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        del request
        LOGGER.warning("unhandled request error (%s)", type(exc).__name__)
        return JSONResponse(status_code=500, content={"detail": "internal service error"})

    app.include_router(_build_router())
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.yolo_monitor.app",
        description="Run the internal YOLO camera monitoring service.",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("YOLO_MONITOR_CONFIG"),
        help="path to the YOLO monitor YAML configuration",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("YOLO_MONITOR_HOST", "127.0.0.1"),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("YOLO_MONITOR_PORT", "8000")),
    )
    args = parser.parse_args(argv)
    if not args.config:
        print(
            "error: --config or YOLO_MONITOR_CONFIG is required",
            file=sys.stderr,
        )
        return 2
    try:
        settings = load_config(args.config)
        if not service_token(settings):
            print(
                "error: YOLO_SERVICE_TOKEN is not configured",
                file=sys.stderr,
            )
            return 2
        service = build_default_service(settings, auto_start=True)
        app = create_app(settings, service)
    except (ConfigError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    import uvicorn

    # Access logs disabled: request targets (including query strings) are not
    # written; application errors are already reduced to safe static details.
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="warning",
        access_log=False,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())
