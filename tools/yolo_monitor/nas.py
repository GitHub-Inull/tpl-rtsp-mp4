"""Authenticated NAS ``/api/events`` client with bounded retries.

The client reuses the audited hard-deadline, no-redirect HTTP transport from
``tools.camera_watch.api_client``.  Tokens and event payloads (which include a
thumbnail) are never logged or included in errors.
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping

from tools.camera_watch.api_client import (
    ApiTimeoutError,
    ApiTransportError,
    _urlopen_transport,
)

from .config import ServiceSettings

LOGGER = logging.getLogger("yolo_monitor.nas")


def validate_base_url(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("NAS API URL must be a non-empty string")
    url = value.strip()
    if any(ord(char) < 32 or char.isspace() for char in url):
        raise ValueError("NAS API URL contains whitespace or control characters")
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError as exc:
        raise ValueError("NAS API URL is invalid") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("NAS API URL must be a clean http(s) base URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("NAS API URL has an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("NAS API URL has an invalid port")
    return url.rstrip("/")


class NasEventClient:
    """POST one finalised event payload to ``{base}/api/events``."""

    def __init__(
        self,
        api_url: str,
        api_token: str,
        *,
        timeout: float = 10.0,
        max_retries: int = 2,
        max_response_bytes: int = 65536,
        transport: Callable[..., tuple[int, Mapping[str, str], bytes]] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if not isinstance(api_token, str) or not api_token.strip():
            raise ValueError("NAS API token must be a non-empty string")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("NAS timeout must be positive")
        if (
            isinstance(max_retries, bool)
            or not isinstance(max_retries, int)
            or not (0 <= max_retries <= 10)
        ):
            raise ValueError("NAS max_retries must be an integer within [0, 10]")
        if (
            isinstance(max_response_bytes, bool)
            or not isinstance(max_response_bytes, int)
            or max_response_bytes < 1
        ):
            raise ValueError("NAS max_response_bytes must be positive")
        base = validate_base_url(api_url)
        self.endpoint = base + "/api/events"
        self._token = api_token.strip()
        self.timeout = float(timeout)
        self.max_retries = max_retries
        self.max_response_bytes = max_response_bytes
        self._transport = transport or _urlopen_transport
        self._sleep = sleep or time.sleep
        # Bounded retry observability for the event worker/status endpoint.
        self.attempts = 0
        self.retries = 0

    def __repr__(self) -> str:  # never include the token
        return "NasEventClient(endpoint_configured=True)"

    @classmethod
    def from_settings(
        cls,
        settings: ServiceSettings,
        environ: Mapping[str, str] | None = None,
        *,
        transport: Callable[..., tuple[int, Mapping[str, str], bytes]] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> "NasEventClient | None":
        env = os.environ if environ is None else environ
        url = str(env.get(settings.nas.api_url_env, "") or "").strip()
        token = str(env.get(settings.nas.api_token_env, "") or "").strip()
        if not url or not token:
            return None
        try:
            return cls(
                url,
                token,
                timeout=settings.nas.timeout,
                max_retries=settings.nas.max_retries,
                max_response_bytes=settings.nas.max_response_bytes,
                transport=transport,
                sleep=sleep,
            )
        except ValueError:
            LOGGER.warning("NAS event posting is disabled: invalid NAS configuration")
            return None

    def post_event(self, payload: Mapping[str, Any]) -> bool:
        """Post once with bounded retries.  Never raises; returns success."""

        try:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
        except (TypeError, ValueError):
            LOGGER.warning("NAS event post skipped: payload could not be serialized")
            return False
        request = urllib.request.Request(
            self.endpoint,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Authorization": f"Bearer {self._token}",
            },
        )
        attempts = self.max_retries + 1
        for attempt in range(attempts):
            self.attempts += 1
            try:
                status, _headers, response_body = self._transport(
                    request, self.timeout, self.max_response_bytes
                )
            except (ApiTimeoutError, ApiTransportError, TimeoutError, OSError):
                if attempt < attempts - 1:
                    self.retries += 1
                    self._sleep(min(8.0, 0.5 * (2**attempt)))
                    continue
                LOGGER.warning("NAS event post failed after retries (transport error)")
                return False
            except Exception as exc:
                LOGGER.warning(
                    "NAS event post failed (%s)", type(exc).__name__
                )
                return False
            try:
                status_int = int(status)
            except (TypeError, ValueError):
                return False
            if 200 <= status_int < 300:
                return True
            retryable = status_int in {408, 429} or 500 <= status_int < 600
            if retryable and attempt < attempts - 1:
                self.retries += 1
                self._sleep(min(8.0, 0.5 * (2**attempt)))
                continue
            LOGGER.warning("NAS event post rejected (HTTP %s)", status_int)
            return False
        return False


__all__ = ["NasEventClient", "validate_base_url"]
