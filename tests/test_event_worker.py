"""P0-05/06, P1-03/04, P2: real queue/DB/files, deterministic media completion."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import pytest

from app import db as database, worker
from app.media import MediaError
from _backend_helpers import NOW, event, export, segment


@pytest.fixture
def media_worker(backend_settings, backend_db, monkeypatch):
    # Keep range resolution real. Stub only the encoder and thumbnail extraction.
    monkeypatch.setattr(database, "now_ms", lambda: NOW)
    monkeypatch.setattr(worker, "now_ms", lambda: NOW)
    monkeypatch.setattr(worker, "run_clip", encode)
    monkeypatch.setattr(worker, "extract_thumbnail", lambda *args: args[-1].write_bytes(b"image"))
    monkeypatch.setattr(worker, "extract_thumbnail_from_segment", lambda *args: args[-1].write_bytes(b"fallback"))
    return worker.MediaWorker(backend_settings, backend_db, Mock())


def encode(*args, start_ms, end_ms, output_path, **kwargs):
    output_path.write_text(f"{start_ms}:{end_ms}", encoding="ascii")
    return start_ms, end_ms


def test_concurrent_ingest_and_metadata_only_updates(backend_db):
    db = backend_db
    data = dict(camera_id="camera1", external_id="alarm", start_ms=1000, end_ms=1700)
    barrier = Barrier(6, timeout=10)

    def submit(_):
        barrier.wait()
        return db.ingest_event(dict(data, caption="initial", model="one"))

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(submit, range(6)))
    assert sum(r["created"] for r in results) == 1
    assert len({r["id"] for r in results}) == db.count_events() == 1
    db.ingest_event(dict(data, caption_json='{"count": 1}'), {"caption_json"})
    row = db.ingest_event(dict(data, prompt_version="v2", model=None), {"prompt_version", "model"})["row"]
    assert row["caption"] == "initial" and row["caption_json"] == '{"count": 1}'
    assert row["model"] is None and row["prompt_version"] == "v2"
    assert row["revision"] == 1


def test_fifty_missing_events_cannot_starve_new_event(media_worker):
    w = media_worker
    db = w.db
    segment(db, w.settings, "new", 100_000, 110_000)
    old_ids = [event(db, f"old-{i}", 1000 + i, 2000 + i) for i in range(50)]
    event(db, "new", 101_000, 104_000)
    assert w._process_one_event()
    due = db.pending_events()
    assert len(due) == 51 and due[0]["id"] == "new"
    assert all(row["retry_count"] == 1 and row["next_retry_at_ms"] == NOW for row in due[1:])
    assert w._process_one_event()
    assert db.get_event("new")["clip_status"] == "ready"
    assert w._process_one_event()
    assert db.count_pending_events() == 0
    for name in old_ids:
        row = db.get_event(name)
        assert row["clip_status"] == row["thumbnail_status"] == "failed"
        assert row["retry_count"] == 2 and row["next_retry_at_ms"] is None
        assert row["failure_reason"].startswith("recording_missing:")


@pytest.mark.parametrize("confirmations", [1, 3])
def test_historical_gap_confirmation_count(media_worker, confirmations):
    w = media_worker
    w.settings = replace(w.settings, event_missing_confirmations=confirmations)
    segment(w.db, w.settings, "later", 5000, 7000)
    event(w.db, "e", 1000, 2000)
    for attempt in range(1, confirmations + 1):
        assert w._process_one_event()
        row = w.db.get_event("e")
        assert row["retry_count"] == attempt
        assert row["clip_status"] == ("failed" if attempt == confirmations else "pending")
    assert row["failure_reason"].startswith("recording_missing:")


def test_frontier_backoff_cap_due_time_and_completion(media_worker, monkeypatch):
    w = media_worker
    w.settings = replace(w.settings, event_retry_base_seconds=2, event_retry_max_seconds=5)
    segment(w.db, w.settings, "first", 1000, 12_000)
    event(w.db, "e", 10_000, 14_000)
    stamp = NOW
    monkeypatch.setattr(database, "now_ms", lambda: stamp)
    monkeypatch.setattr(worker, "now_ms", lambda: stamp)
    for count, delay in enumerate([2000, 4000, 5000], 1):
        assert w._process_one_event()
        row = w.db.get_event("e")
        assert row["clip_status"] == "pending" and row["clip_path"] is None
        assert row["failure_reason"].startswith("waiting_for_recording:")
        assert (row["retry_count"], row["last_attempt_ms"], row["next_retry_at_ms"]) == (count, stamp, stamp + delay)
        assert not w._process_one_event()
        stamp += delay
        assert not w.db.pending_events(at_ms=stamp - 1)
        assert w.db.pending_events(at_ms=stamp) == [row]
    segment(w.db, w.settings, "second", 12_000, 18_000)
    assert w._process_one_event()
    row = w.db.get_event("e")
    assert row["clip_status"] == row["thumbnail_status"] == "ready"
    assert Path(row["clip_path"]).read_bytes() == b"10000:14000"
    assert row["failure_reason"] is row["next_retry_at_ms"] is None
    assert row["retry_count"] == 0 and row["last_attempt_ms"] == stamp


@pytest.mark.parametrize("age,attempts,reason", [(10_000, 1, "waited 10s"), (0, 3, "3 attempts")])
def test_frontier_wait_is_bounded(media_worker, age, attempts, reason):
    w = media_worker
    w.settings = replace(w.settings, event_max_wait_seconds=10, event_max_retries=2)
    event(w.db, "e", 1000, 3000, created_at_ms=NOW - age)
    for _ in range(attempts):
        assert w._process_one_event()
    row = w.db.get_event("e")
    assert row["clip_status"] == row["thumbnail_status"] == "failed"
    assert row["failure_reason"].startswith("recording_missing_timeout:")
    assert reason in row["failure_reason"] and row["clip_error"]
    assert row["retry_count"] == attempts and row["next_retry_at_ms"] is None
    assert not w.db.pending_events()


@pytest.mark.parametrize("stage", ["clip", "thumbnail"])
def test_correction_during_generation_discards_stale_result(media_worker, monkeypatch, stage):
    w = media_worker
    segment(w.db, w.settings, "video", 1000, 20_000)
    event(w.db, "e", 1000, 3000, retry_count=2, failure_reason="previous wait", last_attempt_ms=NOW - 5)
    calls, published = [], []
    real_replace = worker.os.replace

    def publish(src, dst):
        published.append((src, dst))
        real_replace(src, dst)

    def correct():
        w.db.ingest_event(dict(camera_id="camera1", external_id="e", start_ms=9000, end_ms=13_000))

    def clip(*args, **kwargs):
        result = encode(*args, **kwargs)
        calls.append((result, kwargs["output_path"]))
        if stage == "clip" and len(calls) == 1:
            correct()
        return result

    def thumbnail(settings, source, offset_ms, path):
        path.write_bytes(source.read_bytes())
        if stage == "thumbnail" and len(calls) == 1:
            correct()

    monkeypatch.setattr(worker, "run_clip", clip)
    monkeypatch.setattr(worker, "extract_thumbnail", thumbnail)
    monkeypatch.setattr(worker.os, "replace", publish)
    assert w._process_one_event()
    row = w.db.get_event("e")
    assert row["revision"] == 2 and row["retry_count"] == 0
    assert row["last_attempt_ms"] is row["failure_reason"] is row["next_retry_at_ms"] is None
    assert row["clip_status"] == row["thumbnail_status"] == "pending"
    assert row["clip_path"] is row["thumbnail_path"] is None
    assert len(published) == (1 if stage == "thumbnail" else 0)
    assert not list(w.settings.event_dir.rglob(".tmp-*"))
    assert not w.db.commit_event_clip("e", 1, {"clip_status": "ready"})
    assert not w.db.commit_event_thumbnail("e", 1, {"thumbnail_status": "ready"})
    assert w._process_one_event()
    row = w.db.get_event("e")
    assert row["clip_status"] == row["thumbnail_status"] == "ready"
    assert [t for t, _ in calls] == [(1000, 3000), (9000, 13_000)]
    assert calls[0][1] != calls[1][1]
    assert (row["clip_start_ms"], row["clip_end_ms"]) == (9000, 13_000)
    assert [dst for _, dst in published[-2:]] == [Path(row["clip_path"]), Path(row["thumbnail_path"])]
    for src, dst in published[-2:]:
        assert src.parent == dst.parent and src.name.startswith(".tmp-") and not src.exists()
        assert dst.read_bytes() == b"9000:13000"


def test_old_encoder_cannot_overwrite_already_published_new_revision(media_worker, monkeypatch):
    w = media_worker
    segment(w.db, w.settings, "video", 1000, 20_000)
    event(w.db, "e", 1000, 3000)
    final = w.settings.event_dir / "clips" / "e.mp4"

    def finish_old(*args, **kwargs):
        result = encode(*args, **kwargs)
        # A corrected result was published before the old encoder returned.
        w.db.ingest_event(dict(camera_id="camera1", external_id="e", start_ms=9000, end_ms=13_000))
        final.write_bytes(b"new version")
        w.db.commit_event_clip("e", 2, {"clip_path": str(final), "clip_status": "ready"})
        return result

    monkeypatch.setattr(worker, "run_clip", finish_old)
    assert w._process_one_event()
    row = w.db.get_event("e")
    assert (row["revision"], row["clip_status"], row["clip_path"]) == (2, "ready", str(final))
    assert (row["clip_start_ms"], row["clip_end_ms"]) == (9000, 13_000)
    assert final.read_bytes() == b"new version"
    assert not list(final.parent.glob(".tmp-*"))


@pytest.mark.parametrize("short", [True, False], ids=["short-output", "encoder-error"])
def test_bad_output_never_becomes_ready(media_worker, monkeypatch, short):
    w = media_worker
    segment(w.db, w.settings, "video", 1000, 20_000)
    event(w.db, "e", 10_000, 14_000)

    def broken(*args, output_path, **kwargs):
        output_path.write_bytes(b"partial")
        if short:
            return 10_000, 12_000
        raise MediaError("encoder failed")

    monkeypatch.setattr(worker, "run_clip", broken)
    assert w._process_one_event()
    if short:
        assert w.db.get_event("e")["clip_status"] == "pending"
        assert w._process_one_event()
    row = w.db.get_event("e")
    assert row["clip_status"] == "failed" and row["clip_path"] is None
    assert not list(w.settings.event_dir.rglob("*.mp4"))
    if short:
        assert "does not cover" in row["failure_reason"]
    else:
        assert "processing_failed: clip: encoder failed" in row["failure_reason"]
        assert Path(row["thumbnail_path"]).read_bytes() == b"fallback"


def test_scheduler_alternates_and_persists_actual_export_times(media_worker, monkeypatch):
    w = media_worker
    segment(w.db, w.settings, "video", 1000, 20_000)
    for i in range(4):
        export(w.db, f"job{i}", 3000, 6000, created_at_ms=NOW + i)
        event(w.db, f"e{i}", 5000 + i, 7000 + i)
    kinds = []

    def track(*args, **kwargs):
        start, end = encode(*args, **kwargs)
        if kwargs["output_path"].parent == w.settings.export_dir:
            kinds.append("export")
            return start - 700, end + 100
        kinds.append("event")
        return start, end

    monkeypatch.setattr(worker, "run_clip", track)
    # Exercise the real scheduling loop synchronously with a hard iteration limit.
    monkeypatch.setattr(w._stop, "is_set", Mock(side_effect=[False] * 8 + [True]))
    monkeypatch.setattr(w._stop, "wait", Mock())
    monkeypatch.setattr(w._wake, "wait", Mock())
    w._run()
    assert kinds == ["event", "export"] * 4
    assert w.db.count_pending_events() == w.db.count_pending_exports() == 0
    for i in range(4):
        row = w.db.get_export_job(f"job{i}")
        assert row["status"] == "done" and row["progress"] == 1
        assert (row["start_ms"], row["end_ms"]) == (3000, 6000)
        assert (row["actual_start_ms"], row["actual_end_ms"]) == (2300, 6100)


@pytest.mark.parametrize("mode", ["exact", "copy"], ids=["transcode", "stream-copy"])
@pytest.mark.parametrize("layout", ["tail", "head", "middle"])
def test_event_never_ready_when_source_has_any_gap(media_worker, monkeypatch, mode, layout):
    """Review R3: event completeness is independent of the encoding mode."""
    w = media_worker
    w.settings = replace(w.settings, event_clip_mode=mode)
    if layout == "tail":
        segment(w.db, w.settings, "a", 8000, 12000)
        event(w.db, "e", 10000, 12200)
    elif layout == "head":
        segment(w.db, w.settings, "a", 10000, 13000)
        event(w.db, "e", 9000, 12000)
    else:
        segment(w.db, w.settings, "a", 8000, 11000)
        segment(w.db, w.settings, "b", 11500, 13000)
        event(w.db, "e", 10000, 12500)
    calls = []
    monkeypatch.setattr(
        worker, "run_clip", lambda *args, **kwargs: calls.append(1) or encode(*args, **kwargs)
    )
    assert w._process_one_event()
    row = w.db.get_event("e")
    assert row["clip_status"] != "ready" and row["clip_path"] is None
    assert not calls


def test_event_clip_mode_controls_exact_transcode(media_worker, monkeypatch):
    """Playback clips default to stream-copy; exact is an explicit mode."""
    w = media_worker
    segment(w.db, w.settings, "a", 1000, 6000)
    event(w.db, "e", 2000, 4000)
    seen = []

    def clip(*args, **kwargs):
        seen.append(kwargs["exact"])
        return encode(*args, **kwargs)

    monkeypatch.setattr(worker, "run_clip", clip)
    w.settings = replace(w.settings, event_clip_mode="copy")
    assert w._process_one_event()
    assert seen == [False]

    monkeypatch.setattr(worker, "run_clip", clip)
    event(w.db, "e2", 2000, 4000)
    w.settings = replace(w.settings, event_clip_mode="exact")
    assert w._process_one_event()
    assert seen[-1] is True


def test_unparseable_clip_times_are_not_backfilled(media_worker, monkeypatch):
    """Review R3: bad encoder results must not be published as requested times."""
    w = media_worker
    segment(w.db, w.settings, "video", 8000, 12000)
    event(w.db, "e", 10000, 12000)

    def bad(*args, output_path, **kwargs):
        output_path.write_bytes(b"partial")
        return "bad", "bad"

    monkeypatch.setattr(worker, "run_clip", bad)
    assert w._process_one_event()
    row = w.db.get_event("e")
    assert row["clip_status"] == "failed" and row["clip_path"] is None
    assert "unparseable" in (row["failure_reason"] or "")
    assert not list(w.settings.event_dir.rglob(".tmp-*"))


def test_short_output_beyond_frame_rounding_is_not_ready(media_worker, monkeypatch):
    """Review R3: 200 ms short is beyond two frames at 20 fps."""
    w = media_worker
    source = segment(w.db, w.settings, "video", 8000, 12000)
    row = w.db.get_segment(str(source))
    row["fps"] = 20.0
    w.db.upsert_segment(row)
    event(w.db, "e", 10000, 12000)

    def short(*args, output_path, **kwargs):
        output_path.write_bytes(b"partial")
        return 10000, 11800

    monkeypatch.setattr(worker, "run_clip", short)
    assert w._process_one_event()
    row = w.db.get_event("e")
    assert row["clip_status"] != "ready" and row["clip_path"] is None
