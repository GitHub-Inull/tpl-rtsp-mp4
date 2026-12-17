"""P1-02/P2 index lifecycle, P0-04 boundary and exact clip regressions."""

import json
import os
import subprocess
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from app import indexer
from app.media import RangeUnavailableError, resolve_range, run_clip
from _backend_helpers import DAY, NOW, segment


@pytest.fixture
def scanner(backend_settings, backend_db, monkeypatch):
    monkeypatch.setattr(indexer, "now_ms", lambda: NOW)
    return indexer.RecordingIndexer(backend_settings, backend_db)


@pytest.fixture
def fast_scanner(scanner, monkeypatch):
    def probe(settings, path):
        if path.read_bytes() == b"damaged":
            raise indexer.ProbeError("invalid MP4")
        return {"duration_ms": 2000}

    monkeypatch.setattr(indexer, "probe_media", probe)
    monkeypatch.setattr(indexer, "probe_keyframes", lambda *a, **kw: [0, 1000])
    return scanner


def write_media(scanner, start, data=b"video", *, age=60):
    date = datetime.fromtimestamp(start / 1000, timezone.utc)
    directory = scanner.settings.record_camera_dir / date.strftime("%Y%m%d")
    directory.mkdir(exist_ok=True)
    path = directory / date.strftime("%Y%m%dT%H%M%SZ.mp4")
    path.write_bytes(data)
    stamp = NOW // 1000 - age
    os.utime(path, (stamp, stamp))
    return path


def sidecar(path, start, age):
    meta = path.with_name(path.name + ".json")
    meta.write_text(json.dumps({"start_ms": start}), encoding="utf-8")
    stamp = NOW // 1000 - age
    os.utime(meta, (stamp, stamp))
    return meta


def test_missing_requires_consecutive_scans_and_recovery_restores_range(fast_scanner):
    scan = fast_scanner
    db = scan.db
    write_media(scan, NOW - 10_000)
    path = write_media(scan, NOW)
    assert scan.scan_once()["indexed"] == 2
    assert db.latest_segment_end("camera1") == NOW + 2000
    path.unlink()
    assert scan.scan_once()["missing_marked"] == 0
    row = db.get_segment(str(path))
    assert (row["status"], row["missing_count"]) == ("available", 1)
    write_media(scan, NOW)
    scan.scan_once()
    assert db.get_segment(str(path))["missing_count"] == 0
    path.unlink()
    assert scan.scan_once()["missing_marked"] == 0
    assert scan.scan_once()["missing_marked"] == 1
    assert db.get_segment(str(path))["status"] == "missing"
    assert db.latest_segment_end("camera1") == NOW - 8000
    assert not db.segments_overlapping("camera1", NOW, NOW + 2000)
    with pytest.raises(RangeUnavailableError):
        resolve_range(db, "camera1", NOW, NOW + 2000)
    write_media(scan, NOW)
    assert scan.scan_once()["recovered"] == 1
    row = db.get_segment(str(path))
    assert (row["status"], row["missing_count"]) == ("available", 0)
    assert len(resolve_range(db, "camera1", NOW, NOW + 2000)) == 1


@pytest.mark.parametrize("count,missing,ratio,outage", [
    (2, 2, 1.0, True), (11, 10, 0.9, True), (10, 9, 0.9, False),
    (10, 6, 0.5, True), (10, 5, 0.5, False),
])
def test_outage_guard_all_files_or_over_ratio(fast_scanner, count, missing, ratio, outage):
    scan = fast_scanner
    scan.settings = replace(scan.settings, index_missing_max_ratio=ratio)
    paths = [write_media(scan, NOW - i * 5000) for i in range(count)]
    assert scan.scan_once()["indexed"] == count
    for path in paths[:missing]:
        path.unlink()
    for _ in range(2):
        stats = scan.scan_once()
        assert stats["mount_outage"] is outage
    assert stats["missing_marked"] == (0 if outage else missing)
    for path in paths[:missing]:
        row = scan.db.get_segment(str(path))
        assert (row["status"], row["missing_count"]) == (("available", 0) if outage else ("missing", 2))


