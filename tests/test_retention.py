"""P1-06: exercise age and low-disk cleanup against isolated files and SQLite."""

import json
import os
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import retention
from _backend_helpers import DAY, NOW, event, export, segment


@pytest.fixture
def manager(backend_settings, backend_db, monkeypatch):
    monkeypatch.setattr(retention, "now_ms", lambda: NOW)
    return retention.RetentionManager(backend_settings, backend_db)


def archive(manager, name, end):
    """Create completed objects and their related files at a particular age."""
    db, s = manager.db, manager.settings
    path = segment(db, s, name, end - 2000, end)
    sidecar = path.with_suffix(".mp4.json")
    clip = s.event_dir / "clips" / f"{name}.mp4"
    thumb = s.event_dir / "thumbnails" / f"{name}.jpg"
    output = s.export_dir / f"{name}.mp4"
    files = {
        "segments": [path, sidecar],
        "events": [clip, thumb, clip.with_suffix(".log")],
        "exports": [output, output.with_suffix(".log")],
    }
    for group in files.values():
        for item in group:
            item.parent.mkdir(parents=True, exist_ok=True)
            if item != path:
                item.write_bytes(b"data")
    event(db, name, end - 1500, end, clip_status="ready", clip_path=str(clip), thumbnail_path=str(thumb))
    export(db, name, end - 2000, end, output_path=str(output), log_path=str(output.with_suffix(".log")),
           created_at_ms=end - 5000)
    db.update_export_job(name, {"status": "done", "finished_at_ms": end})
    return files


def rows(manager, name):
    db = manager.db
    return {
        "segments": db.get_segment(str(manager.settings.record_camera_dir / f"{name}.mp4")),
        "events": db.get_event(name),
        "exports": db.get_export_job(name),
    }


@pytest.mark.parametrize("days,deleted", [
    ((0, 0, 0), set()),
    ((1, 0, 0), {"segments"}),
    ((0, 1, 0), {"events"}),
    ((0, 0, 1), {"exports"}),
    ((1, 1, 1), {"segments", "events", "exports"}),
])
def test_independent_age_limits_and_disabled_defaults(manager, days, deleted):
    manager.settings = replace(manager.settings, record_retention_days=days[0],
                               event_retention_days=days[1], export_retention_days=days[2])
    old = archive(manager, "old", NOW - DAY - 1)
    boundary = archive(manager, "boundary", NOW - DAY)
    result = manager.run_once()
    assert not result["errors"]
    assert manager.health_fields()["retention_enabled"] == bool(deleted)
    remaining = rows(manager, "old")
    for kind, paths in old.items():
        assert result[kind] == int(kind in deleted)
        assert (remaining[kind] is None) == (kind in deleted)
        assert all(p.exists() == (kind not in deleted) for p in paths)
    assert all(rows(manager, "boundary").values())
    assert all(p.exists() for group in boundary.values() for p in group)
    assert manager.run_once()["bytes_freed"] == 0


def test_protect_recording_recent_pending_and_unfinished_jobs(manager):
    db = manager.db
    s = manager.settings = replace(manager.settings, segment_seconds=5, record_retention_days=0.0001,
                                   event_retention_days=1, export_retention_days=1)
    old = NOW - 3 * DAY
    live = segment(db, s, "status", old, old + 1000)
    writing = segment(db, s, "writing", old + 5000, old + 6000, status="recording")
    recent = segment(db, s, "recent", NOW - 31_000, NOW - 30_000)
    needed = segment(db, s, "needed", old + 10_000, old + 12_000)
    other = segment(db, s, "other", old + 20_000, old + 22_000)
    event(db, "pending", old + 11_000, old + 13_000, created_at_ms=old)
    s.recorder_status_path.write_text(json.dumps({
        "updated_at_ms": NOW, "online": True, "last_segment_path": str(live),
    }), encoding="utf-8")
    for status in ("queued", "running"):
        output = s.export_dir / f"{status}.mp4"
        output.write_bytes(b"partial")
        export(db, status, old, old + 1000, created_at_ms=old, output_path=str(output))
        db.update_export_job(status, {"status": status})
    result = manager.run_once()
    assert result["segments"] == 1 and not other.exists() and db.get_segment(str(other)) is None
    for path in (live, writing, recent, needed):
        assert path.exists() and db.get_segment(str(path))
    assert db.get_event("pending")["clip_status"] == "pending"
    for status in ("queued", "running"):
        job = db.get_export_job(status)
        assert job["status"] == status and Path(job["output_path"]).exists()
    assert db.fail_event("pending", 1, retry_count=2, error="missing", failure_reason="missing", now=NOW)
    result = manager.run_once()
    assert result["segments"] == result["events"] == 1
    assert not needed.exists() and db.get_segment(str(needed)) is None
    assert db.get_event("pending") is None


