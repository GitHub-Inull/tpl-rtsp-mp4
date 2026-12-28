from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

_AUDIO_MODES = {"auto", "copy", "aac", "none"}
_EVENT_CLIP_MODES = {"copy", "exact"}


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


def _env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    parsed = float(value)
    # NaN/inf are not usable day/window values; treat them like a missing or
    # malformed setting by falling back to the documented safe default.
    if not math.isfinite(parsed):
        return default
    return parsed


def _env_int_optional(name: str, default: int) -> int:
    """Optional tuning values: malformed input falls back instead of failing
    application startup (for example a typo in a YOLO timeout variable)."""
    try:
        return _env_int(name, default)
    except (TypeError, ValueError):
        return default


def _env_choice(name: str, default: str, choices: set[str]) -> str:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    return normalized if normalized in choices else default


def _env_str(name: str, default: str = "") -> str:
    """Read a secret/identifier env var without ever coercing it to a number.

    ``os.environ`` values are strings, but one could be supplied as a non-str
    by a caller/test.  ``str()`` is used instead of relying on the caller, so a
    token such as ``0189191415411`` can never be turned into
    ``1.89191415411e+11`` by a YAML parser or a float-coercing deployment tool.
    """
    value = os.getenv(name)
    if value is None or not isinstance(value, str):
        return str(default)
    return value


