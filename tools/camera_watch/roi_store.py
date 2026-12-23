"""Versioned, validated, atomic storage for camera calibration and references.

The JSON file is the single source of truth for the current ROI and the
version history.  Writes go through a temporary file in the same directory and
``os.replace`` so a crash or validation failure can never leave a truncated
config behind.  A corrupted config is reported, never silently overwritten.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import cv2
import numpy as np

from .models import (
    DEFAULT_ROI_LIMITS,
    RoiLimits,
    RoiValidationError,
    iso_utc,
    utc_now,
    validate_calibration_rois,
    validate_homography,
)

SCHEMA_VERSION = 1
DEFAULT_MAX_HISTORY = 50
ISO_UTC_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class RoiStoreError(Exception):
    """Base class for configuration/reference storage failures."""


class ConfigNotFoundError(RoiStoreError):
    def __init__(self, message: str = "calibration config does not exist"):
        super().__init__(message)


class ConfigCorruptError(RoiStoreError):
    """The config exists but is unreadable or fails validation."""


class ConfigWriteError(RoiStoreError):
    """The new config could not be written; the previous file is untouched."""


class ReferenceFrameError(RoiStoreError):
    """A reference frame could not be saved, resolved or read."""


def _validate_reference(reference: Any, *, field_name: str = "reference") -> None:
    if reference is None:
        return
    if not isinstance(reference, Mapping):
        raise RoiValidationError(f"{field_name} must be an object or null")
    path = reference.get("path")
    if not isinstance(path, str) or not path.strip():
        raise RoiValidationError(f"{field_name}.path must be a non-empty string")
    sha = reference.get("sha256")
    if not isinstance(sha, str) or len(sha) != 64 or any(
        c not in "0123456789abcdef" for c in sha.lower()
    ):
        raise RoiValidationError(f"{field_name}.sha256 must be a SHA-256 hex digest")
    lighting = reference.get("lighting", "unknown")
    if not isinstance(lighting, str):
        raise RoiValidationError(f"{field_name}.lighting must be a string")


def validate_calibration_entry(entry: Any, limits: RoiLimits | None = None) -> None:
    """Validate one version dict (current or history entry)."""

    if not isinstance(entry, Mapping):
        raise RoiValidationError("calibration entry must be an object")
    version = entry.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise RoiValidationError("calibration version must be a positive integer")
    try:
        bed, door = validate_calibration_rois(
            entry.get("bed_roi"), entry.get("door_roi"), limits
        )
    except RoiValidationError as exc:
        raise RoiValidationError(f"version {version}: {exc}") from exc
    del bed, door
    confidence = entry.get("confidence", 0.0)
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise RoiValidationError("confidence must be a number")
    if not (0.0 <= float(confidence) <= 1.0):
        raise RoiValidationError("confidence must be within [0, 1]")
    for key in ("operator", "source", "created_at", "notes"):
        if key in entry and not isinstance(entry[key], str):
            raise RoiValidationError(f"{key} must be a string")
    created_at = entry.get("created_at")
    if created_at is not None:
        if not isinstance(created_at, str) or not ISO_UTC_PATTERN.fullmatch(
            created_at
        ):
            raise RoiValidationError("created_at must be an ISO-8601 UTC timestamp (Z)")
        try:
            datetime.strptime(created_at[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError as exc:
            raise RoiValidationError("created_at is not a valid calendar timestamp") from exc
    _validate_reference(entry.get("reference"))
    if entry.get("homography") is not None:
        validate_homography(entry["homography"])


def validate_config(
    config: Any, limits: RoiLimits | None = None
) -> dict[str, Any]:
    """Validate the complete config document and return it as a dict."""

    if not isinstance(config, Mapping):
        raise RoiValidationError("config root must be an object")
    schema_version = config.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        raise RoiValidationError(
            f"unsupported schema_version {schema_version!r} (expected {SCHEMA_VERSION})"
        )
    camera_id = config.get("camera_id")
    if not isinstance(camera_id, str) or not camera_id.strip():
        raise RoiValidationError("camera_id must be a non-empty string")
    current_version = config.get("current_version")
    if (
        isinstance(current_version, bool)
        or not isinstance(current_version, int)
        or current_version < 0
    ):
        raise RoiValidationError("current_version must be a non-negative integer")
    current = config.get("current")
    if current is None:
        if current_version != 0:
            raise RoiValidationError(
                "current must be present when current_version is not zero"
            )
    else:
        validate_calibration_entry(current, limits)
        if current["version"] != current_version:
            raise RoiValidationError(
                "current.version must equal current_version"
            )
    history = config.get("history", [])
    if not isinstance(history, list):
        raise RoiValidationError("history must be a list")
    seen: set[int] = set()
    for entry in history:
        validate_calibration_entry(entry, limits)
        version = entry["version"]
        if version in seen:
            raise RoiValidationError(f"duplicate history version {version}")
        if version >= current_version:
            raise RoiValidationError(
                "history versions must be older than current_version"
            )
        seen.add(version)
    reference_dir = config.get("reference_dir")
    if reference_dir is not None and (
        not isinstance(reference_dir, str) or not reference_dir.strip()
    ):
        raise RoiValidationError("reference_dir must be a non-empty string")
    return dict(config)


def _default_config(camera_id: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "camera_id": camera_id,
        "current_version": 0,
        "current": None,
        "history": [],
    }


class RoiStore:
    """Manage one camera's calibration config and its reference images."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        camera_id: str = "camera-1",
        reference_dir: str | os.PathLike[str] | None = None,
        max_history: int = DEFAULT_MAX_HISTORY,
        limits: RoiLimits | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.path = Path(path)
        self.camera_id = camera_id
        self._reference_dir_override = (
            Path(reference_dir).expanduser().resolve()
            if reference_dir is not None
            else None
        )
        if max_history < 0:
            raise ValueError("max_history must not be negative")
        self.max_history = max_history
        self.limits = limits or DEFAULT_ROI_LIMITS
        self._now = now or utc_now
        self._config: dict[str, Any] | None = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ loading
    @property
    def loaded(self) -> bool:
        return self._config is not None

    def exists(self) -> bool:
        return self.path.is_file()

    def load(self) -> dict[str, Any]:
        """Load and validate the config; raise a clear error when unusable."""

        with self._lock:
            try:
                text = self.path.read_text(encoding="utf-8")
            except FileNotFoundError as exc:
                raise ConfigNotFoundError() from exc
            except OSError as exc:
                raise ConfigCorruptError(
                    "calibration config could not be read"
                ) from exc
            try:
                raw = json.loads(text)
            except (json.JSONDecodeError, ValueError) as exc:
                raise ConfigCorruptError(
                    "calibration config is not valid JSON; refusing to overwrite it"
                ) from exc
            try:
                config = validate_config(raw, self.limits)
                configured_dir = config.get("reference_dir")
                if isinstance(configured_dir, str) and configured_dir.strip():
                    self._resolve_reference_dir_value(configured_dir)
            except RoiValidationError as exc:
                raise ConfigCorruptError(
                    f"calibration config failed validation: {exc}"
                ) from exc
            except ReferenceFrameError as exc:
                raise ConfigCorruptError(
                    f"calibration config has an unsafe reference_dir: {exc}"
                ) from exc
            self._config = config
            return config

    def ensure_loaded(self) -> dict[str, Any]:
        """Read the current disk snapshot, or an empty config when none exists.

        The cache is deliberately not trusted for reads: an external process
        may have changed or corrupted the file since it was last loaded.
        """

        with self._lock:
            if self.path.exists():
                return self.load()
            return _default_config(self.camera_id)

    @property
    def config(self) -> dict[str, Any]:
        with self._lock:
            return self.ensure_loaded()

    @property
    def current(self) -> dict[str, Any] | None:
        return self.config.get("current")

    @property
    def current_version(self) -> int:
        return int(self.config.get("current_version", 0))

    def _resolve_reference_dir_value(self, value: str) -> tuple[Path, bool]:
        """Resolve a configured reference directory and enforce containment.

        Returns ``(path, trusted_absolute)``.  Relative values (including the
        default ``refs``) are resolved against the store directory and must not
        escape it, even through a symlink/junction.  An explicitly absolute
        value is trusted, but its final resolved path is still used.
        """

        if not isinstance(value, str) or not value.strip():
            raise ReferenceFrameError("reference_dir must be a non-empty string")
        candidate = Path(value).expanduser()
        if candidate.is_absolute():
            return candidate.resolve(), True
        base = self.path.parent.resolve()
        resolved = (base / candidate).resolve()
        try:
            resolved.relative_to(base)
        except ValueError as exc:
            raise ReferenceFrameError(
                "relative reference_dir escapes the config directory"
            ) from exc
        return resolved, False

    def _reference_dir_and_trust(self) -> tuple[Path, bool]:
        if self._reference_dir_override is not None:
            return self._reference_dir_override, True
        config = self.ensure_loaded() if self.path.exists() else None
        configured = config.get("reference_dir") if config else None
        if isinstance(configured, str) and configured.strip():
            return self._resolve_reference_dir_value(configured)
        return self._resolve_reference_dir_value("refs")

    def reference_dir(self) -> Path:
        """Resolved directory for clean reference frames."""

        return self._reference_dir_and_trust()[0]

    # ------------------------------------------------------------------ writing
    def _atomic_write(self, config: Mapping[str, Any]) -> None:
        """Write JSON via a same-directory temp file and ``os.replace``."""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
            )
            temp_path = Path(temp_name)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(config, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
        except OSError as exc:
            raise ConfigWriteError(
                "could not write calibration config; previous file was left in place"
            ) from exc
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    def write_config(self, config: Mapping[str, Any]) -> dict[str, Any]:
        """Validate a complete document and persist it only if it is safe.

        Whole-file replacement is deliberately narrow.  The on-disk snapshot
        is re-read under the lock and the candidate must be the next version
        that preserves the existing current entry; a corrupt disk file,
        version regression, version gap, stale equal-version replacement or
        history loss is refused.  Use :meth:`save_calibration` for normal
        updates.
        """

        with self._lock:
            try:
                validated = validate_config(config, self.limits)
                configured_dir = validated.get("reference_dir")
                if isinstance(configured_dir, str) and configured_dir.strip():
                    self._resolve_reference_dir_value(configured_dir)
            except RoiValidationError as exc:
                raise ConfigWriteError(f"refusing to write invalid config: {exc}") from exc
            except ReferenceFrameError as exc:
                raise ConfigWriteError(
                    f"refusing to write unsafe reference_dir: {exc}"
                ) from exc
            if self.path.exists():
                existing = self.load()
                old_version = int(existing["current_version"])
                new_version = int(validated["current_version"])
                if new_version < old_version:
                    raise ConfigWriteError(
                        "refusing version regression: on-disk config is newer"
                    )
                if new_version == old_version:
                    if validated != existing:
                        raise ConfigWriteError(
                            "refusing to overwrite a different config at the same "
                            "version (stale snapshot)"
                        )
                    self._config = validated
                    return validated
                if new_version != old_version + 1:
                    raise ConfigWriteError(
                        "refusing a config version gap over the on-disk snapshot"
                    )
                # The candidate must be exactly the on-disk history plus the
                # old current entry, truncated only by max_history.  This
                # rejects rewritten history entries, omitted entries and
                # silently dropped history (rollback depends on it).
                expected_history = list(existing.get("history", []))
                existing_current = existing.get("current")
                if existing_current is not None:
                    expected_history.append(existing_current)
                if self.max_history == 0:
                    expected_history = []
                elif len(expected_history) > self.max_history:
                    expected_history = expected_history[-self.max_history :]
                if validated.get("history", []) != expected_history:
                    raise ConfigWriteError(
                        "refusing to replace config history: candidate history "
                        "must be the on-disk history plus the old current "
                        "entry (truncated by max_history)"
                    )
            self._atomic_write(validated)
            self._config = validated
            return validated

    def save_calibration(
        self,
        *,
        bed_roi: Sequence[float],
        door_roi: Sequence[float] | None = None,
        confidence: float = 0.0,
        operator: str = "manual",
        source: str = "grid-api",
        reference: Mapping[str, Any] | None = None,
        homography: Any = None,
        notes: str = "",
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Append a new version, push the old current into history and write."""

        with self._lock:
            config = self.ensure_loaded()
            # Never overwrite a corrupt file: ensure_loaded() would have raised.
            try:
                bed, door = validate_calibration_rois(
                    bed_roi, door_roi, self.limits
                )
                _validate_reference(reference)
                if isinstance(confidence, bool) or not isinstance(
                    confidence, (int, float)
                ):
                    raise RoiValidationError("confidence must be a number")
                if not (0.0 <= float(confidence) <= 1.0):
                    raise RoiValidationError("confidence must be within [0, 1]")
                if not isinstance(operator, str) or not operator:
                    raise RoiValidationError("operator must be a non-empty string")
                if not isinstance(source, str) or not source:
                    raise RoiValidationError("source must be a non-empty string")
                if not isinstance(notes, str):
                    raise RoiValidationError("notes must be a string")
                homography_payload: list[list[float]] | None = None
                if homography is not None:
                    matrix = validate_homography(homography)
                    homography_payload = [
                        [float(v) for v in row] for row in matrix
                    ]
            except RoiValidationError as exc:
                raise ConfigWriteError(f"refusing to save invalid calibration: {exc}") from exc
            new_version = int(config.get("current_version", 0)) + 1
            entry: dict[str, Any] = {
                "version": new_version,
                "bed_roi": bed.to_list(),
                "door_roi": door.to_list() if door is not None else None,
                "confidence": float(confidence),
                "operator": operator,
                "source": source,
                "created_at": created_at
                if created_at is not None
                else iso_utc(self._now()),
                "reference": dict(reference) if reference is not None else None,
                "homography": homography_payload,
                "notes": notes,
            }
            history = list(config.get("history", []))
            old_current = config.get("current")
            if old_current is not None:
                history.append(old_current)
            if self.max_history == 0:
                history = []
            elif len(history) > self.max_history:
                history = history[-self.max_history :]
            candidate = {
                **config,
                "schema_version": SCHEMA_VERSION,
                "current_version": new_version,
                "current": entry,
                "history": history,
            }
            if self._reference_dir_override is not None:
                candidate["reference_dir"] = self._relative_reference_path(
                    self._reference_dir_override
                )
            try:
                validate_config(candidate, self.limits)
            except RoiValidationError as exc:
                raise ConfigWriteError(
                    f"refusing to save inconsistent calibration: {exc}"
                ) from exc
            validated = self.write_config(candidate)
            return validated["current"]

    # ----------------------------------------------------------------- rollback
    def rollback(self, version: int) -> dict[str, Any]:
        """Create a NEW version copying an old one; history is never deleted."""

        with self._lock:
            config = self.ensure_loaded()
            if isinstance(version, bool) or not isinstance(version, int):
                raise RoiStoreError("rollback version must be an integer")
            target: Mapping[str, Any] | None = None
            current = config.get("current")
            if current is not None and current.get("version") == version:
                target = current
            if target is None:
                for candidate in reversed(config.get("history", [])):
                    if candidate.get("version") == version:
                        target = candidate
                        break
            if target is None:
                raise RoiStoreError(
                    f"cannot roll back: version {version} is not in this config"
                )
            return self.save_calibration(
                bed_roi=target["bed_roi"],
                door_roi=target.get("door_roi"),
                confidence=float(target.get("confidence", 0.0)),
                operator="rollback",
                source=str(target.get("source", "grid-api")),
                reference=target.get("reference"),
                homography=target.get("homography"),
                notes=f"rollback to version {version}",
            )

    # --------------------------------------------------------------- references
    def _relative_reference_path(self, absolute: Path) -> str:
        base = self.path.parent.resolve()
        try:
            relative = os.path.relpath(absolute.resolve(), base)
        except ValueError:  # different drive on Windows
            return absolute.resolve().as_posix()
        relative_path = Path(relative)
        if relative.startswith("..") or relative_path.is_absolute():
            return absolute.resolve().as_posix()
        return relative_path.as_posix()

    def resolve_reference_path(self, value: str | os.PathLike[str]) -> Path:
        """Resolve a stored/CLI reference path without allowing ``..`` escapes."""

        if not isinstance(value, (str, os.PathLike)) or not str(value).strip():
            raise ReferenceFrameError("reference path must be a non-empty string")
        candidate = Path(value)
        if candidate.is_absolute():
            return candidate
        base = self.path.parent.resolve()
        resolved = (base / candidate).resolve()
        try:
            resolved.relative_to(base)
        except ValueError as exc:
            raise ReferenceFrameError(
                "relative reference path escapes the config directory"
            ) from exc
        return resolved

    def save_reference_frame(
        self,
        frame: np.ndarray | bytes,
        *,
        lighting: str = "unknown",
        extension: str = ".jpg",
        quality: int = 92,
    ) -> dict[str, str]:
        """Save a clean (grid-free) reference frame without overwriting.

        Returns ``{"path", "sha256", "lighting"}`` where ``path`` is relative to
        the config directory whenever possible.  Image bytes/content are never
        logged or embedded in exceptions.
        """

        if not isinstance(lighting, str):
            raise ReferenceFrameError("lighting must be a string")
        if extension not in {".jpg", ".jpeg", ".png"}:
            raise ReferenceFrameError("unsupported reference image extension")
        if isinstance(frame, np.ndarray):
            if frame.size == 0:
                raise ReferenceFrameError("reference frame is empty")
            encode_ext = ".png" if extension == ".png" else ".jpg"
            params = (
                []
                if encode_ext == ".png"
                else [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
            )
            try:
                ok, encoded = cv2.imencode(encode_ext, frame, params)
            except cv2.error as exc:
                raise ReferenceFrameError("reference frame could not be encoded") from exc
            if not ok:
                raise ReferenceFrameError("reference frame could not be encoded")
            payload = encoded.tobytes()
        elif isinstance(frame, (bytes, bytearray)):
            payload = bytes(frame)
            if not payload:
                raise ReferenceFrameError("reference frame is empty")
            if extension == ".png":
                if not payload.startswith(PNG_SIGNATURE):
                    raise ReferenceFrameError("reference bytes are not a PNG image")
            elif not payload.startswith(b"\xff\xd8"):
                raise ReferenceFrameError("reference bytes are not a JPEG image")
        else:
            raise ReferenceFrameError(
                "reference frame must be a numpy image or JPEG/PNG bytes"
            )
        directory, trusted = self._reference_dir_and_trust()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ReferenceFrameError(
                "reference directory could not be created"
            ) from exc
        resolved_after = directory.resolve()
        if not trusted:
            try:
                resolved_after.relative_to(self.path.parent.resolve())
            except ValueError as exc:
                raise ReferenceFrameError(
                    "reference directory resolves outside the config directory"
                ) from exc
        directory = resolved_after
        current = self._now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        timestamp = current.astimezone(timezone.utc).strftime("%Y%m%d_%H%M%S")
        target: Path | None = None
        for _ in range(20):
            candidate = directory / (
                f"ref_{timestamp}_{uuid.uuid4().hex[:8]}{extension}"
            )
            try:
                handle = open(candidate, "xb")
            except FileExistsError:
                continue
            except OSError as exc:
                raise ReferenceFrameError(
                    "reference frame could not be created"
                ) from exc
            target = candidate
            try:
                with handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                try:
                    candidate.unlink()
                except OSError:
                    pass
                raise ReferenceFrameError(
                    "reference frame could not be written"
                ) from exc
            break
        if target is None:
            raise ReferenceFrameError("could not allocate a unique reference name")
        digest = hashlib.sha256(payload).hexdigest()
        return {
            "path": self._relative_reference_path(target),
            "sha256": digest,
            "lighting": lighting,
        }

    def remove_unreferenced_reference(
        self, reference: Mapping[str, Any]
    ) -> bool:
        """Delete a reference file only if no config entry references it.

        Intended for cleaning up the just-created file after a failed config
        write.  The path must resolve like a normal stored reference, the file
        must still match the recorded SHA-256 and current/history must not
        mention it.  Returns True when a file was deleted.
        """

        with self._lock:
            _validate_reference(reference, field_name="reference")
            path_value = str(reference["path"])
            config = self.ensure_loaded()
            for entry in [config.get("current")] + list(config.get("history", [])):
                if not isinstance(entry, Mapping):
                    continue
                existing = entry.get("reference")
                if isinstance(existing, Mapping) and str(existing.get("path")) == path_value:
                    return False
            target = self.resolve_reference_path(path_value)
            for entry in [config.get("current")] + list(config.get("history", [])):
                if not isinstance(entry, Mapping):
                    continue
                existing = entry.get("reference")
                if not isinstance(existing, Mapping):
                    continue
                try:
                    if self.resolve_reference_path(str(existing.get("path"))) == target:
                        return False
                except ReferenceFrameError:
                    continue
            try:
                if not target.is_file() or target.is_symlink():
                    return False
                digest = hashlib.sha256(target.read_bytes()).hexdigest()
                if digest.lower() != str(reference["sha256"]).lower():
                    return False
                target.unlink()
            except OSError as exc:
                raise ReferenceFrameError(
                    "unreferenced reference frame could not be removed"
                ) from exc
            return True


__all__ = [
    "ConfigCorruptError",
    "ConfigNotFoundError",
    "ConfigWriteError",
    "DEFAULT_MAX_HISTORY",
    "ReferenceFrameError",
    "RoiStore",
    "RoiStoreError",
    "SCHEMA_VERSION",
    "validate_calibration_entry",
    "validate_config",
]