@pytest.mark.parametrize("kind", ["segments", "events", "exports"])
def test_unlink_failure_keeps_row_and_next_pass_retries(manager, monkeypatch, kind, caplog):
    manager.settings = replace(manager.settings, record_retention_days=1, event_retention_days=1,
                               export_retention_days=1)
    files = archive(manager, "old", NOW - 2 * DAY)
    blocked = files[kind][0]
    unlink = Path.unlink

    def deny_one(path, *args, **kwargs):
        if path == blocked:
            raise PermissionError("simulated busy file")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", deny_one)
        result = manager.run_once()
    assert result["errors"] == 1 and result[kind] == 0
    assert "simulated busy file" in manager.last_error and "simulated busy file" in caplog.text
    assert blocked.exists() and rows(manager, "old")[kind]
    assert manager.run_once()[kind] == 1
    assert not manager.last_error and not blocked.exists() and rows(manager, "old")[kind] is None


@pytest.mark.parametrize("gb,percent,target", [(1, 0, 1), (0, 20, 2), (1, 20, 2), (3, 20, 3)])
def test_watermark_rechecks_space_and_stops_at_larger_threshold(manager, monkeypatch, gb, percent, target):
    s = manager.settings = replace(manager.settings, min_free_space_gb=gb, min_free_space_percent=percent)
    db = manager.db
    first = segment(db, s, "needed", NOW - 4 * DAY, NOW - 4 * DAY + 2000)
    event(db, "pending", NOW - 4 * DAY, NOW - 4 * DAY + 1000)
    oldest = segment(db, s, "oldest", NOW - 3 * DAY, NOW - 3 * DAY + 2000, size=100)
    newer = segment(db, s, "newer", NOW - 2 * DAY, NOW - 2 * DAY + 2000)
    watermark = target * 1024**3

    def usage(path):
        return SimpleNamespace(total=10 * 1024**3, free=watermark - (100 if oldest.exists() else 0))

    monkeypatch.setattr(retention.shutil, "disk_usage", usage)
    assert manager.health_fields()["disk_low"]
    assert manager.health_fields()["disk_watermark_bytes"] == watermark
    result = manager.run_once()
    assert result["segments"] == 1 and result["watermark_freed_bytes"] == 100
    assert first.exists() and newer.exists() and not oldest.exists()
    assert db.get_segment(str(oldest)) is None
    health = manager.health_fields()
    assert not health["disk_low"] and health["retention_watermark_freed_bytes"] == 100
    assert manager.run_once()["segments"] == 0


def test_stale_temp_cleanup_preserves_active_files(manager):
    s = manager.settings
    stale = s.export_dir / ".tmp-stale.mp4"
    current = s.export_dir / ".tmp-active.mp4"
    ordinary = s.export_dir / "final.mp4"
    for path in (stale, current, ordinary):
        path.write_bytes(b"file")
        stamp = NOW // 1000 - (20 if path == current else 7200)
        os.utime(path, (stamp, stamp))
    assert manager.run_once()["temp_files"] == 1
    assert not stale.exists() and current.exists() and ordinary.exists()


def test_retention_must_not_delete_corrected_pending_revision(manager, monkeypatch):
    manager.settings = replace(manager.settings, event_retention_days=1)
    db = manager.db
    archive(manager, "corrected", NOW - 2 * DAY)
    select_old = db.events_older_than

    def select_then_correct(cutoff):
        candidates = select_old(cutoff)
        # Simulate an API update after retention read revision 1 but before it deletes.
        db.ingest_event(dict(camera_id="camera1", external_id="corrected",
                             start_ms=NOW - 2000, end_ms=NOW - 1000))
        return candidates

    monkeypatch.setattr(db, "events_older_than", select_then_correct)
    result = manager.run_once()
    assert result["errors"] == 0
    current = db.get_event("corrected")
    assert current is not None, result
    assert current["revision"] == 2 and current["clip_status"] == "pending"
    assert result["events"] == 0