@dataclass(frozen=True)
class Settings:
    role: str
    rtsp_url: str
    # Live preview source. Falls back to RTSP_URL for single-process/local runs;
    # in the split Docker deployment the web container receives LIVE_RTSP_URL
    # (normally the camera substream) without needing the recorder URL.
    live_rtsp_url: str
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
    # Real adjacent segments have ms-level boundary gaps/overlaps. Boundaries
    # within this distance are snapped to contiguous in the index; 0 disables.
    segment_boundary_snap_ms: int
    index_interval_seconds: int
    index_stable_seconds: int
    index_on_start: bool

    # Recorder audio/container options (used by app/recorder.py).
    record_audio_mode: str
    record_audio_bitrate: str
    record_fmp4: bool
    record_stall_timeout_seconds: int

    hls_segment_seconds: int
    hls_session_ttl_seconds: int
    max_hls_sessions: int
    playback_transcode: bool
    transcode_height: int
    transcode_preset: str
    transcode_crf: int

    # Live preview HLS (served by the web role). LIVE_TRANSCODE defaults true
    # so a normal browser can play the camera substream; set it false only when
    # the browser/display supports the source codec (e.g. HEVC).
    live_transcode: bool
    live_segment_seconds: int
    live_list_size: int
    live_idle_seconds: int
    live_start_timeout_seconds: int

    export_preset: str
    export_crf: int
    max_export_seconds: int
    max_play_seconds: int

    # Playback/export timeline tuning (used by app/media.py and callers).
    range_gap_tolerance_ms: int
    clip_timeout_seconds: int
    hls_wait_seconds: int
    hls_transcode_wait_seconds: int

    event_clip_enabled: bool
    event_clip_transcode: bool
    event_clip_mode: str
    event_clip_height: int
    event_clip_preset: str
    event_clip_crf: int

    # Event queue retry/backoff tuning (used by app/worker.py + app/db.py).
    event_retry_base_seconds: int
    event_retry_max_seconds: int
    event_max_retries: int
    event_max_wait_seconds: int
    event_missing_confirmations: int

    # Incremental/full index scanning (used by app/indexer.py).
    index_recent_days: int
    index_full_scan_interval_seconds: int
    index_missing_confirmations: int
    index_missing_max_ratio: float

    # Retention / disk watermark (used by app/retention.py). 0 disables.
    record_retention_days: float
    event_retention_days: float
    export_retention_days: float
    min_free_space_gb: float
    min_free_space_percent: float
    retention_interval_seconds: int
    retention_temp_max_age_seconds: int

    # Health / supervision tuning.
    recorder_status_max_age_seconds: int
    recorder_max_write_age_seconds: int
    worker_heartbeat_stale_seconds: int
    indexer_heartbeat_stale_seconds: int
    recorder_restart_delay_seconds: int
    recorder_max_restarts: int
    recorder_restart_window_seconds: int

    api_token: str
    host: str
    port: int

    # Web session authentication / audit log retention.
    auth_session_ttl_seconds: int
    auth_cookie_secure: bool
    auth_max_failed_attempts: int
    auth_lockout_seconds: int
    audit_log_retention_days: float

    # Optional YOLO monitor service (separate Debian sidebar; not part of the
    # NAS runtime).  The URL/token are internal-only and the token must never
    # be returned to a browser or written to logs.  An empty URL or token
    # disables every YOLO route in the Web UI (shown as "not configured").
    yolo_service_url: str = field(repr=False)
    yolo_service_token: str = field(repr=False)
    yolo_service_timeout_seconds: int
    yolo_preview_timeout_seconds: int
    yolo_caption_timeout_seconds: int

    ffmpeg_bin: str
    ffprobe_bin: str
    rtsp_timeout_us: int
    log_level: str

    @property
    def record_camera_dir(self) -> Path:
        return self.record_dir / self.camera_id

    @property
    def status_dir(self) -> Path:
        return self.data_dir / "status"

    @property
    def recorder_status_path(self) -> Path:
        return self.status_dir / "recorder.json"

    @property
    def live_dir(self) -> Path:
        return self.hls_dir / "live"

    @property
    def yolo_service_configured(self) -> bool:
        """YOLO proxying needs both an internal URL and an internal token."""
        return bool(self.yolo_service_url and self.yolo_service_token)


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
        live_rtsp_url=(os.getenv("LIVE_RTSP_URL", "").strip() or os.getenv("RTSP_URL", "").strip()),
        camera_id=os.getenv("CAMERA_ID", "camera1").strip() or "camera1",
        camera_name=os.getenv("CAMERA_NAME", "室内监控").strip() or "室内监控",
        data_dir=data_dir,
        record_dir=record_dir,
        hls_dir=hls_dir,
        export_dir=export_dir,
        event_dir=event_dir,
        cache_dir=cache_dir,
        db_path=db_path,
        segment_seconds=max(5, _env_int("SEGMENT_SECONDS", 300)),
        segment_at_clocktime=_env_bool("SEGMENT_AT_CLOCKTIME", False),
        segment_boundary_snap_ms=max(0, _env_int("SEGMENT_BOUNDARY_SNAP_MS", 100)),
        index_interval_seconds=max(5, _env_int("INDEX_INTERVAL_SECONDS", 30)),
        index_stable_seconds=max(2, _env_int("INDEX_STABLE_SECONDS", 15)),
        index_on_start=_env_bool("INDEX_ON_START", True),
        record_audio_mode=_env_choice("RECORD_AUDIO_MODE", "auto", _AUDIO_MODES),
        record_audio_bitrate=os.getenv("RECORD_AUDIO_BITRATE", "64k").strip() or "64k",
        record_fmp4=_env_bool("RECORD_FMP4", False),
        record_stall_timeout_seconds=max(2, _env_int("RECORD_STALL_TIMEOUT_SECONDS", 60)),
        hls_segment_seconds=max(1, _env_int("HLS_SEGMENT_SECONDS", 4)),
        hls_session_ttl_seconds=max(60, _env_int("HLS_SESSION_TTL_SECONDS", 1800)),
        max_hls_sessions=max(1, _env_int("MAX_HLS_SESSIONS", 2)),
        playback_transcode=_env_bool("PLAYBACK_TRANSCODE", False),
        transcode_height=max(144, _env_int("TRANSCODE_HEIGHT", 720)),
        transcode_preset=os.getenv("TRANSCODE_PRESET", "veryfast"),
        transcode_crf=_env_int("TRANSCODE_CRF", 23),
        live_transcode=_env_bool("LIVE_TRANSCODE", True),
        live_segment_seconds=max(1, _env_int("LIVE_HLS_SEGMENT_SECONDS", 2)),
        live_list_size=max(2, _env_int("LIVE_HLS_LIST_SIZE", 6)),
        live_idle_seconds=max(5, _env_int("LIVE_IDLE_SECONDS", 60)),
        live_start_timeout_seconds=max(3, _env_int("LIVE_START_TIMEOUT_SECONDS", 25)),
        export_preset=os.getenv("EXPORT_PRESET", "veryfast"),
        export_crf=_env_int("EXPORT_CRF", 23),
        max_export_seconds=max(60, _env_int("MAX_EXPORT_SECONDS", 14400)),
        max_play_seconds=max(60, _env_int("MAX_PLAY_SECONDS", 14400)),
        range_gap_tolerance_ms=max(0, _env_int("RANGE_GAP_TOLERANCE_MS", 500)),
        clip_timeout_seconds=max(30, _env_int("CLIP_TIMEOUT_SECONDS", 1800)),
        hls_wait_seconds=max(5, _env_int("HLS_WAIT_SECONDS", 45)),
        hls_transcode_wait_seconds=max(5, _env_int("HLS_TRANSCODE_WAIT_SECONDS", 180)),
        event_clip_enabled=_env_bool("EVENT_CLIP_ENABLED", True),
        event_clip_transcode=_env_bool("EVENT_CLIP_TRANSCODE", False),
        event_clip_mode=_env_choice("EVENT_CLIP_MODE", "copy", _EVENT_CLIP_MODES),
        event_clip_height=max(144, _env_int("EVENT_CLIP_HEIGHT", 720)),
        event_clip_preset=os.getenv("EVENT_CLIP_PRESET", "veryfast"),
        event_clip_crf=_env_int("EVENT_CLIP_CRF", 23),
        event_retry_base_seconds=max(0, _env_int("EVENT_RETRY_BASE_SECONDS", 30)),
        event_retry_max_seconds=max(0, _env_int("EVENT_RETRY_MAX_SECONDS", 1800)),
        event_max_retries=max(1, _env_int("EVENT_MAX_RETRIES", 20)),
        event_max_wait_seconds=max(0, _env_int("EVENT_MAX_WAIT_SECONDS", 7200)),
        event_missing_confirmations=max(1, _env_int("EVENT_MISSING_CONFIRMATIONS", 2)),
        index_recent_days=max(1, _env_int("INDEX_RECENT_DAYS", 2)),
        index_full_scan_interval_seconds=max(0, _env_int("INDEX_FULL_SCAN_INTERVAL_SECONDS", 21600)),
        index_missing_confirmations=max(1, _env_int("INDEX_MISSING_CONFIRMATIONS", 2)),
        index_missing_max_ratio=min(1.0, max(0.0, _env_float("INDEX_MISSING_MAX_RATIO", 0.9))),
        record_retention_days=max(0.0, _env_float("RECORD_RETENTION_DAYS", 0.0)),
        event_retention_days=max(0.0, _env_float("EVENT_RETENTION_DAYS", 0.0)),
        export_retention_days=max(0.0, _env_float("EXPORT_RETENTION_DAYS", 0.0)),
        min_free_space_gb=max(0.0, _env_float("MIN_FREE_SPACE_GB", 0.0)),
        min_free_space_percent=min(100.0, max(0.0, _env_float("MIN_FREE_SPACE_PERCENT", 0.0))),
        retention_interval_seconds=max(5, _env_int("RETENTION_INTERVAL_SECONDS", 3600)),
        retention_temp_max_age_seconds=max(60, _env_int("RETENTION_TEMP_MAX_AGE_SECONDS", 3600)),
        recorder_status_max_age_seconds=max(2, _env_int("RECORDER_STATUS_MAX_AGE_SECONDS", 15)),
        recorder_max_write_age_seconds=max(2, _env_int("RECORDER_MAX_WRITE_AGE_SECONDS", 30)),
        worker_heartbeat_stale_seconds=max(3, _env_int("WORKER_HEARTBEAT_STALE_SECONDS", 15)),
        indexer_heartbeat_stale_seconds=max(5, _env_int("INDEXER_HEARTBEAT_STALE_SECONDS", 120)),
        recorder_restart_delay_seconds=max(0, _env_int("RECORDER_RESTART_DELAY_SECONDS", 2)),
        recorder_max_restarts=max(0, _env_int("RECORDER_MAX_RESTARTS", 5)),
        recorder_restart_window_seconds=max(10, _env_int("RECORDER_RESTART_WINDOW_SECONDS", 300)),
        api_token=_env_str("API_TOKEN").strip(),
        host=os.getenv("WEB_HOST", "0.0.0.0"),
        port=_env_int("WEB_PORT", 8080),
        auth_session_ttl_seconds=min(
            2_592_000, max(300, _env_int("AUTH_SESSION_TTL_SECONDS", 604800))
        ),
        auth_cookie_secure=_env_bool("AUTH_COOKIE_SECURE", False),
        auth_max_failed_attempts=min(
            100, max(1, _env_int("AUTH_MAX_FAILED_ATTEMPTS", 10))
        ),
        auth_lockout_seconds=min(86_400, max(0, _env_int("AUTH_LOCKOUT_SECONDS", 900))),
        audit_log_retention_days=max(0.0, _env_float("AUDIT_LOG_RETENTION_DAYS", 0.0)),
        yolo_service_url=_env_str("YOLO_SERVICE_URL").strip(),
        yolo_service_token=_env_str("YOLO_SERVICE_TOKEN").strip(),
        yolo_service_timeout_seconds=min(
            120, max(1, _env_int_optional("YOLO_SERVICE_TIMEOUT_SECONDS", 10))
        ),
        yolo_preview_timeout_seconds=min(
            30, max(1, _env_int_optional("YOLO_PREVIEW_TIMEOUT_SECONDS", 5))
        ),
        yolo_caption_timeout_seconds=min(
            300, max(1, _env_int_optional("YOLO_CAPTION_TIMEOUT_SECONDS", 120))
        ),
        ffmpeg_bin=os.getenv("FFMPEG_BIN", "ffmpeg"),
        ffprobe_bin=os.getenv("FFPROBE_BIN", "ffprobe"),
        rtsp_timeout_us=max(1_000_000, _env_int("RTSP_TIMEOUT_US", 15_000_000)),
        log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
    )


def ensure_directories(settings: Settings) -> None:
    for path in (
        settings.data_dir,
        settings.status_dir,
        settings.record_dir,
        settings.record_camera_dir,
        settings.hls_dir,
        settings.export_dir,
        settings.event_dir,
        settings.cache_dir,
    ):
        path.mkdir(parents=True, exist_ok=True)
