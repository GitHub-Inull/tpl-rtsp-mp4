"""Minimal OpenAI-compatible vision-chat client with bounded retries.

No third-party HTTP library is required: the default transport uses the
standard library, which keeps the NAS runtime dependencies untouched.  All
errors are deliberately sanitised: they never contain the API key, the
``Authorization`` header, the base64 image or the response body.
"""

from __future__ import annotations

import base64
import http.client
import json
import math
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping

DEFAULT_API_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_API_KEY_ENV = "CAMERA_WATCH_API_KEY"
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_MAX_RESPONSE_BYTES = 1_048_576
DEFAULT_MAX_OUTPUT_TOKENS = 600
DEFAULT_MAX_IMAGE_BYTES = 8 * 1024 * 1024
REASONING_EFFORT_VALUES = frozenset({"none", "low", "medium", "high"})


def _is_positive_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return math.isfinite(number) and number > 0


class VisionApiError(Exception):
    """Base class for all vision API failures (messages are safe to log)."""


class MissingApiKeyError(VisionApiError):
    pass


class ApiConfigError(VisionApiError):
    pass


class ApiTransportError(VisionApiError):
    """Network/DNS/TLS failure before an HTTP response was received."""


class ApiTimeoutError(VisionApiError):
    pass


class ApiInFlightLimitError(VisionApiError):
    """The bounded in-flight transport quota is still held by an old worker."""


class ApiResponseTooLargeError(VisionApiError):
    pass


class ApiProtocolError(VisionApiError):
    """The HTTP call succeeded but the body was not the expected envelope."""


class ApiHttpError(VisionApiError):
    def __init__(self, status: int, *, retryable: bool = False) -> None:
        self.status = int(status)
        self.retryable = bool(retryable)
        super().__init__(f"API returned HTTP {self.status}")


Transport = Callable[[urllib.request.Request, float, int], tuple[int, Mapping[str, str], bytes]]


@dataclass(frozen=True)
class VisionApiConfig:
    """Configuration for one OpenAI-compatible vision chat endpoint."""

    url: str = DEFAULT_API_URL
    model: str = DEFAULT_MODEL
    api_key_env: str = DEFAULT_API_KEY_ENV
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    max_retries: int = DEFAULT_MAX_RETRIES
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES
    max_in_flight_requests: int = 1
    allow_http: bool = False
    reasoning_effort: str | None = None

    @classmethod
    def from_env(cls, **overrides: Any) -> "VisionApiConfig":
        """Build a config from optional environment variables plus overrides."""

        values: dict[str, Any] = {
            "url": os.environ.get("CAMERA_WATCH_API_URL", DEFAULT_API_URL),
            "model": os.environ.get("CAMERA_WATCH_MODEL", DEFAULT_MODEL),
            "api_key_env": os.environ.get(
                "CAMERA_WATCH_API_KEY_ENV", DEFAULT_API_KEY_ENV
            ),
        }
        values.update({key: value for key, value in overrides.items() if value is not None})
        return cls(**values)


def _validate_reasoning_effort(value: Any) -> None:
    if value is not None and (
        not isinstance(value, str) or value not in REASONING_EFFORT_VALUES
    ):
        raise ApiConfigError(
            "API reasoning_effort must be one of none, low, medium, high"
        )


