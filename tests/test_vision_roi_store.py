"""Tests for versioned calibration storage, rollback and reference frames."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
from datetime import datetime, timezone

import cv2
import numpy as np
import pytest

from tools.camera_watch import roi_store
from tools.camera_watch.roi_store import (
    ConfigCorruptError,
    ConfigNotFoundError,
    ConfigWriteError,
    RoiStore,
    RoiStoreError,
    ReferenceFrameError,
    validate_config,
)

FIXED_NOW = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
BED_A = [0.1, 0.2, 0.5, 0.8]
BED_B = [0.12, 0.22, 0.52, 0.82]
DOOR = [0.7, 0.1, 0.9, 0.4]


def make_store(tmp_path, **kwargs):
    return RoiStore(
        tmp_path / "camera.json",
        now=lambda: FIXED_NOW,
        **kwargs,
    )


def save(store, bed=BED_A, door=DOOR, confidence=0.9, **kwargs):
    return store.save_calibration(
        bed_roi=bed,
        door_roi=door,
        confidence=confidence,
        operator=kwargs.pop("operator", "manual"),
        source=kwargs.pop("source", "test"),
        **kwargs,
    )


def sample_image(shape=(120, 160, 3), seed=3):
    rng = np.random.default_rng(seed)
    return rng.integers(0, 255, shape, dtype=np.uint8)


def test_missing_config_is_reported_but_reading_does_not_create_files(tmp_path):
    store = make_store(tmp_path)
    assert store.exists() is False
    with pytest.raises(ConfigNotFoundError):
        store.load()
    assert store.current is None
    assert store.current_version == 0
    assert not (tmp_path / "camera.json").exists()


def test_first_save_creates_version_one_with_fixed_timestamp(tmp_path):
    store = make_store(tmp_path, camera_id="front-door")
    entry = save(store)
    assert entry["version"] == 1
    assert entry["bed_roi"] == BED_A
    assert entry["door_roi"] == DOOR
    assert entry["confidence"] == 0.9
    assert entry["operator"] == "manual"
    assert entry["source"] == "test"
    assert entry["created_at"] == "2026-12-23T12:00:00Z"
    assert entry["reference"] is None
    assert entry["homography"] is None
    data = json.loads((tmp_path / "camera.json").read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert data["camera_id"] == "front-door"
    assert data["current_version"] == 1
    assert data["current"] == entry
    assert data["history"] == []


def test_versions_increment_and_old_current_moves_to_history(tmp_path):
    store = make_store(tmp_path)
    first = save(store, bed=BED_A)
    second = save(store, bed=BED_B, confidence=0.8)
    third = save(store, bed=[0.2, 0.25, 0.6, 0.85], confidence=0.7)
    assert [first["version"], second["version"], third["version"]] == [1, 2, 3]
    data = json.loads((tmp_path / "camera.json").read_text(encoding="utf-8"))
    assert data["current_version"] == 3
    assert data["current"]["version"] == 3
    assert [item["version"] for item in data["history"]] == [1, 2]
    assert data["history"][0]["bed_roi"] == BED_A
    assert data["history"][1]["bed_roi"] == BED_B
    # A fresh store sees the same data.
    reopened = RoiStore(tmp_path / "camera.json")
    assert reopened.current_version == 3
    assert reopened.current["bed_roi"] == [0.2, 0.25, 0.6, 0.85]


def test_history_is_capped_but_rollback_target_remains_new_version(tmp_path):
    store = make_store(tmp_path, max_history=2)
    beds = [
        [0.1, 0.2, 0.5, 0.8],
        [0.11, 0.2, 0.51, 0.8],
        [0.12, 0.2, 0.52, 0.8],
        [0.13, 0.2, 0.53, 0.8],
    ]
    for bed in beds:
        save(store, bed=bed)
    data = json.loads((tmp_path / "camera.json").read_text(encoding="utf-8"))
    assert data["current_version"] == 4
    assert [item["version"] for item in data["history"]] == [2, 3]
    rolled = store.rollback(2)
    assert rolled["version"] == 5
    assert rolled["operator"] == "rollback"
    assert rolled["bed_roi"] == beds[1]
    assert rolled["notes"] == "rollback to version 2"
    data = json.loads((tmp_path / "camera.json").read_text(encoding="utf-8"))
    assert [item["version"] for item in data["history"]] == [3, 4]
    # The rollback itself is never deleted from the history.
    assert store.rollback(4)["version"] == 6
    with pytest.raises(RoiStoreError):
        store.rollback(1)  # was trimmed from history


def test_rollback_of_current_version_still_creates_a_new_version(tmp_path):
    store = make_store(tmp_path)
    save(store)
    save(store, bed=BED_B)
    rolled = store.rollback(2)
    assert rolled["version"] == 3
    assert rolled["bed_roi"] == BED_B
    assert store.current_version == 3
    with pytest.raises(RoiStoreError):
        store.rollback(999)
    with pytest.raises(RoiStoreError):
        store.rollback(True)


def test_atomic_write_failure_leaves_previous_file_and_no_temp_files(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    save(store, bed=BED_A)
    before = (tmp_path / "camera.json").read_bytes()
    before_current = store.current.copy()

    def fail_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr("tools.camera_watch.roi_store.os.replace", fail_replace)
    with pytest.raises(ConfigWriteError):
        save(store, bed=BED_B)
    assert (tmp_path / "camera.json").read_bytes() == before
    assert store.current == before_current
    assert store.current_version == 1
    assert list(tmp_path.glob(".*.tmp")) == []
    # The store still works after the injected failure.
    monkeypatch.undo()
    save(store, bed=BED_B)
    assert store.current_version == 2


def test_corrupt_config_is_reported_and_never_silently_overwritten(tmp_path):
    path = tmp_path / "camera.json"
    path.write_text("{ not valid json", encoding="utf-8")
    store = make_store(tmp_path)
    with pytest.raises(ConfigCorruptError):
        store.load()
    with pytest.raises(ConfigCorruptError):
        save(store)
    assert path.read_text(encoding="utf-8") == "{ not valid json"


def test_schema_validation_rejects_wrong_schema_missing_current_and_bad_history(tmp_path):
    path = tmp_path / "camera.json"
    base = {
        "schema_version": 1,
        "camera_id": "camera-1",
        "current_version": 1,
        "current": {
            "version": 1,
            "bed_roi": BED_A,
            "door_roi": DOOR,
            "confidence": 0.9,
            "operator": "manual",
            "source": "test",
            "created_at": "2026-12-23T12:00:00Z",
            "reference": None,
            "homography": None,
            "notes": "",
        },
        "history": [],
    }
    path.write_text(json.dumps({**base, "schema_version": 9}), encoding="utf-8")
    with pytest.raises(ConfigCorruptError):
        make_store(tmp_path).load()

    missing_current = {**base, "current": None}
    path.write_text(json.dumps(missing_current), encoding="utf-8")
    with pytest.raises(ConfigCorruptError):
        make_store(tmp_path).load()

    bad_history = {**base, "history": [base["current"]]}
    path.write_text(json.dumps(bad_history), encoding="utf-8")
    with pytest.raises(ConfigCorruptError):
        make_store(tmp_path).load()

    path.write_text(json.dumps(base), encoding="utf-8")
    assert validate_config(base)["current_version"] == 1


def test_invalid_roi_or_confidence_is_rejected_without_writing(tmp_path):
    store = make_store(tmp_path)
    save(store, bed=BED_A)
    before = (tmp_path / "camera.json").read_bytes()
    with pytest.raises(ConfigWriteError):
        save(store, bed=[0.0, 0.0, 0.05, 0.05])  # bed area too small
    with pytest.raises(ConfigWriteError):
        save(store, bed=BED_A, door=[0.2, 0.2, 0.6, 0.6])  # overlaps the bed
    with pytest.raises(ConfigWriteError):
        save(store, bed=BED_A, confidence=1.5)
    with pytest.raises(ConfigWriteError):
        save(store, bed=BED_A, operator="")
    with pytest.raises(ConfigWriteError):
        save(store, bed=BED_A, reference={"path": "x.jpg"})  # missing sha256
    assert (tmp_path / "camera.json").read_bytes() == before
    assert store.current_version == 1


def test_new_store_cannot_overwrite_unvalidated_config_via_write_config(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(ConfigWriteError):
        store.write_config({"schema_version": 1})
    assert not (tmp_path / "camera.json").exists()


def test_save_reference_frame_is_unique_hashed_and_relative(tmp_path):
    store = make_store(tmp_path)
    image = sample_image()
    first = store.save_reference_frame(image, lighting="day")
    second = store.save_reference_frame(image, lighting="night")
    assert first["path"].startswith("refs/ref_20261223_120000_")
    assert first["path"].endswith(".jpg")
    assert second["path"].startswith("refs/ref_20261223_120000_")
    assert first["path"] != second["path"]
    first_path = tmp_path / first["path"]
    second_path = tmp_path / second["path"]
    assert first_path.is_file() and second_path.is_file()
    assert first["sha256"] == hashlib.sha256(first_path.read_bytes()).hexdigest()
    assert second["sha256"] == hashlib.sha256(second_path.read_bytes()).hexdigest()
    assert first["lighting"] == "day"
    assert first["sha256"] != second["sha256"] or first_path.read_bytes() == second_path.read_bytes()
    decoded = cv2.imdecode(np.frombuffer(first_path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    assert decoded.shape == image.shape


def test_save_reference_accepts_jpeg_and_png_bytes_and_rejects_garbage(tmp_path):
    store = make_store(tmp_path)
    image = sample_image((60, 80, 3))
    ok, jpeg = cv2.imencode(".jpg", image)
    assert ok
    saved = store.save_reference_frame(jpeg.tobytes(), lighting="day")
    assert (tmp_path / saved["path"]).is_file()
    ok, png = cv2.imencode(".png", image)
    assert ok
    saved_png = store.save_reference_frame(
        png.tobytes(), lighting="day", extension=".png"
    )
    assert saved_png["path"].endswith(".png")
    with pytest.raises(ReferenceFrameError):
        store.save_reference_frame(b"not-an-image")
    with pytest.raises(ReferenceFrameError):
        store.save_reference_frame(b"", extension=".jpg")
    with pytest.raises(ReferenceFrameError):
        store.save_reference_frame(image, extension=".gif")
    with pytest.raises(ReferenceFrameError):
        store.save_reference_frame(np.zeros((0, 0, 3), dtype=np.uint8))


def test_reference_dir_override_and_config_specified_directory(tmp_path):
    nested = tmp_path / "data"
    store = make_store(nested, reference_dir=nested / "night")
    saved = store.save_reference_frame(sample_image(), lighting="night")
    assert saved["path"].startswith("night/")
    assert (nested / saved["path"]).is_file()
    # Saving a version persists the explicitly configured reference directory
    # so a later process keeps using the same place for new reference frames.
    entry = save(store)
    assert entry["version"] == 1
    data = json.loads((nested / "camera.json").read_text(encoding="utf-8"))
    assert data["reference_dir"] == "night"
    reopened = RoiStore(nested / "camera.json")
    assert reopened.reference_dir() == nested / "night"

    store2 = make_store(tmp_path)
    store2.write_config(
        {
            "schema_version": 1,
            "camera_id": "camera-1",
            "current_version": 0,
            "current": None,
            "history": [],
            "reference_dir": "images",
        }
    )
    reopened = RoiStore(tmp_path / "camera.json")
    assert reopened.reference_dir() == tmp_path / "images"


def test_reference_paths_cannot_escape_via_parent_segments(tmp_path):
    store = make_store(tmp_path)
    image = sample_image()
    saved = store.save_reference_frame(image)
    assert store.resolve_reference_path(saved["path"]) == (tmp_path / saved["path"]).resolve()
    absolute = tmp_path / "elsewhere.jpg"
    assert store.resolve_reference_path(absolute) == absolute
    with pytest.raises(ReferenceFrameError):
        store.resolve_reference_path("../outside.jpg")
    with pytest.raises(ReferenceFrameError):
        store.resolve_reference_path("")
    with pytest.raises(ReferenceFrameError):
        store.resolve_reference_path(123)


def test_relative_reference_dir_is_contained_and_symlinks_cannot_escape(tmp_path):
    store = RoiStore(tmp_path / "camera.json")
    with pytest.raises(ConfigWriteError):
        store.write_config(
            {
                "schema_version": 1,
                "camera_id": "camera-1",
                "current_version": 0,
                "current": None,
                "history": [],
                "reference_dir": "../outside",
            }
        )
    (tmp_path / "camera.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "camera_id": "camera-1",
                "current_version": 0,
                "current": None,
                "history": [],
                "reference_dir": "../outside",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigCorruptError):
        RoiStore(tmp_path / "camera.json").load()

    # A relative/default directory replaced by a symlink to outside must not
    # silently receive reference frames.
    data = tmp_path / "data"
    data.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    if hasattr(os, "symlink"):
        try:
            os.symlink(outside, data / "refs", target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation is not permitted on this platform")
    else:  # pragma: no cover
        pytest.skip("symlinks are unavailable")
    store = RoiStore(data / "camera.json")
    with pytest.raises(ReferenceFrameError):
        store.save_reference_frame(sample_image())
    assert list(outside.glob("ref_*")) == []


def test_explicit_absolute_reference_dir_is_trusted(tmp_path):
    outside = tmp_path / "outside-refs"
    store = RoiStore(tmp_path / "store" / "camera.json", reference_dir=outside)
    saved = store.save_reference_frame(sample_image())
    target = outside / os.path.basename(saved["path"])
    assert target.is_file()
    assert pathlib.Path(saved["path"]).resolve() == target.resolve()


def test_write_config_refuses_corruption_regression_gaps_and_history_loss(tmp_path):
    store = make_store(tmp_path)
    save(store)
    path = tmp_path / "camera.json"
    existing = json.loads(path.read_text(encoding="utf-8"))
    before = path.read_bytes()

    # Same version with different content = stale snapshot.
    stale = copy.deepcopy(existing)
    stale["current"]["bed_roi"] = [0.2, 0.25, 0.6, 0.85]
    with pytest.raises(ConfigWriteError):
        store.write_config(stale)
    assert path.read_bytes() == before

    # Same version, identical content is an idempotent no-op.
    assert store.write_config(copy.deepcopy(existing))["current_version"] == 1

    # Lower version = regression.
    default = {
        "schema_version": 1,
        "camera_id": "camera-1",
        "current_version": 0,
        "current": None,
        "history": [],
    }
    with pytest.raises(ConfigWriteError):
        store.write_config(default)
    assert path.read_bytes() == before

    # A version gap is refused.
    gap = copy.deepcopy(existing)
    gap["current_version"] = 3
    gap["current"]["version"] = 3
    gap["history"] = [existing["current"]]
    with pytest.raises(ConfigWriteError):
        store.write_config(gap)
    assert path.read_bytes() == before

    # Dropping the on-disk current version from history is refused.
    lossy = copy.deepcopy(existing)
    lossy["current_version"] = 2
    lossy["current"]["version"] = 2
    lossy["history"] = []
    with pytest.raises(ConfigWriteError):
        store.write_config(lossy)
    assert path.read_bytes() == before

    # A corrupt disk file is never overwritten by a cached instance.
    path.write_text("{ broken", encoding="utf-8")
    corrupt_bytes = path.read_bytes()
    valid_next = copy.deepcopy(existing)
    valid_next["current_version"] = 2
    valid_next["current"]["version"] = 2
    valid_next["history"] = [existing["current"]]
    with pytest.raises(ConfigCorruptError):
        store.write_config(valid_next)
    assert path.read_bytes() == corrupt_bytes


def test_write_config_requires_exact_history_and_rejects_forged_entries(tmp_path):
    store = make_store(tmp_path)
    save(store, bed=BED_A)
    path = tmp_path / "camera.json"
    disk = json.loads(path.read_text(encoding="utf-8"))
    original = disk["current"]
    before = path.read_bytes()

    candidate_v2 = copy.deepcopy(disk)
    candidate_v2["current_version"] = 2
    candidate_v2["current"]["version"] = 2
    candidate_v2["current"]["bed_roi"] = BED_B

    # A forged v1 entry with a different ROI must not be accepted even though
    # its version number still appears in history.
    forged = copy.deepcopy(candidate_v2)
    forged_history_entry = copy.deepcopy(original)
    forged_history_entry["bed_roi"] = [0.10, 0.25, 0.60, 0.75]
    forged["history"] = [forged_history_entry]
    with pytest.raises(ConfigWriteError):
        store.write_config(forged)
    assert path.read_bytes() == before

    # Omitting history that is still inside the retention window is refused.
    missing = copy.deepcopy(candidate_v2)
    missing["history"] = []
    with pytest.raises(ConfigWriteError):
        store.write_config(missing)
    assert path.read_bytes() == before

    # The exact expected history (old current appended) is accepted.
    correct = copy.deepcopy(candidate_v2)
    correct["history"] = [copy.deepcopy(original)]
    written = store.write_config(correct)
    assert written["current_version"] == 2
    assert written["history"] == [original]
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["history"][0]["bed_roi"] == BED_A


def test_write_config_honours_max_history_and_rejects_bad_truncation(tmp_path):
    store = make_store(tmp_path, max_history=2)
    for bed in (
        [0.10, 0.20, 0.50, 0.80],
        [0.11, 0.20, 0.51, 0.80],
        [0.12, 0.20, 0.52, 0.80],
    ):
        save(store, bed=bed)
    path = tmp_path / "camera.json"
    disk = json.loads(path.read_text(encoding="utf-8"))
    assert [entry["version"] for entry in disk["history"]] == [1, 2]
    assert disk["current_version"] == 3

    candidate = copy.deepcopy(disk)
    candidate["current_version"] = 4
    candidate["current"]["version"] = 4
    candidate["current"]["bed_roi"] = [0.13, 0.20, 0.53, 0.80]

    # Neither keeping the whole old history nor dropping a still-retained
    # entry (v2) matches the required append+truncate result [v2, v3].
    for history in ([disk["history"][0], disk["history"][1], disk["current"]],
                    [disk["history"][0], disk["current"]],
                    [disk["history"][1]]):
        bad = copy.deepcopy(candidate)
        bad["history"] = copy.deepcopy(history)
        with pytest.raises(ConfigWriteError):
            store.write_config(bad)

    expected = [copy.deepcopy(disk["history"][1]), copy.deepcopy(disk["current"])]
    good = copy.deepcopy(candidate)
    good["history"] = copy.deepcopy(expected)
    written = store.write_config(good)
    assert written["current_version"] == 4
    assert written["history"] == expected
    assert [entry["version"] for entry in written["history"]] == [2, 3]
    # Normal save_calibration keeps the same history invariant after this
    # whole-file replacement.
    next_entry = save(store, bed=[0.14, 0.20, 0.54, 0.80])
    assert next_entry["version"] == 5
    final = json.loads(path.read_text(encoding="utf-8"))
    assert [entry["version"] for entry in final["history"]] == [3, 4]


def test_stale_cached_store_reloads_disk_and_preserves_external_newer_version(tmp_path):
    store_a = make_store(tmp_path)
    save(store_a, bed=[0.1, 0.2, 0.5, 0.8])  # v1
    assert store_a.current_version == 1  # populate cache

    store_b = make_store(tmp_path)
    save(store_b, bed=[0.11, 0.2, 0.51, 0.8])  # external v2
    assert store_b.current_version == 2

    # store_a still had v1 cached, but its write must not clobber v2.
    new_entry = save(store_a, bed=[0.12, 0.2, 0.52, 0.8])
    assert new_entry["version"] == 3
    data = json.loads((tmp_path / "camera.json").read_text(encoding="utf-8"))
    assert data["current_version"] == 3
    assert [entry["version"] for entry in data["history"]] == [1, 2]
    assert data["history"][1]["bed_roi"] == [0.11, 0.2, 0.51, 0.8]

    # External corruption after a read is reported on the next write, and the
    # corrupt bytes are left untouched.
    (tmp_path / "camera.json").write_text("{ not json", encoding="utf-8")
    corrupt = (tmp_path / "camera.json").read_bytes()
    with pytest.raises(ConfigCorruptError):
        save(store_a, bed=[0.13, 0.2, 0.53, 0.8])
    assert (tmp_path / "camera.json").read_bytes() == corrupt


def test_remove_unreferenced_reference_is_conservative(tmp_path):
    store = make_store(tmp_path)
    referenced = store.save_reference_frame(sample_image(seed=1), lighting="day")
    save(store, reference=referenced)
    assert store.remove_unreferenced_reference(referenced) is False
    assert (tmp_path / referenced["path"]).is_file()

    orphan = store.save_reference_frame(sample_image(seed=2), lighting="night")
    assert store.remove_unreferenced_reference(orphan) is True
    assert not (tmp_path / orphan["path"]).exists()
    assert store.remove_unreferenced_reference(orphan) is False

    other = store.save_reference_frame(sample_image(seed=3), lighting="day")
    wrong_hash = {**other, "sha256": "0" * 64}
    assert store.remove_unreferenced_reference(wrong_hash) is False
    assert (tmp_path / other["path"]).is_file()


def test_png_reference_bytes_require_png_signature(tmp_path):
    store = make_store(tmp_path)
    image = sample_image((40, 50, 3))
    ok, png = cv2.imencode(".png", image)
    assert ok
    saved = store.save_reference_frame(png.tobytes(), extension=".png")
    assert saved["path"].endswith(".png")
    with pytest.raises(ReferenceFrameError):
        store.save_reference_frame(b"not a png at all", extension=".png")


def test_created_at_is_validated_as_iso_utc(tmp_path):
    path = tmp_path / "camera.json"
    base = {
        "schema_version": 1,
        "camera_id": "camera-1",
        "current_version": 1,
        "current": {
            "version": 1,
            "bed_roi": BED_A,
            "door_roi": DOOR,
            "confidence": 0.9,
            "operator": "manual",
            "source": "test",
            "created_at": "yesterday",
            "reference": None,
            "homography": None,
            "notes": "",
        },
        "history": [],
    }
    path.write_text(json.dumps(base), encoding="utf-8")
    with pytest.raises(ConfigCorruptError):
        make_store(tmp_path).load()
    base["current"]["created_at"] = "2026-13-40T99:99:99Z"
    path.write_text(json.dumps(base), encoding="utf-8")
    with pytest.raises(ConfigCorruptError):
        make_store(tmp_path).load()
    base["current"]["created_at"] = "2026-12-23T12:00:00Z"
    path.write_text(json.dumps(base), encoding="utf-8")
    assert make_store(tmp_path).current["created_at"] == "2026-12-23T12:00:00Z"


def test_rollback_reference_image_stays_readable(tmp_path):
    store = make_store(tmp_path)
    ref_one = store.save_reference_frame(sample_image(seed=1), lighting="day")
    save(store, bed=BED_A, reference=ref_one)
    ref_two = store.save_reference_frame(sample_image(seed=2), lighting="night")
    save(store, bed=BED_B, reference=ref_two)
    rolled = store.rollback(1)
    assert rolled["version"] == 3
    assert rolled["reference"] == ref_one
    assert rolled["reference"]["sha256"] == hashlib.sha256(
        (tmp_path / ref_one["path"]).read_bytes()
    ).hexdigest()
    assert store.current["reference"] == ref_one
    assert (tmp_path / ref_one["path"]).is_file()


def test_reference_metadata_is_stored_in_the_version(tmp_path):
    store = make_store(tmp_path)
    reference = store.save_reference_frame(sample_image(), lighting="day")
    entry = save(store, reference=reference)
    assert entry["reference"] == reference
    assert store.current["reference"] == reference
    assert (tmp_path / reference["path"]).is_file()
    # History keeps the reference of the old version as well.
    second_ref = store.save_reference_frame(sample_image(), lighting="night")
    save(store, reference=second_ref, bed=BED_B)
    data = json.loads((tmp_path / "camera.json").read_text(encoding="utf-8"))
    assert data["history"][0]["reference"] == reference
    assert data["current"]["reference"] == second_ref
