"""Small real SQLite/file fixtures shared by backend tests."""

NOW = 1_735_689_600_000  # 2025-01-01 00:00 UTC
DAY = 86_400_000


def segment(db, settings, name, start, end, *, status="available", size=64):
    path = settings.record_camera_dir / f"{name}.mp4"
    path.write_bytes(b"x" * size)
    db.upsert_segment({
        "camera_id": settings.camera_id, "path": str(path), "start_ms": start,
        "end_ms": end, "duration_ms": end - start, "size_bytes": size,
        "mtime_ns": path.stat().st_mtime_ns, "status": status,
    })
    return path


def event(db, name, start, end, **fields):
    return db.insert_event({
        "camera_id": "camera1", "id": name, "external_id": name,
        "start_ms": start, "end_ms": end, **fields,
    })


def export(db, name, start, end, **fields):
    return db.create_export_job({
        "camera_id": "camera1", "id": name, "start_ms": start, "end_ms": end, **fields,
    })
