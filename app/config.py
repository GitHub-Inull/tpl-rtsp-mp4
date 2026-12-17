from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return int(value)


@dataclass(frozen=True)
class Settings:
    role: str
    rtsp_url: str
    camera_id: str
    camera_name: str

    data_dir: Path
    record_dir: Path
    hls_dir: Path
    export_dir: Path
    event_dir: Path
    cache_dir: Path
    db_path: Path

    segment_seconds: int
    segment_at_clocktime: bool
    index_interval_seconds: int
    index_stable_seconds: int
    index_on_start: bool

    hls_segment_seconds: int
    hls_session_ttl_seconds: int
    max_hls_sessions: int
    playback_transcode: bool
    transcode_height: int
    transcode_preset: str
    transcode_crf: int

    export_preset: str
    export_crf: int
    max_export_seconds: int
    max_play_seconds: int

    event_clip_enabled: bool
    event_clip_transcode: bool
    event_clip_height: int
    event_clip_preset: str
    event_clip_crf: int

    api_token: str
    host: str
    port: int

    ffmpeg_bin: str
    ffprobe_bin: str
    rtsp_timeout_us: int
    log_level: str

    @property
    def record_camera_dir(self) -> Path:
        return self.record_dir / self.camera_id


def load_settings() -> Settings:
    data_dir = Path(os.getenv("DATA_DIR", "/data"))
    record_dir = Path(os.getenv("RECORD_DIR", str(data_dir / "recordings")))
    hls_dir = Path(os.getenv("HLS_DIR", str(data_dir / "hls")))
    export_dir = Path(os.getenv("EXPORT_DIR", str(data_dir / "exports")))
    event_dir = Path(os.getenv("EVENT_DIR", str(data_dir / "events")))
    cache_dir = Path(os.getenv("CACHE_DIR", str(data_dir / "cache")))
    db_path = Path(os.getenv("DB_PATH", str(data_dir / "app.db")))

    role = os.getenv("APP_ROLE", "all").strip().lower() or "all"
    if role not in {"web", "recorder", "all"}:
        raise ValueError(f"APP_ROLE must be web, recorder, or all, got {role!r}")

    return Settings(
        role=role,
        rtsp_url=os.getenv("RTSP_URL", "").strip(),
        camera_id=os.getenv("CAMERA_ID", "camera1").strip() or "camera1",
        camera_name=os.getenv("CAMERA_NAME", "室内监控").strip() or "室内监控",
        data_dir=data_dir,
        record_dir=record_dir,
        hls_dir=hls_dir,
        export_dir=export_dir,
        event_dir=event_dir,
        cache_dir=cache_dir,
        db_path=db_path,
        segment_seconds=max(5, _env_int("SEGMENT_SECONDS", 3600)),
        segment_at_clocktime=_env_bool("SEGMENT_AT_CLOCKTIME", False),
        index_interval_seconds=max(5, _env_int("INDEX_INTERVAL_SECONDS", 30)),
        index_stable_seconds=max(2, _env_int("INDEX_STABLE_SECONDS", 15)),
        index_on_start=_env_bool("INDEX_ON_START", True),
        hls_segment_seconds=max(1, _env_int("HLS_SEGMENT_SECONDS", 4)),
        hls_session_ttl_seconds=max(60, _env_int("HLS_SESSION_TTL_SECONDS", 1800)),
        max_hls_sessions=max(1, _env_int("MAX_HLS_SESSIONS", 2)),
        playback_transcode=_env_bool("PLAYBACK_TRANSCODE", False),
        transcode_height=max(144, _env_int("TRANSCODE_HEIGHT", 720)),
        transcode_preset=os.getenv("TRANSCODE_PRESET", "veryfast"),
        transcode_crf=_env_int("TRANSCODE_CRF", 23),
        export_preset=os.getenv("EXPORT_PRESET", "veryfast"),
        export_crf=_env_int("EXPORT_CRF", 23),
        max_export_seconds=max(60, _env_int("MAX_EXPORT_SECONDS", 14400)),
        max_play_seconds=max(60, _env_int("MAX_PLAY_SECONDS", 14400)),
        event_clip_enabled=_env_bool("EVENT_CLIP_ENABLED", True),
        event_clip_transcode=_env_bool("EVENT_CLIP_TRANSCODE", True),
        event_clip_height=max(144, _env_int("EVENT_CLIP_HEIGHT", 720)),
        event_clip_preset=os.getenv("EVENT_CLIP_PRESET", "veryfast"),
        event_clip_crf=_env_int("EVENT_CLIP_CRF", 23),
        api_token=os.getenv("API_TOKEN", "").strip(),
        host=os.getenv("WEB_HOST", "0.0.0.0"),
        port=_env_int("WEB_PORT", 8080),
        ffmpeg_bin=os.getenv("FFMPEG_BIN", "ffmpeg"),
        ffprobe_bin=os.getenv("FFPROBE_BIN", "ffprobe"),
        rtsp_timeout_us=max(1_000_000, _env_int("RTSP_TIMEOUT_US", 15_000_000)),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
    )


def ensure_directories(settings: Settings) -> None:
    for path in (
        settings.data_dir,
        settings.record_dir,
        settings.record_camera_dir,
        settings.hls_dir,
        settings.export_dir,
        settings.event_dir,
        settings.cache_dir,
    ):
        path.mkdir(parents=True, exist_ok=True)
