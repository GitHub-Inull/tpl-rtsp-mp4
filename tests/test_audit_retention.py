"""Audit-log retention and expired-session cleanup in RetentionManager."""
from dataclasses import replace

from app import retention
from app.auth import hash_password, hash_session_token
from _backend_helpers import DAY, NOW


def _manager(backend_settings, backend_db, monkeypatch):
    monkeypatch.setattr(retention, "now_ms", lambda: NOW)
    return retention.RetentionManager(backend_settings, backend_db)


def _session_rows(backend_db):
    conn = backend_db.connect()
    try:
        return {
            row["token_hash"]
            for row in conn.execute("SELECT token_hash FROM auth_sessions").fetchall()
        }
    finally:
        conn.close()


def test_audit_logs_are_pruned_only_when_configured(backend_settings, backend_db, monkeypatch):
    manager = _manager(backend_settings, backend_db, monkeypatch)
    db = backend_db
    user = db.create_user("alice", hash_password("alice-password-1"))
    old_hash = hash_session_token("old-session")
    live_hash = hash_session_token("live-session")
    db.create_session(old_hash, user["id"], NOW - 1)
    db.create_session(live_hash, user["id"], NOW + DAY)
    db.insert_audit_log(action="audit.old", ts_ms=NOW - 2 * DAY)
    db.insert_audit_log(action="audit.boundary", ts_ms=NOW - DAY)
    db.insert_audit_log(action="audit.new", ts_ms=NOW - 1000)

    # AUDIT_LOG_RETENTION_DAYS defaults to 0: audit rows are not deleted, but
    # expired sessions are pruned unconditionally.
    result = manager.run_once()
    assert result["errors"] == 0
    assert result["audit_logs"] == 0 and result["sessions"] == 1
    assert db.count_audit_logs() == 3
    assert _session_rows(db) == {live_hash}
    assert manager.last_deleted["audit_logs"] == 0

    # With a configured retention window the old row is removed; the exact
    # boundary and newer rows survive.
    manager.settings = replace(manager.settings, audit_log_retention_days=1)
    result = manager.run_once()
    assert result["errors"] == 0
    assert result["audit_logs"] == 1 and result["sessions"] == 0
    assert [row["action"] for row in db.list_audit_logs(limit=100)] == [
        "audit.new",
        "audit.boundary",
    ]
    assert manager.health_fields()["retention_enabled"] is True
    assert manager.health_fields()["retention_last_deleted_audit_logs"] == 1

    # The live session is still present and the retention cleanup is idempotent.
    assert _session_rows(db) == {live_hash}
    assert manager.run_once()["audit_logs"] == 0
    assert db.count_audit_logs() == 2


def test_audit_cleanup_failure_is_reported_without_losing_rows(
    backend_settings, backend_db, monkeypatch
):
    manager = _manager(backend_settings, backend_db, monkeypatch)
    manager.settings = replace(manager.settings, audit_log_retention_days=1)
    db = backend_db
    db.insert_audit_log(action="audit.old", ts_ms=NOW - 2 * DAY)

    def fail(_cutoff):
        raise RuntimeError("audit table busy")

    monkeypatch.setattr(db, "delete_audit_logs_older_than", fail)
    result = manager.run_once()
    assert result["audit_logs"] == 0
    assert result["errors"] == 1
    assert "audit table busy" in (manager.last_error or "")
    assert db.count_audit_logs() == 1


def test_audit_retention_flag_controls_cleanup(backend_settings, backend_db):
    manager = retention.RetentionManager(
        replace(backend_settings, audit_log_retention_days=1), backend_db
    )
    assert manager.audit_log_retention_enabled is True
    assert retention.RetentionManager(
        backend_settings, backend_db
    ).audit_log_retention_enabled is False
