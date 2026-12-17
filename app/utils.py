from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_TS_YMD_HMS = re.compile(r"(?<!\d)(\d{8})[_-](\d{6})(?!\d)")
_TS_COMPACT = re.compile(r"(?<!\d)(\d{8}T\d{6})(?:Z)?(?!\d)")
_TS_DASHED = re.compile(r"(?P<date>\d{4}-\d{2}-\d{2})[T_](?P<time>\d{2}[-:]?\d{2}[-:]?\d{2})")
_TS_EPOCH_MS = re.compile(r"(?<!\d)(\d{13})(?!\d)")


def now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def parse_time_value(value: Any) -> int:
    """Parse an epoch-millisecond number or an ISO-8601 string into UTC ms."""
    if isinstance(value, bool):
        raise ValueError("boolean is not a valid time")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        raise ValueError("empty time")
    if text.isdigit() and len(text) == 13:
        return int(text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _read_sidecar_start_ms(path: Path) -> int | None:
    candidates = [
        Path(str(path) + ".json"),
        path.with_suffix(".json"),
        path.with_suffix(".meta.json"),
    ]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        for key in ("start_ms", "startTimeMs", "start_utc", "start", "startedAt"):
            if key not in data:
                continue
            try:
                return parse_time_value(data[key])
            except Exception:
                continue
    return None


def _parse_filename_time_ms(name: str) -> int | None:
    match = _TS_COMPACT.search(name)
    if match:
        try:
            dt = datetime.strptime(match.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            pass

    match = _TS_YMD_HMS.search(name)
    if match:
        try:
            dt = datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            pass

    match = _TS_DASHED.search(name)
    if match:
        date_part = match.group("date")
        time_part = re.sub(r"[^0-9]", "", match.group("time"))
        if len(time_part) == 6:
            try:
                dt = datetime.strptime(date_part + time_part, "%Y-%m-%d%H%M%S").replace(tzinfo=timezone.utc)
                return int(dt.timestamp() * 1000)
            except ValueError:
                pass

    match = _TS_EPOCH_MS.search(name)
    if match:
        return int(match.group(1))

    return None


def resolve_segment_start_ms(path: Path, duration_ms: int | None = None) -> int:
    """Resolve a segment start time.

    Priority:
      1. explicit sidecar metadata;
      2. for freshly recorded files (mtime very close to name+duration),
         mtime minus duration, which avoids the one-second truncation in
         strftime file names;
      3. a timestamp embedded in the file name;
      4. file mtime minus duration as a last-resort fallback.
    """
    sidecar = _read_sidecar_start_ms(path)
    if sidecar is not None:
        return sidecar

    from_name = _parse_filename_time_ms(path.name)
    mtime_ms = int(path.stat().st_mtime * 1000)

    if duration_ms is not None:
        start_from_mtime = mtime_ms - max(0, duration_ms)
        if from_name is not None:
            # A filename timestamp is normally the segment start truncated to
            # one second. When the file was just closed by the recorder, the
            # close time minus duration is more accurate. Files copied/imported
            # later have a much newer mtime and keep their filename time.
            if abs(mtime_ms - (from_name + max(0, duration_ms))) <= 15_000:
                return start_from_mtime
            return from_name
        return start_from_mtime

    if from_name is not None:
        return from_name

    raise ValueError(f"cannot determine start time for {path}")


def redact_rtsp_url(url: str) -> str:
    return re.sub(r"(rtsp://[^:/@\s]+:)[^@\s]+@", r"\1***@", url)


def ffconcat_quote(path: Path | str) -> str:
    text = str(path).replace("\\", "/")
    text = text.replace("'", "'\\''")
    return f"'{text}'"


def ffconcat_text(paths: list[Path | str]) -> str:
    lines = ["ffconcat version 1.0"]
    lines.extend(f"file {ffconcat_quote(path)}" for path in paths)
    return "\n".join(lines) + "\n"


def json_loads_maybe(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return value
    return value


def safe_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def safe_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
