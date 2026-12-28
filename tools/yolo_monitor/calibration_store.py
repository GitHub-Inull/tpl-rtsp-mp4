"""Versioned, validated, atomic calibration storage for the YOLO service.

The store is independent from ``tools/camera_watch/data/camera.json``.  Its
schema contains optional ``bed_roi`` / ``sofa_roi`` (at least one of them, with
``effective_area`` telling which one holds the main person), ``person_roi`` and
optional ``other_person_roi``; there is deliberately no ``door_roi``.  Pending
API/auto proposals never replace the current calibration until confirmed.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from .rois import (
    AREA_KEYS,
    RoiValidationError,
    YoloRoiLimits,
    effective_area_from_rois,
    validate_calibration_rois,
)

SCHEMA_VERSION = 1
DEFAULT_MAX_HISTORY = 50
DEFAULT_MAX_REFERENCE_BYTES = 32 * 1024 * 1024
ALLOWED_ENTRY_KEYS = frozenset(
    {
        "version",
        "proposal_id",
        "base_version",
        "auto_generation",
        "bed_roi",
        "person_roi",
        "other_person_roi",
        "sofa_roi",
        "effective_area",
        "confidence",
        "source",
        "reference",
        "confirmed_by",
        "confirmed_at",
        "last_operator",
        "created_at",
    }
)
ROOT_KEYS = frozenset(
    {
        "schema_version",
        "camera_id",
        "auto_recalibrate",
        "auto_recalibrate_generation",
        "proposal_sequence",
        "current",
        "pending",
        "history",
    }
)
REFERENCE_KEYS = frozenset({"path", "sha256", "lighting"})
SOURCE_VALUES = frozenset({"manual", "api", "auto"})
ACTOR_PATTERN = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
ISO_UTC_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$"
)
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class StoreError(Exception):
    """Base class for calibration store failures (messages are safe)."""


class ConfigNotFoundError(StoreError):
    pass


class ConfigCorruptError(StoreError):
    pass


class ConfigWriteError(StoreError):
    pass


class ConfigConflictError(StoreError):
    pass


class PendingMissingError(StoreError):
    pass


class PendingStaleError(StoreError):
    pass


class ProposalConflictError(StoreError):
    """A pending proposal already exists or the proposal cannot be committed."""


class ProposalMismatchError(StoreError):
    """The caller reviewed a different proposal id than the current pending one."""


class ProposalStaleError(StoreError):
    """The base calibration, auto-switch generation or reference changed."""


class ReferenceError(StoreError):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    return value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def iso_utc_ms(value: datetime) -> str:
    """ISO-8601 UTC with millisecond precision (for event start/end)."""

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _check_iso(value: Any, name: str) -> str:
    if not isinstance(value, str) or not ISO_UTC_PATTERN.fullmatch(value):
        raise ValueError(f"{name} must be an ISO-8601 UTC timestamp")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{name} is not a valid timestamp") from None
    return value


def _check_actor_text(value: Any, name: str, *, allow_none: bool) -> str | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{name} must be a non-empty string")
    if not isinstance(value, str) or not ACTOR_PATTERN.fullmatch(value):
        raise ValueError(f"{name} is invalid")
    return value


def validate_actor(value: Any, default: str = "web") -> str:
    """Validate the caller-supplied operator label (not a security identity)."""

    if value is None:
        return default
    if not isinstance(value, str) or not ACTOR_PATTERN.fullmatch(value.strip()):
        raise ValueError("actor is invalid")
    return value.strip()


class CalibrationStore:
    """Manage one camera's calibration document and reference frames."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        camera_id: str = "camera2",
        reference_dir: str | os.PathLike[str] | None = None,
        max_history: int = DEFAULT_MAX_HISTORY,
        limits: YoloRoiLimits | None = None,
        now: Callable[[], datetime] | None = None,
        initial_auto_recalibrate: bool = False,
        max_reference_bytes: int = DEFAULT_MAX_REFERENCE_BYTES,
    ) -> None:
        try:
            self.path = Path(path).expanduser().resolve()
        except OSError as exc:
            raise ValueError("calibration store path could not be resolved") from exc
        if not camera_id or not isinstance(camera_id, str):
            raise ValueError("camera_id must be a non-empty string")
        if (
            isinstance(max_history, bool)
            or not isinstance(max_history, int)
            or max_history < 0
        ):
            raise ValueError("max_history must be a non-negative integer")
        if (
            isinstance(max_reference_bytes, bool)
            or not isinstance(max_reference_bytes, int)
            or max_reference_bytes < 1
        ):
            raise ValueError("max_reference_bytes must be a positive integer")
        self.camera_id = camera_id
        self.base_dir = self.path.parent
        self.max_history = max_history
        self.limits = limits or YoloRoiLimits()
        self._now = now or utc_now
        self._initial_auto = bool(initial_auto_recalibrate)
        self.max_reference_bytes = max_reference_bytes
        self._lock = threading.RLock()
        # Cached validated document and the filesystem identity it came from.
        # A read is still done first in _read_locked so corruption/foreign
        # writes are never hidden; unchanged files avoid JSON parsing and the
        # full schema validation twice per frame.
        self._cache_key: tuple[int, int, int, int] | None = None
        self._cache_config: dict[str, Any] | None = None

        raw_ref_dir = (
            Path(reference_dir).expanduser()
            if reference_dir is not None
            else self.base_dir / "refs"
        )
        if not raw_ref_dir.is_absolute():
            raw_ref_dir = self.base_dir / raw_ref_dir
        try:
            resolved_ref_dir = raw_ref_dir.resolve()
            resolved_ref_dir.relative_to(self.base_dir)
        except (OSError, ValueError) as exc:
            raise ValueError("reference_dir must stay inside the calibration store directory") from exc
        self.reference_dir = resolved_ref_dir

    # ---------------------------------------------------------------- defaults
    def _default_config(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "camera_id": self.camera_id,
            "auto_recalibrate": bool(self._initial_auto),
            "auto_recalibrate_generation": 0,
            "proposal_sequence": 0,
            "current": None,
            "pending": None,
            "history": [],
        }

    # -------------------------------------------------------------- validation
    def _resolve_reference_path(self, reference: Mapping[str, Any]) -> Path:
        value = reference.get("path")
        if (
            not isinstance(value, str)
            or not value
            or value.startswith(("/", "\\"))
            or "\\" in value
            or re.match(r"^[A-Za-z]:", value)
        ):
            raise ValueError("reference.path must be a relative POSIX-style path")
        parts = value.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError("reference.path must not escape the reference directory")
        try:
            candidate = self.base_dir.joinpath(*parts).resolve()
            candidate.relative_to(self.reference_dir)
            candidate.relative_to(self.base_dir)
        except (OSError, ValueError):
            raise ValueError("reference.path is outside the reference directory") from None
        return candidate

    def _validate_reference(self, reference: Any) -> dict[str, Any] | None:
        if reference is None:
            return None
        if not isinstance(reference, Mapping):
            raise ValueError("reference must be an object or null")
        if set(reference) - REFERENCE_KEYS or not {"path", "sha256"} <= set(reference):
            raise ValueError("reference has missing or unknown fields")
        self._resolve_reference_path(reference)
        sha = reference.get("sha256")
        if not isinstance(sha, str) or not SHA256_PATTERN.fullmatch(sha):
            raise ValueError("reference.sha256 must be a lowercase SHA-256 hex digest")
        lighting = reference.get("lighting", "unknown")
        if not isinstance(lighting, str) or len(lighting) > 32:
            raise ValueError("reference.lighting must be a short string")
        return {
            "path": str(reference["path"]),
            "sha256": sha,
            "lighting": lighting,
        }

    def _validate_entry(self, entry: Any, *, pending: bool) -> dict[str, Any]:
        if not isinstance(entry, Mapping):
            raise ValueError("calibration entry must be an object")
        unknown = set(entry) - ALLOWED_ENTRY_KEYS
        if unknown:
            raise ValueError("calibration entry contains unknown fields")
        version = entry.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("calibration version must be a positive integer")
        proposal_id = entry.get("proposal_id")
        if proposal_id is not None:
            if (
                not isinstance(proposal_id, str)
                or not 1 <= len(proposal_id) <= 128
                or not re.fullmatch(r"[A-Za-z0-9_.:-]+", proposal_id)
            ):
                raise ValueError("proposal_id is invalid")
        base_version = entry.get("base_version")
        if base_version is not None and (
            isinstance(base_version, bool)
            or not isinstance(base_version, int)
            or base_version < 0
        ):
            raise ValueError("base_version must be a non-negative integer")
        auto_generation = entry.get("auto_generation")
        if auto_generation is not None and (
            isinstance(auto_generation, bool)
            or not isinstance(auto_generation, int)
            or auto_generation < 0
        ):
            raise ValueError("auto_generation must be a non-negative integer")
        effective = entry.get("effective_area")
        if effective is None:
            # Older ledgers (bed/person/sofa without effective_area) are read
            # by deriving which area the main person region belongs to.
            effective = effective_area_from_rois(
                {
                    "bed_roi": entry.get("bed_roi"),
                    "person_roi": entry.get("person_roi"),
                    "sofa_roi": entry.get("sofa_roi"),
                }
            )
        elif effective not in AREA_KEYS:
            raise ValueError("effective_area must be bed or sofa")
        rois = validate_calibration_rois(
            entry.get("bed_roi"),
            entry.get("person_roi"),
            entry.get("other_person_roi"),
            self.limits,
            entry.get("sofa_roi"),
            effective=effective,
        )
        confidence = entry.get("confidence")
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not (0.0 <= float(confidence) <= 1.0)
        ):
            raise ValueError("confidence must be a number within [0, 1]")
        source = entry.get("source")
        if source not in SOURCE_VALUES:
            raise ValueError("source must be manual, api or auto")
        created_at = _check_iso(entry.get("created_at"), "created_at")
        confirmed_by = _check_actor_text(
            entry.get("confirmed_by"), "confirmed_by", allow_none=True
        )
        confirmed_at = entry.get("confirmed_at")
        if confirmed_at is not None:
            confirmed_at = _check_iso(confirmed_at, "confirmed_at")
        if pending:
            if confirmed_by is not None or confirmed_at is not None:
                raise ValueError("pending calibration must not be confirmed")
            if proposal_id is None:
                raise ValueError("pending calibration must have a proposal_id")
            if base_version is None:
                raise ValueError("pending calibration must have a base_version")
            if auto_generation is None:
                raise ValueError("pending calibration must have an auto_generation")
        else:
            if confirmed_by is None:
                raise ValueError("current calibration must record confirmed_by")
            if confirmed_at is None:
                raise ValueError("current calibration must record confirmed_at")
        last_operator = _check_actor_text(
            entry.get("last_operator"), "last_operator", allow_none=True
        )
        reference = self._validate_reference(entry.get("reference"))
        if reference is None:
            raise ValueError("calibration must include a validated reference frame")
        payload: dict[str, Any] = {
            "version": version,
            "proposal_id": proposal_id,
            "base_version": base_version,
            "auto_generation": auto_generation,
            "bed_roi": rois.bed_roi,
            "person_roi": rois.person_roi,
            "other_person_roi": rois.other_person_roi,
            "sofa_roi": rois.sofa_roi,
            "effective_area": rois.effective_area,
            "confidence": float(confidence),
            "source": source,
            "reference": reference,
            "confirmed_by": confirmed_by,
            "confirmed_at": confirmed_at,
            "last_operator": last_operator,
            "created_at": created_at,
        }
        return payload

    def validate_config(self, config: Any) -> dict[str, Any]:
        if not isinstance(config, Mapping):
            raise ValueError("config root must be an object")
        unknown = set(config) - ROOT_KEYS
        if unknown:
            raise ValueError("config contains unknown fields")
        if config.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("unsupported schema_version")
        camera_id = config.get("camera_id")
        if not isinstance(camera_id, str) or not camera_id.strip():
            raise ValueError("camera_id must be a non-empty string")
        auto = config.get("auto_recalibrate")
        if not isinstance(auto, bool):
            raise ValueError("auto_recalibrate must be a boolean")
        generation = config.get("auto_recalibrate_generation", 0)
        if (
            isinstance(generation, bool)
            or not isinstance(generation, int)
            or generation < 0
        ):
            raise ValueError("auto_recalibrate_generation must be a non-negative integer")
        proposal_sequence = config.get("proposal_sequence", 0)
        if (
            isinstance(proposal_sequence, bool)
            or not isinstance(proposal_sequence, int)
            or proposal_sequence < 0
        ):
            raise ValueError("proposal_sequence must be a non-negative integer")
        current = config.get("current")
        current_entry = None
        current_version = 0
        if current is not None:
            current_entry = self._validate_entry(current, pending=False)
            current_version = current_entry["version"]
        history = config.get("history", [])
        if not isinstance(history, list):
            raise ValueError("history must be a list")
        validated_history: list[dict[str, Any]] = []
        seen_versions: set[int] = set()
        for item in history:
            entry = self._validate_entry(item, pending=False)
            version = entry["version"]
            if version in seen_versions:
                raise ValueError("history contains duplicate versions")
            if version >= current_version:
                raise ValueError("history versions must be older than current")
            seen_versions.add(version)
            validated_history.append(entry)
        pending = config.get("pending")
        pending_entry = None
        if pending is not None:
            pending_entry = self._validate_entry(pending, pending=True)
            if pending_entry["version"] != current_version + 1:
                raise ValueError("pending version must be current+1")
            if pending_entry["base_version"] != current_version:
                raise ValueError("pending base_version must equal current version")
        proposal_ids: set[str] = set()
        for entry in [current_entry, *validated_history, pending_entry]:
            if entry is None or entry.get("proposal_id") is None:
                continue
            proposal_id = entry["proposal_id"]
            if proposal_id in proposal_ids:
                raise ValueError("proposal_id was reused")
            proposal_ids.add(proposal_id)
        return {
            "schema_version": SCHEMA_VERSION,
            "camera_id": camera_id,
            "auto_recalibrate": auto,
            "auto_recalibrate_generation": generation,
            "proposal_sequence": proposal_sequence,
            "current": current_entry,
            "pending": pending_entry,
            "history": validated_history,
        }

    # ---------------------------------------------------------------- reading
    def _read_locked(self) -> dict[str, Any]:
        if self.path.is_symlink():
            raise ConfigCorruptError("calibration config must not be a symlink")
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return self._default_config()
        except OSError as exc:
            raise ConfigCorruptError("calibration config could not be read") from exc
        key = (
            int(stat.st_mtime_ns),
            int(stat.st_size),
            int(stat.st_ino),
            int(stat.st_dev),
        )
        if self._cache_config is not None and self._cache_key == key:
            return copy.deepcopy(self._cache_config)
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigCorruptError("calibration config could not be read") from exc
        try:
            raw = json.loads(text, object_pairs_hook=_unique_pairs)
        except (ValueError, TypeError) as exc:
            raise ConfigCorruptError(
                "calibration config is not valid JSON; refusing to overwrite it"
            ) from exc
        try:
            validated = self.validate_config(raw)
        except (ValueError, TypeError, RoiValidationError) as exc:
            raise ConfigCorruptError("calibration config failed validation") from exc
        # Cache only validated documents; a corrupt/foreign file must remain
        # observable on every request until it is repaired.
        self._cache_key = key
        self._cache_config = copy.deepcopy(validated)
        return validated

    def _write_locked(self, config: dict[str, Any], previous: dict[str, Any]) -> None:
        try:
            validated = self.validate_config(config)
        except (ValueError, TypeError, RoiValidationError) as exc:
            raise ConfigWriteError("refusing to write invalid calibration config") from exc
        current_on_disk = self._read_locked()
        if current_on_disk != previous:
            raise ConfigConflictError("calibration store changed concurrently")
        try:
            self.base_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigWriteError("calibration directory could not be created") from exc
        temp_path: Path | None = None
        try:
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.base_dir
            )
            temp_path = Path(temp_name)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(validated, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
        except OSError as exc:
            raise ConfigWriteError(
                "calibration config could not be written; previous file was left in place"
            ) from exc
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._read_locked())

    @property
    def current(self) -> dict[str, Any] | None:
        return self.snapshot().get("current")

    @property
    def pending(self) -> dict[str, Any] | None:
        return self.snapshot().get("pending")

    @property
    def auto_recalibrate(self) -> bool:
        return bool(self.snapshot()["auto_recalibrate"])

    def current_version(self) -> int:
        current = self.current
        return int(current["version"]) if current else 0

    # ------------------------------------------------------------- references
    def save_reference(self, image_bytes: bytes, *, lighting: str = "unknown") -> dict[str, Any]:
        if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
            raise ReferenceError("reference frame is empty")
        payload = bytes(image_bytes)
        if len(payload) > self.max_reference_bytes:
            raise ReferenceError("reference frame exceeds the size limit")
        if not isinstance(lighting, str) or len(lighting) > 32:
            raise ReferenceError("reference lighting label is invalid")
        try:
            self.reference_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ReferenceError("reference directory could not be created") from exc
        if not self.reference_dir.is_dir():
            raise ReferenceError("reference directory is not a directory")
        timestamp = self._now().astimezone(timezone.utc).strftime("%Y%m%d_%H%M%S")
        target: Path | None = None
        fd = -1
        try:
            for _ in range(5):
                name = f"ref_{timestamp}_{uuid.uuid4().hex[:12]}.jpg"
                candidate = self.reference_dir / name
                try:
                    fd = os.open(
                        candidate,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                        0o600,
                    )
                    target = candidate
                    break
                except FileExistsError:
                    continue
            if target is None or fd < 0:
                raise ReferenceError("reference frame could not be created")
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            digest = hashlib.sha256(payload).hexdigest()
            relative = target.relative_to(self.base_dir).as_posix()
            reference = {"path": relative, "sha256": digest, "lighting": lighting}
            self._validate_reference(reference)
            return reference
        except OSError as exc:
            if target is not None:
                try:
                    target.unlink()
                except OSError:
                    pass
            raise ReferenceError("reference frame could not be saved") from exc
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def reference_path(self, reference: Any) -> Path:
        if not isinstance(reference, Mapping):
            raise ReferenceError("reference must be an object")
        try:
            validated = self._validate_reference(reference)
            if validated is None:
                raise ValueError("reference is missing")
            return self._resolve_reference_path(validated)
        except ValueError as exc:
            raise ReferenceError(str(exc)) from exc

    def load_reference_bytes(self, reference: Any) -> bytes:
        path = self.reference_path(reference)
        try:
            if not path.is_file():
                raise ReferenceError("reference frame is missing")
            size = path.stat().st_size
            if size > self.max_reference_bytes:
                raise ReferenceError("reference frame exceeds the size limit")
            data = path.read_bytes()
        except OSError as exc:
            raise ReferenceError("reference frame could not be read") from exc
        expected = str(reference["sha256"])
        actual = hashlib.sha256(data).hexdigest()
        if not hmac.compare_digest(actual, expected):
            raise ReferenceError("reference frame checksum mismatch")
        return data

    def _verify_reference(self, reference: Any) -> None:
        """Ensure the referenced frame exists inside the store and matches its hash."""

        self.load_reference_bytes(reference)

    def delete_reference(self, reference: Any) -> None:
        """Best-effort cleanup for a reference that was never attached to a proposal."""

        try:
            path = self.reference_path(reference)
        except StoreError:
            return
        try:
            path.unlink()
        except OSError:
            pass

    @property
    def auto_generation(self) -> int:
        return int(self.snapshot().get("auto_recalibrate_generation", 0))

    # --------------------------------------------------------------- mutations
    def _mutate(self, mutator: Callable[[dict[str, Any]], Any]) -> Any:
        with self._lock:
            previous = self._read_locked()
            new_config = copy.deepcopy(previous)
            result = mutator(new_config)
            self._write_locked(new_config, previous)
            return copy.deepcopy(result)

    def _append_history(self, config: dict[str, Any], previous_current: dict[str, Any] | None) -> None:
        history = list(config.get("history", []))
        if previous_current is not None:
            history.append(copy.deepcopy(previous_current))
        if self.max_history == 0:
            history = []
        elif len(history) > self.max_history:
            history = history[-self.max_history :]
        config["history"] = history

    def propose(
        self,
        bed_roi: Any,
        person_roi: Any,
        other_person_roi: Any,
        *,
        confidence: float,
        source: str,
        actor: str | None,
        reference: Mapping[str, Any] | None,
        expected_base_version: int,
        expected_auto_generation: int,
        source_created_at: str | None = None,
        sofa_roi: Any = None,
        effective_area: str | None = None,
    ) -> dict[str, Any]:
        """Create one pending proposal without touching current or an existing pending."""

        rois = validate_calibration_rois(
            bed_roi,
            person_roi,
            other_person_roi,
            self.limits,
            sofa_roi,
            effective=effective_area,
        )
        if source not in {"api", "auto"}:
            raise ValueError("proposal source must be api or auto")
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not (0.0 <= float(confidence) <= 1.0)
        ):
            raise ValueError("confidence must be a number within [0, 1]")
        if isinstance(expected_base_version, bool) or not isinstance(expected_base_version, int) or expected_base_version < 0:
            raise ValueError("expected_base_version must be a non-negative integer")
        if isinstance(expected_auto_generation, bool) or not isinstance(expected_auto_generation, int) or expected_auto_generation < 0:
            raise ValueError("expected_auto_generation must be a non-negative integer")
        operator = validate_actor(actor, default="auto" if source == "auto" else "api")
        checked_reference = self._validate_reference(reference)
        if checked_reference is None:
            raise ReferenceError("proposal reference frame is required")
        self._verify_reference(checked_reference)
        created_at = (
            _check_iso(source_created_at, "created_at")
            if source_created_at is not None
            else iso_utc(self._now())
        )

        def apply(config: dict[str, Any]) -> dict[str, Any]:
            if config.get("pending") is not None:
                raise ProposalConflictError("a pending calibration proposal already exists")
            current = config.get("current")
            current_version = int(current["version"]) if current else 0
            if current_version != expected_base_version:
                raise ProposalStaleError("base calibration changed")
            generation = int(config.get("auto_recalibrate_generation", 0))
            if generation != expected_auto_generation:
                raise ProposalStaleError("automatic recalibration generation changed")
            if source == "auto" and not bool(config.get("auto_recalibrate")):
                raise ProposalStaleError("automatic recalibration is disabled")
            sequence = int(config.get("proposal_sequence", 0)) + 1
            proposal_id = f"p{sequence}-{uuid.uuid4().hex[:12]}"
            entry = {
                "version": current_version + 1,
                "proposal_id": proposal_id,
                "base_version": current_version,
                "auto_generation": generation,
                "bed_roi": rois.bed_roi,
                "person_roi": rois.person_roi,
                "other_person_roi": rois.other_person_roi,
                "sofa_roi": rois.sofa_roi,
                "effective_area": rois.effective_area,
                "confidence": float(confidence),
                "source": source,
                "reference": copy.deepcopy(checked_reference),
                "confirmed_by": None,
                "confirmed_at": None,
                "last_operator": operator,
                "created_at": created_at,
            }
            config["proposal_sequence"] = sequence
            config["pending"] = entry
            return entry

        return self._mutate(apply)

    def apply_manual(
        self,
        bed_roi: Any,
        person_roi: Any,
        other_person_roi: Any,
        *,
        actor: str | None,
        reference: Mapping[str, Any] | None,
        confidence: float = 1.0,
        sofa_roi: Any = None,
        effective_area: str | None = None,
    ) -> dict[str, Any]:
        """Apply a human-confirmed manual calibration immediately."""

        rois = validate_calibration_rois(
            bed_roi,
            person_roi,
            other_person_roi,
            self.limits,
            sofa_roi,
            effective=effective_area,
        )
        operator = validate_actor(actor, default="web")
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not (0.0 <= float(confidence) <= 1.0)
        ):
            raise ValueError("confidence must be a number within [0, 1]")
        checked_reference = self._validate_reference(reference)
        if checked_reference is None:
            raise ReferenceError("manual calibration reference frame is required")
        self._verify_reference(checked_reference)
        created_at = iso_utc(self._now())

        def apply(config: dict[str, Any]) -> dict[str, Any]:
            previous_current = config.get("current")
            next_version = (
                int(previous_current["version"]) + 1 if previous_current else 1
            )
            entry = {
                "version": next_version,
                "proposal_id": None,
                "base_version": int(previous_current["version"]) if previous_current else 0,
                "auto_generation": int(config.get("auto_recalibrate_generation", 0)),
                "bed_roi": rois.bed_roi,
                "person_roi": rois.person_roi,
                "other_person_roi": rois.other_person_roi,
                "sofa_roi": rois.sofa_roi,
                "effective_area": rois.effective_area,
                "confidence": float(confidence),
                "source": "manual",
                "reference": copy.deepcopy(checked_reference),
                "confirmed_by": operator,
                "confirmed_at": created_at,
                "last_operator": operator,
                "created_at": created_at,
            }
            self._append_history(config, previous_current)
            config["current"] = entry
            config["pending"] = None
            return entry

        return self._mutate(apply)

    def confirm(self, actor: str | None, proposal_id: str) -> dict[str, Any]:
        operator = validate_actor(actor, default="web")
        if not isinstance(proposal_id, str) or not proposal_id:
            raise ProposalMismatchError("proposal_id is required")

        def apply(config: dict[str, Any]) -> dict[str, Any]:
            pending = config.get("pending")
            if pending is None:
                raise PendingMissingError("no pending calibration proposal")
            if pending.get("proposal_id") != proposal_id:
                raise ProposalMismatchError(
                    "pending calibration proposal changed; refresh and review"
                )
            current = config.get("current")
            current_version = int(current["version"]) if current else 0
            if (
                int(pending.get("base_version", -1)) != current_version
                or int(pending["version"]) != current_version + 1
            ):
                raise ProposalStaleError("pending calibration proposal is stale")
            self._verify_reference(pending.get("reference"))
            confirmed_at = iso_utc(self._now())
            entry = copy.deepcopy(pending)
            entry["version"] = current_version + 1
            entry["confirmed_by"] = operator
            entry["confirmed_at"] = confirmed_at
            entry["last_operator"] = operator
            self._append_history(config, current)
            config["current"] = entry
            config["pending"] = None
            return entry

        return self._mutate(apply)

    def reject(self, proposal_id: str) -> None:
        if not isinstance(proposal_id, str) or not proposal_id:
            raise ProposalMismatchError("proposal_id is required")

        def apply(config: dict[str, Any]) -> None:
            pending = config.get("pending")
            if pending is None:
                raise PendingMissingError("no pending calibration proposal")
            if pending.get("proposal_id") != proposal_id:
                raise ProposalMismatchError(
                    "pending calibration proposal changed; refresh and review"
                )
            self._verify_reference(pending.get("reference"))
            config["pending"] = None

        self._mutate(apply)

    def set_auto_recalibrate(self, enabled: bool) -> bool:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")

        def apply(config: dict[str, Any]) -> bool:
            previous = bool(config.get("auto_recalibrate"))
            config["auto_recalibrate"] = enabled
            if previous != enabled:
                config["auto_recalibrate_generation"] = int(
                    config.get("auto_recalibrate_generation", 0)
                ) + 1
            return enabled

        return bool(self._mutate(apply))


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


__all__ = [
    "CalibrationStore",
    "ConfigConflictError",
    "ConfigCorruptError",
    "ConfigNotFoundError",
    "ConfigWriteError",
    "PendingMissingError",
    "PendingStaleError",
    "ProposalConflictError",
    "ProposalMismatchError",
    "ProposalStaleError",
    "ReferenceError",
    "StoreError",
    "iso_utc",
    "iso_utc_ms",
    "utc_now",
    "validate_actor",
]
