from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from .config import Settings


class ProbeError(RuntimeError):
    pass


def _run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _parse_fps(value: Any) -> float | None:
    if not value:
        return None
    text = str(value)
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            den_f = float(den)
            if den_f == 0:
                return None
            return float(num) / den_f
        return float(text)
    except (ValueError, ZeroDivisionError):
        return None


def probe_media(settings: Settings, path: Path) -> dict[str, Any]:
    cmd = [
        settings.ffprobe_bin,
        "-hide_banner",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_entries",
        (
            "format=duration,size,start_time,bit_rate:"
            "stream=index,codec_type,codec_name,profile,width,height,pix_fmt,"
            "r_frame_rate,avg_frame_rate,duration,sample_rate,channels"
        ),
        str(path),
    ]
    result = _run(cmd, timeout=120)
    if result.returncode != 0:
        raise ProbeError(result.stderr.strip() or f"ffprobe failed for {path}")

    payload = json.loads(result.stdout)
    fmt = payload.get("format") or {}
    streams = payload.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not video:
        raise ProbeError(f"no video stream in {path}")

    duration_raw = fmt.get("duration") or video.get("duration")
    try:
        duration_s = float(duration_raw)
    except (TypeError, ValueError) as exc:
        raise ProbeError(f"no duration for {path}") from exc
    if duration_s <= 0:
        raise ProbeError(f"invalid duration for {path}: {duration_s}")

    start_raw = fmt.get("start_time")
    try:
        start_ms = int(round(float(start_raw) * 1000)) if start_raw is not None else 0
    except (TypeError, ValueError):
        start_ms = 0

    return {
        "duration_ms": int(round(duration_s * 1000)),
        "start_time_ms": start_ms,
        "size_bytes": int(fmt.get("size") or 0) or None,
        "video_codec": video.get("codec_name"),
        "video_profile": video.get("profile"),
        "width": video.get("width"),
        "height": video.get("height"),
        "fps": _parse_fps(video.get("r_frame_rate") or video.get("avg_frame_rate")),
        "pix_fmt": video.get("pix_fmt"),
        "audio_codec": audio.get("codec_name") if audio else None,
        "audio_sample_rate": int(audio["sample_rate"]) if audio and audio.get("sample_rate") else None,
        "audio_channels": int(audio["channels"]) if audio and audio.get("channels") else None,
    }


def probe_keyframes(settings: Settings, path: Path, start_offset_ms: int = 0) -> list[int]:
    cmd = [
        settings.ffprobe_bin,
        "-hide_banner",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "packet=pts_time,flags",
        "-of",
        "csv=p=0",
        str(path),
    ]
    result = _run(cmd, timeout=180)
    if result.returncode != 0:
        raise ProbeError(result.stderr.strip() or f"ffprobe keyframe scan failed for {path}")

    # The flags field contains 'K' for a keyframe packet. There is no need to
    # decode the file to obtain this list.
    keyframes: list[int] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 2:
            continue
        try:
            pts = float(parts[0])
        except ValueError:
            continue
        flags = parts[1]
        if "K" in flags:
            keyframes.append(max(0, int(round(pts * 1000)) - start_offset_ms))

    # Remove duplicates while preserving order.
    unique: list[int] = []
    last: int | None = None
    for value in keyframes:
        if value != last:
            unique.append(value)
            last = value
    return unique
