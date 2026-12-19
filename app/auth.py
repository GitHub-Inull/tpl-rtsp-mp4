"""Password hashing, session tokens and login throttling helpers.

Only the Python standard library is used.  Passwords are never stored or
logged in plaintext: ``hash_password`` returns a self-describing
``pbkdf2_sha256$<iterations>$<salt-hex>$<hash-hex>`` string and
``verify_password`` compares the derived key in constant time.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from typing import Any

# ---- constants ----------------------------------------------------------

SESSION_COOKIE_NAME = "tpl_session"

# PBKDF2-HMAC-SHA256.  The contract requires at least 210000 iterations; the
# iteration count is stored in each hash so it can be raised later without
# invalidating existing passwords.
PBKDF2_ALGORITHM = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 210_000
_PBKDF2_SALT_BYTES = 16
_PBKDF2_DERIVED_BYTES = 32
# Bound the work an unexpected/malicious stored hash can trigger.
_MAX_VERIFY_ITERATIONS = 10_000_000

USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_.-]{3,32}")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 200
# Audit actors "anonymous" and "api-token" are reserved so a real account can
# never collide with unauth/device audit identities (case-insensitive).
RESERVED_USERNAMES = frozenset({"anonymous", "api-token"})


# ---- validation ---------------------------------------------------------


def is_reserved_username(username: Any) -> bool:
    return isinstance(username, str) and username.casefold() in RESERVED_USERNAMES


def is_valid_username(username: Any) -> bool:
    """Return True for 3-32 ASCII letters/digits/underscore/dot/dash.

    Reserved audit identities (anonymous, api-token) are never valid account
    names, regardless of case.
    """
    return (
        isinstance(username, str)
        and USERNAME_PATTERN.fullmatch(username) is not None
        and not is_reserved_username(username)
    )


def is_valid_password(password: Any) -> bool:
    return (
        isinstance(password, str)
        and MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH
    )


def validate_username(username: Any) -> str:
    if not is_valid_username(username):
        raise ValueError(
            "username must be 3-32 characters of A-Z, a-z, 0-9, underscore, dot or dash"
        )
    return username


def validate_password(password: Any) -> str:
    if not is_valid_password(password):
        raise ValueError(
            f"password must be {MIN_PASSWORD_LENGTH}-{MAX_PASSWORD_LENGTH} characters"
        )
    return password


# ---- password hashing ---------------------------------------------------


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Hash a password with a fresh random salt (PBKDF2-HMAC-SHA256)."""
    iterations = int(iterations)
    if iterations < 1:
        raise ValueError("iterations must be positive")
    if not isinstance(password, str):
        raise TypeError("password must be a string")
    salt = secrets.token_bytes(_PBKDF2_SALT_BYTES)
    derived = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
        dklen=_PBKDF2_DERIVED_BYTES,
    )
    return f"{PBKDF2_ALGORITHM}${iterations}${salt.hex()}${derived.hex()}"


def _parse_hash(stored: Any) -> tuple[int, bytes, bytes] | None:
    if not isinstance(stored, str):
        return None
    parts = stored.split("$")
    if len(parts) != 4 or parts[0] != PBKDF2_ALGORITHM:
        return None
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except (TypeError, ValueError):
        return None
    if iterations < 1 or iterations > _MAX_VERIFY_ITERATIONS:
        return None
    if len(salt) < 8 or len(expected) < 16:
        return None
    return iterations, salt, expected


def verify_password(password: str, stored_hash: Any) -> bool:
    """Constant-time verification of a password against a stored hash.

    Invalid/corrupt stored values return False rather than raising; callers
    must still treat them as a failed login.
    """
    if not isinstance(password, str):
        return False
    parsed = _parse_hash(stored_hash)
    if parsed is None:
        return False
    iterations, salt, expected = parsed
    try:
        derived = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            iterations,
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(derived, expected)


# A fixed, never-valid hash used to spend comparable time when a username does
# not exist.  This reduces (but cannot eliminate) timing-based user enumeration.
DUMMY_PASSWORD_HASH = hash_password("this-password-is-not-used-for-any-account")


# ---- session tokens -----------------------------------------------------


def generate_session_token() -> str:
    """Return a URL-safe session token with at least 256 bits of entropy."""
    return secrets.token_urlsafe(32)


def hash_session_token(token: str) -> str:
    """Hash a session token for storage; only this hash is persisted."""
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


# ---- login throttling ---------------------------------------------------


