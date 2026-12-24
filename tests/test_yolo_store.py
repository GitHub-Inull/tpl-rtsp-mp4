"""Calibration store schema, atomic writes, pending/confirm and reference safety."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_yolo_helpers import BED, OTHER, PERSON, FakeClock, make_frame, make_settings, make_store
from tools.yolo_monitor.calibration_store import (
    CalibrationStore,
    ConfigCorruptError,
    ConfigWriteError,
    PendingMissingError,
    ProposalConflictError,
    ProposalMismatchError,
    ReferenceError,
    StoreError,
)
from tools.yolo_monitor.rois import RoiValidationError, YoloRoiLimits


def _ref(store, data: bytes = b"test-reference-frame"):
    return store.save_reference(data)


def test_default_schema_has_no_door_and_auto_is_off(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    snapshot = store.snapshot()
    assert snapshot["schema_version"] == 1
    assert snapshot["camera_id"] == "camera2"
    assert snapshot["auto_recalibrate"] is False
    assert snapshot["current"] is None
    assert snapshot["pending"] is None
    assert snapshot["history"] == []
    assert "door_roi" not in json.dumps(snapshot)


def test_manual_apply_is_immediate_with_reference_history_and_actor(tmp_path):
    settings = make_settings(tmp_path)
    clock = FakeClock()
    store = make_store(tmp_path, settings, clock)
    ref = store.save_reference(b"first-reference-frame")
    first = store.apply_manual(BED, PERSON, None, actor="web", reference=ref)
    assert first["version"] == 1
    assert first["source"] == "manual"
    assert first["confirmed_by"] == "web"
    assert first["last_operator"] == "web"
    assert first["confirmed_at"] == "2026-01-02T03:04:05Z"
    assert first["other_person_roi"] is None
    assert first["reference"]["sha256"]
    assert store.current["bed_roi"] == BED
    assert store.pending is None

    clock.advance(1)
    ref2 = store.save_reference(b"second-reference-frame")
    second = store.apply_manual(BED, PERSON, OTHER, actor="operator2", reference=ref2)
    assert second["version"] == 2
    assert second["other_person_roi"] == OTHER
    assert [entry["version"] for entry in store.snapshot()["history"]] == [1]
    assert Path(settings.store).is_file()


def test_manual_validation_rejects_bad_geometry_and_door_without_writing(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    with pytest.raises(RoiValidationError):
        store.apply_manual(BED, [0.0, 0.0, 0.0, 0.1], None, actor="web", reference=None)
    with pytest.raises(RoiValidationError):
        store.apply_manual([0.4, 0.4, 0.5, 0.5], [0.4, 0.4, 0.5, 0.5], None, actor="web", reference=None)
    with pytest.raises(RoiValidationError):
        store.apply_manual(BED, PERSON, PERSON, actor="web", reference=None)
    with pytest.raises(RoiValidationError):
        store.apply_manual(BED, PERSON, BED, actor="web", reference=None)
    with pytest.raises(ValueError):
        store.apply_manual([float("nan"), 0, 1, 1], PERSON, None, actor="web", reference=None)
    with pytest.raises(ValueError):
        store.apply_manual(BED, PERSON, None, actor="bad actor with spaces!", reference=None)
    assert not Path(settings.store).exists()
    assert store.current is None


def test_propose_api_only_creates_pending_and_confirm_applies_version(tmp_path):
    settings = make_settings(tmp_path)
    clock = FakeClock()
    store = make_store(tmp_path, settings, clock)
    ref = store.save_reference(b"reference")
    pending = store.propose(
        BED,
        PERSON,
        OTHER,
        confidence=0.8,
        source="api",
        actor="api",
        reference=ref,
        expected_base_version=0,
        expected_auto_generation=0,
    )
    assert pending["version"] == 1
    assert pending["proposal_id"]
    assert pending["base_version"] == 0
    assert pending["auto_generation"] == 0
    assert pending["confirmed_by"] is None
    assert pending["confirmed_at"] is None
    assert pending["source"] == "api"
    assert pending["confidence"] == 0.8
    assert store.current is None
    assert store.pending["person_roi"] == PERSON

    # A second proposal never replaces an existing pending proposal.
    with pytest.raises(ProposalConflictError):
        store.propose(
            BED,
            PERSON,
            None,
            confidence=0.7,
            source="auto",
            actor="auto",
            reference=ref,
            expected_base_version=0,
            expected_auto_generation=0,
        )
    assert store.pending["proposal_id"] == pending["proposal_id"]
    assert store.current is None

    clock.advance(5)
    current = store.confirm("webuser", pending["proposal_id"])
    assert current["version"] == 1
    assert current["source"] == "api"
    assert current["proposal_id"] == pending["proposal_id"]
    assert current["confirmed_by"] == "webuser"
    assert current["last_operator"] == "webuser"
    assert current["confirmed_at"] == "2026-01-02T03:04:10Z"
    assert store.current == current
    assert store.pending is None
    assert store.snapshot()["history"] == []
    with pytest.raises(PendingMissingError):
        store.confirm("webuser", pending["proposal_id"])


def test_reject_and_proposal_ids_are_not_reusable(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    first = store.apply_manual(BED, PERSON, None, actor="web", reference=_ref(store))
    ref = store.save_reference(b"reference2")
    pending = store.propose(
        BED,
        PERSON,
        OTHER,
        confidence=0.5,
        source="api",
        actor="api",
        reference=ref,
        expected_base_version=1,
        expected_auto_generation=0,
    )
    with pytest.raises(ProposalMismatchError):
        store.reject("wrong-proposal-id")
    with pytest.raises(ProposalMismatchError):
        store.confirm("web", "wrong-proposal-id")
    store.reject(pending["proposal_id"])
    assert store.current == first
    assert store.pending is None
    with pytest.raises(PendingMissingError):
        store.reject(pending["proposal_id"])
    with pytest.raises(PendingMissingError):
        store.confirm("web", pending["proposal_id"])
    # A new pending has a fresh id; the rejected id still cannot be used.
    second = store.propose(
        BED,
        PERSON,
        None,
        confidence=0.5,
        source="api",
        actor="api",
        reference=ref,
        expected_base_version=1,
        expected_auto_generation=0,
    )
    assert second["proposal_id"] != pending["proposal_id"]
    with pytest.raises(ProposalMismatchError):
        store.confirm("web", pending["proposal_id"])
    with pytest.raises(ProposalMismatchError):
        store.reject(pending["proposal_id"])
    with pytest.raises(ProposalMismatchError):
        store.confirm("web", second["proposal_id"] + "-old")
    # Manual apply supersedes pending and clears it.
    store.apply_manual(BED, PERSON, None, actor="web", reference=_ref(store, b"manual"))
    assert store.pending is None
    assert store.current["source"] == "manual"


def test_proposal_requires_current_base_and_auto_generation(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    ref = _ref(store)
    with pytest.raises(Exception):
        store.propose(
            BED, PERSON, None, confidence=0.5, source="api", actor="api",
            reference=ref, expected_base_version=1, expected_auto_generation=0,
        )
    store.set_auto_recalibrate(True)
    generation = store.auto_generation
    assert generation == 1
    with pytest.raises(Exception):
        store.propose(
            BED, PERSON, None, confidence=0.5, source="auto", actor="auto",
            reference=ref, expected_base_version=0, expected_auto_generation=0,
        )
    pending = store.propose(
        BED, PERSON, None, confidence=0.5, source="auto", actor="auto",
        reference=ref, expected_base_version=0, expected_auto_generation=generation,
    )
    assert pending["source"] == "auto"
    store.set_auto_recalibrate(False)
    assert store.auto_generation == 2
    # A stale auto result cannot replace or overwrite: pending blocks it.
    with pytest.raises(ProposalConflictError):
        store.propose(
            BED, PERSON, None, confidence=0.5, source="auto", actor="auto",
            reference=_ref(store, b"late"), expected_base_version=0,
            expected_auto_generation=generation,
        )
    # Even after rejecting, an auto proposal from the old generation is refused.
    store.reject(pending["proposal_id"])
    with pytest.raises(Exception):
        store.propose(
            BED, PERSON, None, confidence=0.5, source="auto", actor="auto",
            reference=_ref(store, b"late2"), expected_base_version=0,
            expected_auto_generation=generation,
        )


def test_auto_recalibrate_toggle_is_persisted_and_proposal_stays_pending(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    assert store.auto_recalibrate is False
    assert store.set_auto_recalibrate(True) is True
    generation = store.auto_generation
    assert generation == 1
    # Re-open from disk to prove persistence.
    reopened = make_store(tmp_path, settings, FakeClock())
    assert reopened.auto_recalibrate is True
    store.propose(
        BED, PERSON, None, confidence=0.6, source="auto", actor="auto",
        reference=_ref(store), expected_base_version=0,
        expected_auto_generation=generation,
    )
    assert reopened.current is None
    assert reopened.pending["source"] == "auto"
    assert reopened.set_auto_recalibrate(False) is False
    assert reopened.auto_generation == 2
    with pytest.raises(ValueError):
        reopened.set_auto_recalibrate("yes")


def test_corrupt_config_refuses_load_and_writes(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    store.apply_manual(BED, PERSON, None, actor="web", reference=_ref(store))
    path = Path(settings.store)
    original = path.read_text(encoding="utf-8")
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigCorruptError):
        store.snapshot()
    with pytest.raises(ConfigCorruptError):
        store.set_auto_recalibrate(True)
    assert path.read_text(encoding="utf-8") == "{not json"
    assert original != path.read_text(encoding="utf-8")


def test_schema_rejects_door_roi_unknown_fields_and_bad_versions(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    base = store.snapshot()
    bad = dict(base, door_roi=[0.1, 0.1, 0.2, 0.2])
    with pytest.raises(ValueError):
        store.validate_config(bad)
    entry = {
        "version": 1,
        "bed_roi": BED,
        "person_roi": PERSON,
        "other_person_roi": None,
        "confidence": 1.0,
        "source": "manual",
        "reference": None,
        "confirmed_by": "web",
        "confirmed_at": "2026-01-02T03:04:05Z",
        "last_operator": "web",
        "created_at": "2026-01-02T03:04:05Z",
    }
    with pytest.raises(ValueError):
        store.validate_config(dict(base, current=dict(entry, door_roi=[0, 0, 1, 1])))
    pending = dict(entry, version=3, confirmed_by=None, confirmed_at=None, created_at="2026-01-02T03:04:05Z")
    with pytest.raises(ValueError):
        store.validate_config(dict(base, current=entry, pending=pending))
    history = dict(entry, version=1)
    with pytest.raises(ValueError):
        store.validate_config(dict(base, current=dict(entry, version=2), history=[history, history]))


def test_reference_path_traversal_and_checksum_are_rejected(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    ref = store.save_reference(b"reference-bytes")
    assert store.load_reference_bytes(ref) == b"reference-bytes"
    tampered = dict(ref, sha256="0" * 64)
    with pytest.raises(ReferenceError):
        store.load_reference_bytes(tampered)
    escaped = dict(ref, path="../outside.jpg")
    with pytest.raises(ReferenceError):
        store.load_reference_bytes(escaped)
    absolute = dict(ref, path="/tmp/outside.jpg")
    with pytest.raises(ReferenceError):
        store.load_reference_bytes(absolute)
    entry = {
        "version": 1,
        "bed_roi": BED,
        "person_roi": PERSON,
        "other_person_roi": None,
        "confidence": 1.0,
        "source": "manual",
        "reference": escaped,
        "confirmed_by": "web",
        "confirmed_at": "2026-01-02T03:04:05Z",
        "last_operator": "web",
        "created_at": "2026-01-02T03:04:05Z",
    }
    with pytest.raises(ValueError):
        store.validate_config(
            {
                "schema_version": 1,
                "camera_id": "camera2",
                "auto_recalibrate": False,
                "current": entry,
                "pending": None,
                "history": [],
            }
        )


def test_reference_files_are_unique_and_not_overwritten(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    first = store.save_reference(b"one")
    second = store.save_reference(b"two")
    assert first["path"] != second["path"]
    assert store.load_reference_bytes(first) == b"one"
    assert store.load_reference_bytes(second) == b"two"


def test_atomic_write_failure_keeps_previous_file(tmp_path, monkeypatch):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    store.apply_manual(BED, PERSON, None, actor="web", reference=_ref(store))
    path = Path(settings.store)
    before = path.read_text(encoding="utf-8")

    def fail_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("tools.yolo_monitor.calibration_store.os.replace", fail_replace)
    with pytest.raises(ConfigWriteError):
        store.set_auto_recalibrate(True)
    assert path.read_text(encoding="utf-8") == before
    leftover = [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftover == []


def test_history_is_trimmed_to_max_history(tmp_path):
    settings = make_settings(tmp_path)
    store = CalibrationStore(
        settings.store,
        camera_id="camera2",
        reference_dir=settings.reference_dir,
        limits=YoloRoiLimits(),
        max_history=2,
        now=FakeClock().wall,
    )
    for _ in range(4):
        store.apply_manual(BED, PERSON, None, actor="web", reference=_ref(store))
    snapshot = store.snapshot()
    assert snapshot["current"]["version"] == 4
    assert [entry["version"] for entry in snapshot["history"]] == [2, 3]


def test_mismatched_limits_schema_rejected(tmp_path):
    settings = make_settings(tmp_path)
    with pytest.raises(ValueError):
        YoloRoiLimits(bed_min_area=0.9, bed_max_area=0.1).validate()
    with pytest.raises(ValueError):
        CalibrationStore(
            tmp_path / "data" / "calibration.json",
            reference_dir=tmp_path / "outside-refs",
        )
    store = make_store(tmp_path, settings, FakeClock())
    with pytest.raises(StoreError):
        store.load_reference_bytes({"path": "refs/missing.jpg", "sha256": "0" * 64, "lighting": "unknown"})


def test_confirm_reject_and_manual_verify_reference_integrity(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    pending = store.propose(
        BED,
        PERSON,
        None,
        confidence=0.8,
        source="api",
        actor="api",
        reference=_ref(store, b"original-reference"),
        expected_base_version=0,
        expected_auto_generation=0,
    )
    path = store.reference_path(pending["reference"])
    original = path.read_bytes()
    path.write_bytes(b"tampered-reference")
    with pytest.raises(ReferenceError):
        store.confirm("web", pending["proposal_id"])
    with pytest.raises(ReferenceError):
        store.reject(pending["proposal_id"])
    assert store.pending is not None
    assert store.current is None
    path.write_bytes(original)
    current = store.confirm("web", pending["proposal_id"])
    assert current["version"] == 1

    # A manual apply with a tampered reference is refused and leaves current unchanged.
    manual_ref = _ref(store, b"manual-reference")
    manual_path = store.reference_path(manual_ref)
    manual_path.write_bytes(b"changed")
    with pytest.raises(ReferenceError):
        store.apply_manual(BED, PERSON, None, actor="web", reference=manual_ref)
    assert store.current["version"] == 1
    manual_path.write_bytes(b"manual-reference")
    current2 = store.apply_manual(
        BED, PERSON, None, actor="web", reference=manual_ref
    )
    assert current2["version"] == 2


def test_manual_apply_requires_a_reference(tmp_path):
    settings = make_settings(tmp_path)
    store = make_store(tmp_path, settings, FakeClock())
    with pytest.raises(ReferenceError):
        store.apply_manual(BED, PERSON, None, actor="web", reference=None)
    assert store.current is None
    assert not Path(settings.store).exists()