def test_sidecar_only_refresh_updates_range_without_reprobing(fast_scanner, monkeypatch):
    scan = fast_scanner
    path = write_media(scan, NOW)
    scan.scan_once()
    before = path.stat()
    monkeypatch.setattr(indexer, "probe_media", lambda *args: pytest.fail("unnecessary media probe"))
    for age, shift in [(40, 5000), (20, 11_000)]:
        meta = sidecar(path, NOW + shift, age)
        assert scan.scan_once()["indexed"] == 1
        row = scan.db.get_segment(str(path))
        assert row["sidecar_mtime_ns"] == meta.stat().st_mtime_ns
        assert (row["start_ms"], row["end_ms"]) == (NOW + shift, NOW + shift + 2000)
        assert not scan.db.segments_overlapping("camera1", NOW, NOW + 2000)
        assert scan.scan_once()["indexed"] == 0
    assert (path.stat().st_size, path.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def test_probe_failures_confirm_corruption_then_require_valid_probe(fast_scanner):
    scan = fast_scanner
    path = write_media(scan, NOW)
    assert scan.scan_once()["indexed"] == 1
    write_media(scan, NOW, b"damaged")
    assert scan.scan_once()["corrupted"] == 0
    stats = scan.scan_once()
    assert stats["corrupted"] == 1 and "invalid MP4" in stats["last_probe_error"]
    assert scan.db.get_segment(str(path))["status"] == "corrupted"
    assert scan.db.latest_segment_end("camera1") is None
    assert scan.scan_once()["recovered"] == 0
    write_media(scan, NOW)
    assert scan.scan_once()["recovered"] == 1
    assert scan.db.get_segment(str(path))["status"] == "available"


def test_incremental_skips_old_directories_even_with_recent_mtime(fast_scanner):
    scan = fast_scanner
    historical = write_media(scan, NOW - 7 * DAY)
    recent = write_media(scan, NOW)
    young = write_media(scan, NOW - 5000, age=1)
    empty = write_media(scan, NOW - 10_000, data=b"")
    stats = scan.scan_once(full=False)
    assert (stats["mode"], stats["scanned_files"], stats["indexed"]) == ("incremental", 3, 1)
    assert scan.db.get_segment(str(recent))
    for path in (historical, young, empty):
        assert scan.db.get_segment(str(path)) is None
    assert scan.scan_once(full=True)["indexed"] == 1
    assert scan.db.get_segment(str(historical))
    historical.unlink()
    for _ in range(2):
        scan.scan_once(full=False)
    assert scan.db.get_segment(str(historical))["missing_count"] == 0
    assert scan.scan_once()["missing_marked"] == 0
    assert scan.scan_once()["missing_marked"] == 1


def test_scheduler_periodic_full_scan_and_manual_wakeup(scanner, monkeypatch):
    scanner.settings = replace(scanner.settings, index_full_scan_interval_seconds=60)
    modes = []
    clock = NOW
    ticks = iter([10, 59, 60, 61])

    def tick(timeout):
        nonlocal clock
        seconds = next(ticks)
        clock = NOW + seconds * 1000
        if seconds == 61:
            scanner.wake(full=True)

    monkeypatch.setattr(indexer, "now_ms", lambda: clock)
    monkeypatch.setattr(scanner._wake, "wait", tick)
    monkeypatch.setattr(scanner._stop, "is_set", Mock(side_effect=[False] * 8 + [True]))
    monkeypatch.setattr(scanner, "_safe_scan", lambda full: modes.append(full))
    scanner._run()
    assert modes == [True, False, False, True, True]


@pytest.mark.parametrize("delta,snap,expected", [
    (-100, 100, 0), (-35, 100, 0), (8, 100, 0), (100, 100, 0),
    (101, 100, 101), (800, 100, 800), (-101, 100, -101), (8, 0, 8),
])
def test_snap_threshold_preserves_duration_and_real_gaps(fast_scanner, delta, snap, expected):
    scan = fast_scanner
    scan.settings = replace(scan.settings, segment_boundary_snap_ms=snap)
    write_media(scan, NOW - 2000)
    path = write_media(scan, NOW)
    sidecar(path, NOW + delta, age=10)
    assert scan.scan_once()["boundaries_snapped"] == int(expected == 0)
    row = scan.db.get_segment(str(path))
    assert (row["start_ms"], row["end_ms"], row["duration_ms"]) == (NOW + expected, NOW + expected + 2000, 2000)
    assert scan.scan_once()["boundaries_snapped"] == 0
    args = (scan.db, "camera1", NOW - 1000, NOW + 1000)
    if expected > 0:
        with pytest.raises(RangeUnavailableError):
            resolve_range(*args, tolerance_ms=500, exact=True)
    elif expected == 0:
        assert len(resolve_range(*args, tolerance_ms=500, exact=True)) == 2


def test_startup_normalizes_preexisting_db_even_without_initial_scan(scanner):
    scanner.settings = replace(scanner.settings, index_on_start=False)
    segment(scanner.db, scanner.settings, "a", NOW - 2000, NOW)
    b = segment(scanner.db, scanner.settings, "b", NOW + 8, NOW + 2008)
    scanner._stop.set()  # Run startup only, not the periodic loop.
    scanner._run()
    assert scanner.db.get_segment(str(b))["start_ms"] == NOW
    assert scanner.db.snap_segment_boundaries("camera1", 100) == 0


def test_snapped_pair_produces_real_exact_clip(scanner):
    s = scanner.settings
    for start, color in [(NOW - 2000, "red"), (NOW, "blue")]:
        path = write_media(scanner, start)
        subprocess.run([
            s.ffmpeg_bin, "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
            f"color=c={color}:s=64x48:r=10:d=2", "-c:v", "libx264", "-preset", "ultrafast",
            "-g", "10", "-pix_fmt", "yuv420p", str(path),
        ], check=True, timeout=30)
        stamp = NOW // 1000 - 60
        os.utime(path, (stamp, stamp))
    sidecar(path, NOW + 8, age=10)
    assert scanner.scan_once()["boundaries_snapped"] == 1
    out = s.export_dir / "exact.mp4"
    start, end = run_clip(
        s, scanner.db, camera_id="camera1", start_ms=NOW - 1000, end_ms=NOW + 1000,
        exact=True, height=0, output_path=out, log_path=out.with_suffix(".log"), preset="veryfast", crf=28,
    )
    assert out.stat().st_size > 0
    assert abs(start - (NOW - 1000)) <= 100 and abs(end - (NOW + 1000)) <= 100
