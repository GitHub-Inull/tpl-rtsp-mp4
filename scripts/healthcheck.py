#!/usr/bin/env python3
"""Role-aware container health check for the RTSP archive service.

The same image runs three roles selected by ``APP_ROLE``:

``web``
    Web/API/worker container.  Checks ``GET /api/health`` on the local web
    process: HTTP 200 and ``ok=true``.  The backend computes ``ok`` from the
    database, media worker and indexer state; the recorder is reported in
    separate fields and is not part of ``ok``.
``recorder``
    FFmpeg recorder container.  Checks the recorder status file written by the
    recorder process (``$DATA_DIR/status/recorder.json``): fresh heartbeat,
    ``online``, ``recording``, a live FFmpeg child process and a recent
    recording file write.
``all``
    Single-container mode.  The web checks are required *and* the recorder
    status file must be fresh and recording, because both processes run in
    this container.

Exit code 0 means healthy and exit code 1 means unhealthy.  Only the Python
standard library is used: the runtime image has no curl/wget.  The output is a
single short line and never contains RTSP credentials, tokens or the raw
``last_error`` text from the recorder status file.

Environment (all optional, defaults match the Compose files):

``APP_ROLE``                       ``web`` / ``recorder`` / ``all`` (default ``all``)
``DATA_DIR``                       data directory (default ``/data``)
``WEB_PORT``                       local web port (default ``8080``)
``HEALTHCHECK_HOST``               host used for the HTTP check (default ``127.0.0.1``)
``HEALTH_HTTP_TIMEOUT_SECONDS``    HTTP timeout (default ``4``)
``RECORDER_STATUS_MAX_AGE_SECONDS`` max age of ``updated_at_ms`` (default ``15``)
``RECORDER_MAX_WRITE_AGE_SECONDS`` max age of ``last_write_at_ms`` (default ``30``)
``CAMERA_ID``                      optional; when set, the status file camera must match

The recorder rewrites the status file every 2 s.  The 15 s heartbeat limit and
30 s write limit match the thresholds used by ``/api/health`` (backend), so the
web and recorder health checks agree on what "recorder online/recording" means.
Both are still generous enough that a slow NAS write does not flap the health
status, while a stopped recorder or stalled FFmpeg is detected within a few
health-check intervals.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROLES = ("web", "recorder", "all")
DEFAULT_DATA_DIR = "/data"
DEFAULT_WEB_PORT = 8080
DEFAULT_HEALTHCHECK_HOST = "127.0.0.1"
DEFAULT_HTTP_TIMEOUT_SECONDS = 4.0
DEFAULT_STATUS_MAX_AGE_SECONDS = 15.0
DEFAULT_MAX_WRITE_AGE_SECONDS = 30.0
DEFAULT_CAMERA_ID = ""
STATUS_SUBDIR = "status"
STATUS_FILENAME = "recorder.json"
MAX_RESPONSE_BYTES = 65536

# Fields in /api/health that prove the web process, database and background
# workers are actually working.  The agreed contract is "HTTP 200 + ok=true"
# (the backend computes ok from these three fields); the component values are
# still inspected when present so a contradictory payload can never be
# reported healthy.  Pass require_components=True to also require the fields
# to be present (useful for catching a regression to the old {"ok": true} stub).
WEB_COMPONENT_FIELDS = ("database", "worker_healthy", "indexer_healthy")
DIAGNOSTIC_FIELDS = (
    "database",
    "recorder_online",
    "recording",
    "worker_healthy",
    "indexer_healthy",
)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value <= 0 or value != value:
        return default
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _number(value: Any) -> float | None:
    """Return a finite number, rejecting bools and NaN/Infinity."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _short(value: Any) -> str:
    """Render a non-secret health field value compactly for diagnostics."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    return text if len(text) <= 24 else text[:21] + "..."


def _status_path(data_dir: Path) -> Path:
    return Path(data_dir) / STATUS_SUBDIR / STATUS_FILENAME


# ---------------------------------------------------------------------------
# recorder status checks
# ---------------------------------------------------------------------------


def check_recorder_status(
    data_dir: Path | str,
    now_ms: float,
    status_max_age_seconds: float = DEFAULT_STATUS_MAX_AGE_SECONDS,
    max_write_age_seconds: float = DEFAULT_MAX_WRITE_AGE_SECONDS,
    camera_id: str = DEFAULT_CAMERA_ID,
    check_proc: bool | None = None,
    proc_root: Path | str = "/proc",
) -> list[str]:
    """Validate the recorder status file; return a list of problems.

    An empty list means the recorder is healthy.  ``now_ms`` is injected so
    the logic is testable without sleeping.  ``check_proc`` controls whether
    the FFmpeg PID is validated through ``proc_root``; ``None`` means "check
    when proc_root exists", which is the case inside the Linux container image
    but not on Windows development hosts.  ``proc_root`` only exists so tests
    (and non-Linux hosts) can inject a fake process table.
    """
    path = _status_path(Path(data_dir))
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [f"recorder status file missing: {path}"]
    except OSError as exc:
        return [f"recorder status file unreadable: {path} ({exc.__class__.__name__})"]

    try:
        status = json.loads(raw)
    except (ValueError, TypeError):
        return [f"recorder status file is not valid JSON: {path}"]
    if not isinstance(status, dict):
        return [f"recorder status file is not a JSON object: {path}"]

    problems: list[str] = []

    expected_camera = camera_id.strip()
    status_camera = status.get("camera_id")
    if expected_camera and isinstance(status_camera, str) and status_camera.strip():
        if status_camera.strip() != expected_camera:
            problems.append("recorder status belongs to a different CAMERA_ID")

    # Heartbeat: the recorder rewrites the file every 2 s (contract: at least
    # every 5 s).  A stale file means the recorder process is gone or wedged.
    updated = _number(status.get("updated_at_ms"))
    if updated is None:
        problems.append("recorder heartbeat missing (updated_at_ms)")
    else:
        age = (now_ms - updated) / 1000.0
        if age > status_max_age_seconds:
            problems.append(
                f"recorder status stale ({age:.1f}s > {status_max_age_seconds:g}s)"
            )
        elif age < -status_max_age_seconds:
            problems.append(
                f"recorder status timestamp is in the future ({-age:.1f}s ahead)"
            )

    if status.get("online") is not True:
        problems.append("recorder offline (online is not true)")

    recording = status.get("recording")
    if recording is not True:
        problems.append("recorder is not recording (recording is not true)")

    # Recent file write: distinguishes "FFmpeg process exists" from "FFmpeg is
    # actually writing media to disk", which is the failure the audit missed.
    last_write = _number(status.get("last_write_at_ms"))
    if last_write is None:
        problems.append("recording write time missing (last_write_at_ms)")
    elif last_write <= 0:
        problems.append("no recording file written yet (last_write_at_ms=0)")
    else:
        write_age = (now_ms - last_write) / 1000.0
        if write_age > max_write_age_seconds:
            problems.append(
                f"no recent recording writes ({write_age:.1f}s > {max_write_age_seconds:g}s)"
            )
        elif write_age < -status_max_age_seconds:
            problems.append(
                f"recording write timestamp is in the future ({-write_age:.1f}s ahead)"
            )

    # FFmpeg child process.  In the container the recorder and its FFmpeg child
    # share the PID namespace, so /proc is authoritative.  On a development
    # host without /proc the liveness check is skipped and the status file
    # fields above are still enforced.
    pid = _number(status.get("ffmpeg_pid"))
    if pid is None:
        if recording is True:
            problems.append("recorder reports recording but ffmpeg_pid is missing")
    else:
        pid_int = int(pid)
        if pid_int <= 0:
            if recording is True:
                problems.append("recorder reports recording but ffmpeg_pid is not set")
        else:
            if check_proc is None:
                check_proc = Path(proc_root).is_dir()
            if check_proc and not (Path(proc_root) / str(pid_int)).exists():
                problems.append(f"ffmpeg process {pid_int} is not running")

    return problems


# ---------------------------------------------------------------------------
# web /api/health checks
# ---------------------------------------------------------------------------


def _health_url(host: str, port: int) -> str:
    return f"http://{host}:{port}/api/health"


def check_http_health(
    host: str = DEFAULT_HEALTHCHECK_HOST,
    port: int = DEFAULT_WEB_PORT,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    require_components: bool = False,
) -> list[str]:
    """Query ``/api/health`` and validate the monitoring contract fields.

    Per the team's agreed health contract, ``/api/health`` answers HTTP 200
    while the web process is alive and computes ``ok`` from the database,
    worker and indexer state (the recorder is reported separately).  The web
    container is healthy when the endpoint answers 200 with ``ok=true``; any
    explicitly false database/worker/indexer field is also treated as a
    failure so an inconsistent payload cannot be reported as healthy.
    """
    url = _health_url(host, port)
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status_code = int(getattr(response, "status", 200))
            body = response.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as exc:
        return [f"/api/health returned HTTP {exc.code}"]
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return [f"/api/health unreachable ({_short(reason)})"]

    if status_code != 200:
        return [f"/api/health returned HTTP {status_code}"]

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ["/api/health returned invalid JSON"]
    if not isinstance(payload, dict):
        return ["/api/health returned a non-object JSON payload"]

    problems: list[str] = []
    ok_value = payload.get("ok")
    if ok_value is not True:
        failed = [
            f"{name}={_short(payload.get(name))}"
            for name in DIAGNOSTIC_FIELDS
            if name in payload and payload.get(name) is not True
        ]
        detail = f" ({', '.join(failed)})" if failed else ""
        if "ok" not in payload:
            problems.append("/api/health missing 'ok' field")
        else:
            problems.append(f"/api/health reports ok={_short(ok_value)}{detail}")

    if require_components:
        # Kept for callers that explicitly want the component fields to be
        # present; the default follows the team contract (200 + ok), which is
        # what the Docker health check relies on.
        for field in WEB_COMPONENT_FIELDS:
            if field not in payload:
                problems.append(f"/api/health missing field '{field}'")
            elif payload.get(field) is not True:
                problems.append(f"/api/health reports {field}={_short(payload.get(field))}")
    else:
        # Defensive: never report healthy if the payload explicitly says a
        # component is unhealthy, even if a buggy backend still said ok=true.
        for field in WEB_COMPONENT_FIELDS:
            if field in payload and payload.get(field) is not True:
                problems.append(f"/api/health reports {field}={_short(payload.get(field))}")

    return problems


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


def evaluate(
    role: str,
    *,
    data_dir: Path | str = DEFAULT_DATA_DIR,
    host: str = DEFAULT_HEALTHCHECK_HOST,
    port: int = DEFAULT_WEB_PORT,
    http_timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    status_max_age_seconds: float = DEFAULT_STATUS_MAX_AGE_SECONDS,
    max_write_age_seconds: float = DEFAULT_MAX_WRITE_AGE_SECONDS,
    camera_id: str = DEFAULT_CAMERA_ID,
    now_ms: float | None = None,
    check_proc: bool | None = None,
    proc_root: Path | str = "/proc",
) -> list[str]:
    """Run the checks for ``role`` and return a list of problems."""
    now = time.time() * 1000.0 if now_ms is None else float(now_ms)

    if role == "recorder":
        return check_recorder_status(
            data_dir,
            now,
            status_max_age_seconds=status_max_age_seconds,
            max_write_age_seconds=max_write_age_seconds,
            camera_id=camera_id,
            check_proc=check_proc,
            proc_root=proc_root,
        )

    if role == "web":
        return check_http_health(host, port, timeout=http_timeout)

    if role == "all":
        problems = check_http_health(host, port, timeout=http_timeout)
        problems.extend(
            check_recorder_status(
                data_dir,
                now,
                status_max_age_seconds=status_max_age_seconds,
                max_write_age_seconds=max_write_age_seconds,
                camera_id=camera_id,
                check_proc=check_proc,
                proc_root=proc_root,
            )
        )
        return problems

    return [f"unknown APP_ROLE={role!r} (expected web, recorder or all)"]


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Role-aware health check for the RTSP archive container.",
    )
    parser.add_argument(
        "--role",
        choices=ROLES,
        default=None,
        help="override APP_ROLE (default: value of APP_ROLE, else 'all')",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="override DATA_DIR (default: value of DATA_DIR, else /data)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="override WEB_PORT for the HTTP check (default: value of WEB_PORT, else 8080)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="override HEALTH_HTTP_TIMEOUT_SECONDS (default: 4)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    role = (args.role or os.environ.get("APP_ROLE", "all")).strip().lower() or "all"
    data_dir = args.data_dir or os.environ.get("DATA_DIR", DEFAULT_DATA_DIR).strip() or DEFAULT_DATA_DIR
    port = args.port if args.port is not None else _env_int("WEB_PORT", DEFAULT_WEB_PORT)
    host = os.environ.get("HEALTHCHECK_HOST", DEFAULT_HEALTHCHECK_HOST).strip() or DEFAULT_HEALTHCHECK_HOST
    http_timeout = (
        args.timeout
        if args.timeout is not None
        else _env_float("HEALTH_HTTP_TIMEOUT_SECONDS", DEFAULT_HTTP_TIMEOUT_SECONDS)
    )
    status_max_age = _env_float("RECORDER_STATUS_MAX_AGE_SECONDS", DEFAULT_STATUS_MAX_AGE_SECONDS)
    max_write_age = _env_float("RECORDER_MAX_WRITE_AGE_SECONDS", DEFAULT_MAX_WRITE_AGE_SECONDS)
    camera_id = os.environ.get("CAMERA_ID", "").strip()

    try:
        problems = evaluate(
            role,
            data_dir=data_dir,
            host=host,
            port=port,
            http_timeout=http_timeout,
            status_max_age_seconds=status_max_age,
            max_write_age_seconds=max_write_age,
            camera_id=camera_id,
        )
    except Exception as exc:  # noqa: BLE001 - the health check must never crash
        print(f"unhealthy: role={role} check error: {exc.__class__.__name__}: {exc}")
        return 1

    if problems:
        print(f"unhealthy: role={role}; " + "; ".join(problems))
        return 1

    if role == "recorder":
        print(f"ok: role={role} recorder status fresh and recording")
    elif role == "all":
        print(f"ok: role={role} api, database, worker/indexer and recorder healthy")
    else:
        print(f"ok: role={role} api, database and worker/indexer healthy")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