class LoginAttemptLimiter:
    """In-memory failed-login limiter keyed by IP + username.

    A sliding lockout window of ``lockout_seconds`` holds the most recent
    failed attempts.  Once the number of failures inside the window reaches
    ``max_attempts`` the key is blocked.  ``lockout_seconds == 0`` disables
    locking (attempts are not stored at all).  The store is bounded so an
    attacker cannot grow it without limit.

    ``try_acquire`` atomically reserves one attempt slot (failures plus
    in-flight reservations count toward the limit).  Callers must finish with
    exactly one of ``complete_failure``, ``complete_success``/``reset`` or
    ``cancel`` (for unexpected errors) so concurrent requests cannot all pass
    the old separate pre-check.  ``reservation_ttl_ms`` bounds a leaked
    reservation from a crashed request.
    """

    def __init__(
        self,
        max_attempts: int = 10,
        lockout_seconds: int = 900,
        *,
        max_keys: int = 50_000,
        reservation_ttl_ms: int = 30_000,
    ):
        self.max_attempts = max(1, int(max_attempts))
        self.lockout_seconds = max(0, int(lockout_seconds))
        self.max_keys = max(1, int(max_keys))
        self.reservation_ttl_ms = max(1, int(reservation_ttl_ms))
        self._attempts: dict[str, list[int]] = {}
        self._inflight: dict[str, list[int]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _timestamp(now_ms: int | None) -> int:
        if now_ms is not None:
            return int(now_ms)
        return int(time.time() * 1000)

    def _prune_locked(self, key: str, now: int) -> list[int]:
        window_ms = self.lockout_seconds * 1000
        attempts = self._attempts.get(key)
        if attempts is None:
            return []
        cutoff = now - window_ms
        fresh = [stamp for stamp in attempts if stamp > cutoff]
        if fresh:
            self._attempts[key] = fresh
        else:
            self._attempts.pop(key, None)
        return fresh

    def _prune_inflight_locked(self, key: str, now: int) -> list[int]:
        reservations = self._inflight.get(key)
        if reservations is None:
            return []
        cutoff = now - self.reservation_ttl_ms
        fresh = [stamp for stamp in reservations if stamp > cutoff]
        if fresh:
            self._inflight[key] = fresh
        else:
            self._inflight.pop(key, None)
        return fresh

    def _drop_one_locked(self, key: str, now: int) -> None:
        reservations = self._prune_inflight_locked(key, now)
        if reservations:
            reservations.pop()
        if reservations:
            self._inflight[key] = reservations
        else:
            self._inflight.pop(key, None)

    def _active_locked(self, key: str, now: int) -> int:
        failures = self._prune_locked(key, now)
        reservations = self._prune_inflight_locked(key, now)
        return len(failures) + len(reservations)

    def is_blocked(self, key: str, *, now_ms: int | None = None) -> bool:
        if self.lockout_seconds <= 0:
            return False
        now = self._timestamp(now_ms)
        with self._lock:
            return self._active_locked(key, now) >= self.max_attempts

    def try_acquire(self, key: str, *, now_ms: int | None = None) -> bool:
        """Atomically reserve one attempt slot.

        Returns False when the key is already at/over its attempt limit,
        including failures plus attempts still being verified concurrently.
        """
        if self.lockout_seconds <= 0:
            return True
        now = self._timestamp(now_ms)
        with self._lock:
            if self._active_locked(key, now) >= self.max_attempts:
                return False
            self._inflight.setdefault(key, []).append(now)
            if len(self._inflight) + len(self._attempts) > self.max_keys:
                self._evict_locked(now)
            return True

    def complete_failure(self, key: str, *, now_ms: int | None = None) -> int:
        """Release one reservation and record a failed attempt."""
        if self.lockout_seconds <= 0:
            return 0
        now = self._timestamp(now_ms)
        with self._lock:
            self._drop_one_locked(key, now)
            attempts = self._prune_locked(key, now)
            attempts.append(now)
            self._attempts[key] = attempts
            if len(self._attempts) + len(self._inflight) > self.max_keys:
                self._evict_locked(now)
            return len(attempts)

    def record_failure(self, key: str, *, now_ms: int | None = None) -> int:
        """Legacy helper: record a failure without a reservation."""
        if self.lockout_seconds <= 0:
            return 0
        now = self._timestamp(now_ms)
        with self._lock:
            attempts = self._prune_locked(key, now)
            attempts.append(now)
            self._attempts[key] = attempts
            if len(self._attempts) + len(self._inflight) > self.max_keys:
                self._evict_locked(now)
            return len(attempts)

    def cancel(self, key: str, *, now_ms: int | None = None) -> None:
        """Release one reservation without recording a failure."""
        if self.lockout_seconds <= 0:
            return
        now = self._timestamp(now_ms)
        with self._lock:
            self._drop_one_locked(key, now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._attempts.pop(key, None)
            self._inflight.pop(key, None)

    def complete_success(self, key: str) -> None:
        """Clear failures and reservations after a successful login."""
        self.reset(key)

    def clear(self) -> None:
        with self._lock:
            self._attempts.clear()
            self._inflight.clear()

    def _evict_locked(self, now: int) -> None:
        # Drop expired keys first; if the store is still too large, evict the
        # oldest keys (dict insertion order) so memory stays bounded.
        keys = list(dict.fromkeys([*self._attempts, *self._inflight]))
        for candidate in keys:
            self._prune_locked(candidate, now)
            self._prune_inflight_locked(candidate, now)
        keys = list(dict.fromkeys([*self._attempts, *self._inflight]))
        excess = len(keys) - self.max_keys
        if excess > 0:
            for candidate in keys[:excess]:
                self._attempts.pop(candidate, None)
                self._inflight.pop(candidate, None)