def build_vision_request_body(
    *,
    model: str,
    prompt: str,
    image_jpeg_bytes: bytes,
    max_tokens: int,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Build a standard chat-completions request carrying a data-URL image."""

    _validate_reasoning_effort(reasoning_effort)
    encoded = base64.b64encode(image_jpeg_bytes).decode("ascii")
    body: dict[str, Any] = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
                    },
                ],
            }
        ],
        "max_tokens": int(max_tokens),
        "temperature": 0,
    }
    if reasoning_effort is not None:
        body["reasoning_effort"] = reasoning_effort
    return body


def _extract_message_content(payload: Any, *, max_bytes: int) -> str:
    if not isinstance(payload, Mapping):
        raise ApiProtocolError("API response envelope is not an object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ApiProtocolError("API response has no choices")
    first = choices[0]
    if not isinstance(first, Mapping):
        raise ApiProtocolError("API response choice is not an object")
    message = first.get("message")
    if not isinstance(message, Mapping):
        raise ApiProtocolError("API response has no message")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise ApiProtocolError("API response has no text content")
    if len(content.encode("utf-8")) > max_bytes:
        raise ApiResponseTooLargeError("API message content exceeds the size limit")
    return content


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect instead of forwarding Authorization to a new URL.

    urllib's default handler follows 301/302/303/307/308 and can carry the
    request headers (including ``Authorization``) to another host or downgrade
    HTTPS to HTTP.  This handler converts every redirect into an HTTP error
    before a second request is made.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        del newurl
        raise urllib.error.HTTPError(req.full_url, int(code), msg, headers, fp)


_HTTP_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _set_response_socket_timeout(response: Any, timeout: float) -> bool:
    """Best-effort per-read socket timeout for urllib/http.client responses.

    The watchdog timer is the primary hard stop; this reduces the chance that
    a single trickling read can outlive the remaining budget before the timer
    closes the response.
    """

    candidates = []
    fp = getattr(response, "fp", None)
    if fp is not None:
        candidates.append(fp)
        candidates.append(getattr(fp, "raw", None))
    for candidate in candidates:
        if candidate is None:
            continue
        sock = getattr(candidate, "_sock", None)
        if sock is None and hasattr(candidate, "raw"):
            sock = getattr(getattr(candidate, "raw", None), "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            try:
                sock.settimeout(max(0.001, float(timeout)))
                return True
            except (OSError, ValueError):
                continue
    return False


def _urlopen_transport(
    request: urllib.request.Request, timeout: float, max_bytes: int
) -> tuple[int, Mapping[str, str], bytes]:
    """Default transport: no redirects, hard deadline, bounded read.

    A watchdog timer closes the response (and therefore the underlying
    socket) at the deadline even if it is blocked in connect, header or body
    I/O.  The read loop also checks the deadline before and after every chunk,
    so a slow/segmented response cannot keep reading past the budget.
    """

    budget = max(0.001, float(timeout))
    deadline = time.monotonic() + budget
    holder: dict[str, Any] = {"response": None, "expired": False}

    def expire() -> None:
        holder["expired"] = True
        response_obj = holder.get("response")
        if response_obj is not None:
            try:
                response_obj.close()
            except Exception:  # pragma: no cover - best effort cancellation
                pass

    timer = threading.Timer(budget, expire)
    timer.daemon = True
    timer.start()
    try:
        try:
            response = _HTTP_OPENER.open(request, timeout=budget)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            # Do not read or echo the error body; it is not needed and may
            # contain unexpected remote content.
            try:
                exc.close()
            except Exception:  # pragma: no cover - best effort
                pass
            return status, {}, b""
        except (socket.timeout, TimeoutError) as exc:
            raise ApiTimeoutError("API request timed out") from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise ApiTimeoutError("API request timed out") from exc
            raise ApiTransportError("API network request failed") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise ApiTransportError("API network request failed") from exc
        if response is None:
            raise ApiTransportError("API network request returned no response")
        holder["response"] = response
        if holder["expired"] or time.monotonic() >= deadline:
            try:
                response.close()
            except Exception:
                pass
            raise ApiTimeoutError("API request exceeded the hard end-to-end timeout")
        try:
            with response:
                raw_headers = getattr(response, "headers", None) or {}
                headers = {str(k): str(v) for k, v in raw_headers.items()}
                declared = 0
                for key, value in headers.items():
                    if key.lower() == "content-length":
                        try:
                            declared = int(value)
                        except (TypeError, ValueError):
                            declared = 0
                        break
                if declared > max_bytes:
                    raise ApiResponseTooLargeError(
                        "API response exceeds the size limit"
                    )
                chunks: list[bytes] = []
                total = 0
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or holder["expired"]:
                        raise ApiTimeoutError(
                            "API request exceeded the hard end-to-end timeout"
                        )
                    _set_response_socket_timeout(response, remaining)
                    try:
                        chunk = response.read(65536)
                    except (socket.timeout, TimeoutError) as exc:
                        if holder["expired"] or time.monotonic() >= deadline:
                            raise ApiTimeoutError(
                                "API request exceeded the hard end-to-end timeout"
                            ) from exc
                        raise ApiTimeoutError("API response read timed out") from exc
                    except (
                        OSError,
                        http.client.HTTPException,
                        ValueError,
                        AttributeError,
                    ) as exc:
                        if holder["expired"] or time.monotonic() >= deadline:
                            raise ApiTimeoutError(
                                "API request exceeded the hard end-to-end timeout"
                            ) from exc
                        raise ApiTransportError("API response read failed") from exc
                    if holder["expired"] or time.monotonic() > deadline:
                        raise ApiTimeoutError(
                            "API request exceeded the hard end-to-end timeout"
                        )
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ApiResponseTooLargeError(
                            "API response exceeds the size limit"
                        )
                    chunks.append(chunk)
                return (
                    int(getattr(response, "status", 200)),
                    headers,
                    b"".join(chunks),
                )
        except (socket.timeout, TimeoutError) as exc:
            raise ApiTimeoutError("API response read timed out") from exc
        except (
            OSError,
            http.client.HTTPException,
            ValueError,
            AttributeError,
        ) as exc:
            raise ApiTransportError("API response read failed") from exc
    finally:
        timer.cancel()


class VisionApiClient:
    """Call a vision chat endpoint with a JSON-only calibration prompt."""

    def __init__(
        self,
        config: VisionApiConfig | None = None,
        *,
        transport: Transport | None = None,
        sleep: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.config = config or VisionApiConfig()
        self._validate_config(self.config)
        self._transport = transport or _urlopen_transport
        self._sleep = sleep or time.sleep
        self._monotonic = monotonic or time.monotonic
        self._in_flight = threading.BoundedSemaphore(
            self.config.max_in_flight_requests
        )
        self._inflight_lock = threading.Lock()
        self._active_in_flight = 0

    @property
    def active_in_flight(self) -> int:
        """Number of transport workers whose quota has not been released."""

        with self._inflight_lock:
            return self._active_in_flight

    @staticmethod
    def _validate_config(config: VisionApiConfig) -> None:
        if not isinstance(config.url, str) or not config.url.strip():
            raise ApiConfigError("API URL must be a non-empty string")
        try:
            parsed = urllib.parse.urlsplit(config.url)
        except ValueError:
            raise ApiConfigError("API URL is not valid") from None
        if any(ord(char) < 32 or char.isspace() for char in config.url):
            raise ApiConfigError("API URL contains whitespace or control characters")
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ApiConfigError("API URL must be an absolute http(s) URL without credentials")
        try:
            port = parsed.port
        except ValueError:
            raise ApiConfigError("API URL has an invalid port") from None
        if port is not None and not (1 <= port <= 65535):
            raise ApiConfigError("API URL has an invalid port")
        if parsed.scheme == "http" and not config.allow_http:
            raise ApiConfigError(
                "API URL must use HTTPS (pass allow_http=True to override explicitly)"
            )
        if not isinstance(config.model, str) or not config.model.strip():
            raise ApiConfigError("API model must be a non-empty string")
        if (
            not isinstance(config.api_key_env, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", config.api_key_env)
        ):
            raise ApiConfigError(
                "API key environment variable name must be a valid identifier"
            )
        _validate_reasoning_effort(config.reasoning_effort)
        if not _is_positive_finite_number(config.timeout):
            raise ApiConfigError("API timeout must be a finite positive number")
        if (
            isinstance(config.max_retries, bool)
            or not isinstance(config.max_retries, int)
            or config.max_retries < 0
        ):
            raise ApiConfigError("API max_retries must be a non-negative integer")
        if not _is_positive_finite_number(
            config.max_response_bytes
        ) or not _is_positive_finite_number(config.max_output_tokens):
            raise ApiConfigError("API response/token limits must be positive")
        if not _is_positive_finite_number(config.max_image_bytes):
            raise ApiConfigError("API image size limit must be positive")
        if (
            isinstance(config.max_in_flight_requests, bool)
            or not isinstance(config.max_in_flight_requests, int)
            or config.max_in_flight_requests < 1
            or config.max_in_flight_requests > 16
        ):
            raise ApiConfigError(
                "API max_in_flight_requests must be an integer within [1, 16]"
            )

    def _call_transport_hard(
        self,
        request: urllib.request.Request,
        timeout: float,
        max_bytes: int,
    ) -> tuple[int, Mapping[str, str], bytes]:
        """Run one transport attempt with a hard end-to-end wait.

        The worker is a daemon so an unresponsive fake/third-party transport
        can never block the real-time loop past its deadline.  The default
        transport additionally closes its response/socket via its own
        watchdog and per-chunk deadline checks.
        """

        box: dict[str, Any] = {}
        if not self._in_flight.acquire(blocking=False):
            # Never create another worker while an old one is still alive.
            # This is a fast, explicit failure; the caller (calibration loop)
            # turns VisionApiError into pending rather than retrying in a
            # storm.
            raise ApiInFlightLimitError(
                "API in-flight request limit reached; previous request is still running"
            )
        with self._inflight_lock:
            self._active_in_flight += 1

        def run() -> None:
            try:
                box["value"] = self._transport(request, timeout, max_bytes)
            except BaseException as exc:  # propagate to the caller below
                box["error"] = exc
            finally:
                with self._inflight_lock:
                    self._active_in_flight -= 1
                self._in_flight.release()

        worker = None
        try:
            worker = threading.Thread(
                target=run, name="camera-watch-api", daemon=True
            )
            worker.start()
        except BaseException as exc:
            with self._inflight_lock:
                self._active_in_flight -= 1
            self._in_flight.release()
            raise ApiTransportError("API worker could not be started") from exc
        worker.join(max(0.001, float(timeout)))
        if worker.is_alive():
            raise ApiTimeoutError("API request exceeded the hard end-to-end timeout")
        if "error" in box:
            raise box["error"]
        return box["value"]

    def _api_key(self) -> str:
        value = os.environ.get(self.config.api_key_env, "")
        value = value.strip()
        if not value:
            raise MissingApiKeyError("API key environment variable is not set")
        return value

    def chat(self, prompt: str, image_jpeg_bytes: bytes) -> str:
        """Send one image/prompt pair and return the assistant text content.

        Retries are limited to timeouts, transport failures, HTTP 408/429 and
        HTTP 5xx; total attempts are ``1 + max_retries``.
        """

        if not isinstance(prompt, str) or not prompt.strip():
            raise ApiConfigError("prompt must be a non-empty string")
        if not isinstance(image_jpeg_bytes, (bytes, bytearray)) or not image_jpeg_bytes:
            raise ApiConfigError("image bytes must be non-empty")
        if len(image_jpeg_bytes) > self.config.max_image_bytes:
            raise ApiConfigError("image exceeds the configured size limit")
        api_key = self._api_key()
        body = build_vision_request_body(
            model=self.config.model,
            prompt=prompt,
            image_jpeg_bytes=bytes(image_jpeg_bytes),
            max_tokens=self.config.max_output_tokens,
            reasoning_effort=self.config.reasoning_effort,
        )
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.config.url,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
        )
        attempts = self.config.max_retries + 1
        last_error: VisionApiError | None = None
        deadline = self._monotonic() + float(self.config.timeout)
        for attempt in range(attempts):
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                raise ApiTimeoutError("API request exceeded the total timeout")
            try:
                status, _headers, response_body = self._call_transport_hard(
                    request, float(remaining), int(self.config.max_response_bytes)
                )
                if self._monotonic() > deadline:
                    raise ApiTimeoutError("API request exceeded the total timeout")
                if len(response_body) > self.config.max_response_bytes:
                    raise ApiResponseTooLargeError(
                        "API response exceeds the size limit"
                    )
                if status < 200 or status >= 300:
                    raise ApiHttpError(
                        status,
                        retryable=status in {408, 429} or 500 <= status < 600,
                    )
                try:
                    decoded = response_body.decode("utf-8")
                    envelope = json.loads(decoded)
                except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                    raise ApiProtocolError("API response was not valid JSON") from exc
                return _extract_message_content(
                    envelope, max_bytes=self.config.max_response_bytes
                )
            except VisionApiError as exc:
                last_error = exc
                retryable = isinstance(exc, (ApiTimeoutError, ApiTransportError)) or (
                    isinstance(exc, ApiHttpError) and exc.retryable
                )
                if not retryable or attempt >= attempts - 1:
                    raise
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    raise ApiTimeoutError(
                        "API request exceeded the total timeout"
                    ) from exc
                delay = min(8.0, 0.5 * (2**attempt), max(0.0, remaining - 0.001))
                if delay > 0:
                    self._sleep(delay)
        if last_error is not None:  # pragma: no cover - loop always raises or returns
            raise last_error
        raise ApiTransportError("API request failed")  # pragma: no cover


__all__ = [
    "ApiConfigError",
    "ApiHttpError",
    "ApiInFlightLimitError",
    "ApiProtocolError",
    "ApiResponseTooLargeError",
    "ApiTimeoutError",
    "ApiTransportError",
    "DEFAULT_API_KEY_ENV",
    "DEFAULT_API_URL",
    "DEFAULT_MAX_OUTPUT_TOKENS",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_MODEL",
    "DEFAULT_TIMEOUT_SECONDS",
    "MissingApiKeyError",
    "VisionApiClient",
    "VisionApiConfig",
    "VisionApiError",
    "build_vision_request_body",
]
