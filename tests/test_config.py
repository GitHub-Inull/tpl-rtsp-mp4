"""Configuration contract: safe code defaults, environment overrides and clamps."""

import pytest

from app.config import load_settings


def test_defaults(backend_env):
    s = load_settings()
    assert s.db_path == backend_env / "app.db"
    assert s.record_camera_dir == backend_env / "recordings" / "camera1"
    assert s.segment_seconds == 300 and s.record_fmp4 is False
    assert (s.record_audio_mode, s.record_audio_bitrate) == ("auto", "64k")
    assert (s.segment_boundary_snap_ms, s.range_gap_tolerance_ms) == (100, 500)
    assert s.clip_timeout_seconds == 1800
    assert s.event_clip_enabled and s.event_clip_mode == "copy"
    assert not s.event_clip_transcode
    assert (s.event_retry_base_seconds, s.event_retry_max_seconds) == (30, 1800)
    assert (s.event_max_retries, s.event_max_wait_seconds, s.event_missing_confirmations) == (20, 7200, 2)
    assert (s.index_recent_days, s.index_full_scan_interval_seconds) == (2, 21600)
    assert (s.index_missing_confirmations, s.index_missing_max_ratio) == (2, 0.9)
    assert s.record_retention_days == s.event_retention_days == s.export_retention_days == 0
    assert s.min_free_space_gb == s.min_free_space_percent == 0
    assert (s.auth_session_ttl_seconds, s.auth_cookie_secure) == (604800, False)
    assert (s.auth_max_failed_attempts, s.auth_lockout_seconds) == (10, 900)
    assert s.audit_log_retention_days == 0


def test_live_defaults_and_source_fallback(backend_env, monkeypatch):
    s = load_settings()
    assert s.live_rtsp_url == '' and s.live_transcode is True
    assert (s.live_segment_seconds, s.live_list_size, s.live_idle_seconds,
            s.live_start_timeout_seconds) == (2, 6, 60, 25)
    monkeypatch.setenv('RTSP_URL', 'rtsp://recorder-only/main')
    assert load_settings().live_rtsp_url == 'rtsp://recorder-only/main'
    monkeypatch.setenv('LIVE_RTSP_URL', 'rtsp://preview/sub')
    assert load_settings().live_rtsp_url == 'rtsp://preview/sub'


@pytest.mark.parametrize('key,value,attr,expected', [
    ('LIVE_TRANSCODE', 'false', 'live_transcode', False),
    ('LIVE_HLS_SEGMENT_SECONDS', '0', 'live_segment_seconds', 1),
    ('LIVE_HLS_LIST_SIZE', '1', 'live_list_size', 2),
    ('LIVE_IDLE_SECONDS', '1', 'live_idle_seconds', 5),
    ('LIVE_START_TIMEOUT_SECONDS', '0', 'live_start_timeout_seconds', 3),
])
def test_live_boundaries(backend_env, monkeypatch, key, value, attr, expected):
    monkeypatch.setenv(key, value)
    assert getattr(load_settings(), attr) == expected


@pytest.mark.parametrize("key,value,expected", [
    ("SEGMENT_SECONDS", "0", 5), ("SEGMENT_SECONDS", "  ", 300),
    ("RECORD_FMP4", " YeS ", True), ("RECORD_AUDIO_MODE", " AAC ", "aac"),
    ("RECORD_AUDIO_MODE", "unknown", "auto"), ("SEGMENT_BOUNDARY_SNAP_MS", "0", 0),
    ("RANGE_GAP_TOLERANCE_MS", "-1", 0), ("INDEX_STABLE_SECONDS", "0", 2),
    ("EVENT_RETRY_BASE_SECONDS", "-1", 0), ("EVENT_RETRY_MAX_SECONDS", "0", 0),
    ("EVENT_MISSING_CONFIRMATIONS", "0", 1), ("EVENT_MAX_RETRIES", "-1", 1),
    ("EVENT_MAX_WAIT_SECONDS", "-1", 0), ("INDEX_RECENT_DAYS", "0", 1),
    ("INDEX_FULL_SCAN_INTERVAL_SECONDS", "0", 0), ("INDEX_MISSING_CONFIRMATIONS", "0", 1),
    ("INDEX_MISSING_MAX_RATIO", "1.1", 1), ("INDEX_MISSING_MAX_RATIO", "-0.5", 0),
    ("RECORD_RETENTION_DAYS", "-1", 0), ("EVENT_RETENTION_DAYS", "0.25", 0.25),
    ("EXPORT_RETENTION_DAYS", "-7", 0), ("MIN_FREE_SPACE_GB", "-1", 0),
    ("MIN_FREE_SPACE_PERCENT", "101", 100), ("MIN_FREE_SPACE_PERCENT", "-1", 0),
    ("AUTH_SESSION_TTL_SECONDS", "0", 300), ("AUTH_SESSION_TTL_SECONDS", "99999999", 2592000),
    ("AUTH_COOKIE_SECURE", " YeS ", True), ("AUTH_COOKIE_SECURE", "0", False),
    ("AUTH_MAX_FAILED_ATTEMPTS", "0", 1), ("AUTH_MAX_FAILED_ATTEMPTS", "101", 100),
    ("AUTH_LOCKOUT_SECONDS", "-1", 0), ("AUTH_LOCKOUT_SECONDS", "86401", 86400),
    ("AUDIT_LOG_RETENTION_DAYS", "-1", 0), ("AUDIT_LOG_RETENTION_DAYS", "0.5", 0.5),
    ("AUDIT_LOG_RETENTION_DAYS", "nan", 0), ("AUDIT_LOG_RETENTION_DAYS", "inf", 0),
    ("AUDIT_LOG_RETENTION_DAYS", "-inf", 0),
    ("RECORD_RETENTION_DAYS", "NaN", 0), ("MIN_FREE_SPACE_GB", "inf", 0),
])
def test_boundaries(backend_env, monkeypatch, key, value, expected):
    monkeypatch.setenv(key, value)
    assert getattr(load_settings(), key.lower()) == expected


def test_invalid_role_rejected(backend_env, monkeypatch):
    monkeypatch.setenv("APP_ROLE", "invalid")
    with pytest.raises(ValueError, match="APP_ROLE"):
        load_settings()