def test_failed_query_is_logged_and_next_pass_can_recover(manager, monkeypatch, caplog):
    manager.settings = replace(manager.settings, record_retention_days=1)
    with monkeypatch.context() as patch:
        patch.setattr(manager.db, "segments_older_than", Mock(side_effect=sqlite3.OperationalError("busy")))
        assert manager.run_once()["errors"] == 1
    assert "busy" in manager.health_fields()["retention_last_error"] and "busy" in caplog.text
    assert manager.run_once()["errors"] == 0 and manager.last_error is None


def test_pending_range_query_failure_must_not_delete_event_source(manager, monkeypatch):
    manager.settings = replace(manager.settings, record_retention_days=1)
    start = NOW - 2 * DAY
    path = segment(manager.db, manager.settings, "needed", start, start + 5000)
    event(manager.db, "pending", start + 1000, start + 2000)
    failure = sqlite3.OperationalError("transient read failure")
    monkeypatch.setattr(manager.db, "pending_event_ranges", Mock(side_effect=failure))
    result = manager.run_once()
    assert manager.db.get_event("pending")["clip_status"] == "pending"
    assert path.exists() and manager.db.get_segment(str(path)), result
    assert result["errors"] and manager.last_error


def test_pending_event_created_after_snapshot_keeps_segment(manager, monkeypatch):
    """Review R1: candidates are hints; the source is re-checked in the delete transaction."""
    manager.settings = replace(manager.settings, record_retention_days=1)
    db, s = manager.db, manager.settings
    start = NOW - 2 * DAY
    path = segment(db, s, "late-source", start, start + 5000)
    select_old = db.segments_older_than

    def select_then_new_event(camera_id, cutoff_ms=None, **kwargs):
        candidates = select_old(camera_id, cutoff_ms, **kwargs)
        # A new/updated pending event lands after the protection snapshot.
        event(db, "late-event", start + 1000, start + 2000)
        return candidates

    monkeypatch.setattr(db, "segments_older_than", select_then_new_event)
    result = manager.run_once()
    assert path.exists() and db.get_segment(str(path))
    assert result["segments"] == 0 and result["errors"] == 0


@pytest.mark.parametrize("status", ["validating", "queued", "running"])
def test_export_source_is_protected(manager, status):
    """Review R1: queued/running/validating export ranges protect their source."""
    manager.settings = replace(manager.settings, record_retention_days=1)
    db, s = manager.db, manager.settings
    start = NOW - 2 * DAY
    path = segment(db, s, f"source-{status}", start, start + 5000)
    export(db, f"job-{status}", start, start + 5000, created_at_ms=start)
    db.update_export_job(f"job-{status}", {"status": status})
    result = manager.run_once()
    assert path.exists() and db.get_segment(str(path))
    assert result["segments"] == 0 and result["errors"] == 0


def test_watermark_keeps_queued_export_source(manager, monkeypatch):
    """Review R1: the watermark pass uses the same source protection."""
    manager.settings = replace(manager.settings, min_free_space_gb=1)
    db, s = manager.db, manager.settings
    start = NOW - 2 * DAY
    path = segment(db, s, "export-source", start, start + 5000, size=100)
    export(db, "queued-export", start, start + 5000, created_at_ms=start)
    monkeypatch.setattr(
        retention.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(total=10 * 1024**3, free=1024**3 - 1),
    )
    result = manager.run_once()
    assert path.exists() and db.get_segment(str(path))
    assert result["segments"] == 0 and result["errors"] == 0


def test_watermark_stops_when_disk_measurement_fails(manager, monkeypatch):
    """Review R2: a failed re-measure must stop the pass, not keep deleting."""
    manager.settings = replace(manager.settings, min_free_space_gb=1)
    db, s = manager.db, manager.settings
    start = NOW - 2 * DAY
    first = segment(db, s, "oldest", start, start + 2000, size=100)
    second = segment(db, s, "next", start + 5000, start + 7000, size=100)
    target = 1024**3
    calls = []

    def usage(_path):
        calls.append(1)
        if len(calls) == 1:
            return SimpleNamespace(total=10 * 1024**3, free=target - 1)
        return None

    monkeypatch.setattr(retention.shutil, "disk_usage", usage)
    result = manager.run_once()
    assert result["segments"] == 1
    assert not first.exists() and second.exists() and db.get_segment(str(second))
    assert result["errors"] >= 1 and manager.last_error
