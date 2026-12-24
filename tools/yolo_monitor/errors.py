"""Safe error types shared by the YOLO monitoring service."""

from __future__ import annotations


class ServiceError(Exception):
    """Base class for errors whose message is safe to return to a client."""

    status_code = 500
    default_message = "internal service error"

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.default_message)


class ValidationError(ServiceError):
    status_code = 422
    default_message = "invalid request"


class BadRequestError(ServiceError):
    status_code = 400
    default_message = "invalid request"


class ConflictError(ServiceError):
    status_code = 409
    default_message = "conflict"


class GoneError(ServiceError):
    status_code = 410
    default_message = "resource is no longer available"


class UnsupportedMediaTypeError(ServiceError):
    status_code = 415
    default_message = "unsupported media type"


class PayloadTooLargeError(ServiceError):
    status_code = 413
    default_message = "request is too large"


class UpstreamError(ServiceError):
    status_code = 502
    default_message = "upstream service error"


class UnavailableError(ServiceError):
    status_code = 503
    default_message = "service is unavailable"


class StorageError(ServiceError):
    status_code = 500
    default_message = "storage error"


class ConfigError(ValueError):
    """Invalid YOLO monitor configuration (message never contains secrets)."""


__all__ = [
    "BadRequestError",
    "ConfigError",
    "ConflictError",
    "GoneError",
    "PayloadTooLargeError",
    "ServiceError",
    "StorageError",
    "UnavailableError",
    "UnsupportedMediaTypeError",
    "UpstreamError",
    "ValidationError",
]
