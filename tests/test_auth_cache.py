"""Regression tests for the private/no-store cache policy (audit H1)."""
from fastapi.testclient import TestClient

from _api_helpers import WINDOW, anon_client, client, raw_client, web


def assert_no_store(response):
    headers = response.headers
    assert headers.get("cache-control", "").lower() == "private, no-store", headers
    assert headers.get("pragma", "").lower() == "no-cache", headers
    assert headers.get("expires") == "0", headers


def _assert_public_static_cacheable(response):
    # CSS/JS/HLS assets must be revalidated (no-cache) instead of being left
    # without a policy or forced private/no-store.  ETag/Last-Modified remain
    # available so a deploy cannot be masked by an indefinitely cached app.js.
    assert response.status_code == 200
    cache_control = response.headers.get("cache-control", "").lower()
    assert cache_control == "no-cache", response.headers
    assert "no-store" not in cache_control and "private" not in cache_control
    assert response.headers.get("etag") or response.headers.get("last-modified")


# ---- auth/session responses --------------------------------------------


def test_login_setup_logout_health_and_status_are_not_cacheable(web, anon_client):
    assert_no_store(anon_client.get("/api/health"))
    assert_no_store(anon_client.get("/api/auth/status"))
    assert_no_store(anon_client.get("/login"))

    setup = anon_client.post(
        "/api/setup", json={"username": "admin", "password": "admin-password-1"}
    )
    assert setup.status_code == 200
    assert_no_store(setup)

    logout = anon_client.post("/api/logout")
    assert logout.status_code == 200
    assert_no_store(logout)

    login = anon_client.post(
        "/api/login", json={"username": "admin", "password": "admin-password-1"}
    )
    assert login.status_code == 200
    assert_no_store(login)

    failed = anon_client.post(
        "/api/login", json={"username": "admin", "password": "wrong-password"}
    )
    assert failed.status_code == 401
    assert_no_store(failed)


def test_protected_pages_api_redirects_and_errors_are_not_cacheable(
    client, raw_client
):
    assert_no_store(client.get("/"))
    assert_no_store(client.get("/api/info"))
    assert_no_store(client.get("/api/me"))
    assert_no_store(client.get("/api/audit-logs"))
    assert_no_store(client.get("/docs"))

    redirect = raw_client.get("/", follow_redirects=False)
    assert redirect.status_code == 302
    assert_no_store(redirect)
    assert_no_store(raw_client.get("/api/info"))
    assert_no_store(raw_client.get("/api/health/"))
    assert_no_store(raw_client.get("/static/index.html", follow_redirects=False))

    # CSRF/validation/redirect/not-found errors are private too.
    assert_no_store(raw_client.post("/api/rescan"))
    assert_no_store(client.post("/api/play", json={"start": 1, "end": 1}))
    assert_no_store(client.get("/api/audit-logs", params={"limit": 0}))
    assert_no_store(client.get("/api/exports/missing"))
    assert_no_store(client.get("/api/events/missing"))


def test_public_static_assets_keep_their_cache_policy(raw_client):
    for path in ("/static/app.js", "/static/style.css", "/static/hls.min.js"):
        _assert_public_static_cacheable(raw_client.get(path))


def test_static_login_html_is_public_but_no_store(raw_client):
    response = raw_client.get("/static/login.html")
    assert response.status_code == 200
    assert_no_store(response)


def test_static_spa_html_alias_is_not_public(raw_client):
    response = raw_client.get("/static/index.html", follow_redirects=False)
    assert response.status_code in {302, 404}
    assert response.status_code != 200
    assert_no_store(response)


# ---- media 200/206 / crumb responses -----------------------------------


def test_event_clip_thumbnail_and_export_download_are_not_cacheable(
    client, web, tmp_path
):
    event_id = client.post("/api/events", json=WINDOW).json()["event"]["id"]
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"0123456789abcdef" * 32)
    thumb = tmp_path / "thumb.jpg"
    thumb.write_bytes(b"\xff\xd8\xff\xe0" + b"j" * 100)
    web.db.update_event(
        event_id,
        {
            "clip_path": str(clip),
            "clip_status": "ready",
            "thumbnail_path": str(thumb),
            "thumbnail_status": "ready",
        },
    )

    full = client.get(f"/api/events/{event_id}/clip")
    assert full.status_code == 200
    assert_no_store(full)
    part = client.get(f"/api/events/{event_id}/clip", headers={"Range": "bytes=0-7"})
    assert part.status_code == 206
    assert part.headers.get("content-range", "").startswith("bytes 0-7/")
    assert_no_store(part)

    thumb_response = client.get(f"/api/events/{event_id}/thumbnail")
    assert thumb_response.status_code == 200
    assert_no_store(thumb_response)

    output = tmp_path / "download.mp4"
    output.write_bytes(b"x" * 100)
    job_id = "cache-job-1"
    web.db.create_export_job(
        dict(
            id=job_id,
            camera_id="camera1",
            start_ms=WINDOW["start"],
            end_ms=WINDOW["end"],
            output_path=str(output),
            log_path=None,
        )
    )
    web.db.update_export_job(
        job_id, {"status": "done", "output_path": str(output), "finished_at_ms": 1}
    )
    download = client.get(f"/api/exports/{job_id}/download")
    assert download.status_code == 200
    assert_no_store(download)
    download_part = client.get(
        f"/api/exports/{job_id}/download", headers={"Range": "bytes=0-3"}
    )
    assert download_part.status_code == 206
    assert_no_store(download_part)


def test_segment_thumbnail_cache_header_is_overridden(client, web, tmp_path):
    source = tmp_path / "segment.mp4"
    source.write_bytes(b"x" * 1000)
    web.db.upsert_segment(
        dict(
            camera_id="camera1",
            path=str(source),
            start_ms=WINDOW["start"],
            end_ms=WINDOW["end"],
            duration_ms=700,
            size_bytes=1000,
            keyframes_ms="[0]",
            mtime_ns=source.stat().st_mtime_ns,
        )
    )
    segment_id = web.db.get_segment(str(source))["id"]
    cache_dir = web.settings.cache_dir / "segment-thumbnails"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / f"{segment_id}.jpg").write_bytes(b"\xff\xd8thumb")
    response = client.get(f"/api/segments/{segment_id}/thumbnail")
    assert response.status_code == 200
    assert_no_store(response)


def test_hls_and_live_media_are_not_cacheable(client, web, tmp_path, monkeypatch):
    playlist = tmp_path / "index.m3u8"
    playlist.write_text("#EXTM3U\n", encoding="ascii")
    segment = tmp_path / "seg-000000.m4s"
    segment.write_bytes(b"segment-bytes" * 16)
    monkeypatch.setattr(
        web.hls_manager,
        "resolve_file",
        lambda session_id, filename: playlist if filename == "index.m3u8" else segment,
    )
    monkeypatch.setattr(
        web.live_manager, "resolve_file", lambda session_id, filename: segment
    )

    hls_playlist = client.get("/hls/session-1/index.m3u8")
    assert hls_playlist.status_code == 200
    assert_no_store(hls_playlist)
    hls_segment = client.get("/hls/session-1/seg-000000.m4s")
    assert hls_segment.status_code == 200
    assert_no_store(hls_segment)
    hls_part = client.get(
        "/hls/session-1/seg-000000.m4s", headers={"Range": "bytes=0-3"}
    )
    assert hls_part.status_code == 206
    assert_no_store(hls_part)

    live_playlist = client.get("/live/session-1/index.m3u8")
    assert live_playlist.status_code == 200
    assert_no_store(live_playlist)
    live_segment = client.get("/live/session-1/seg-000000.m4s")
    assert live_segment.status_code == 200
    assert_no_store(live_segment)


def test_public_static_response_with_stale_cookie_is_not_cached(raw_client, web):
    # An invalid session cookie gets cleared; that response must not be
    # shared-cacheable even though the path is a public static asset.
    response = raw_client.get(
        "/static/app.js", headers={"Cookie": "tpl_session=stale-or-bogus"}
    )
    assert response.status_code == 200
    assert "max-age=0" in response.headers.get("set-cookie", "").lower()
    assert_no_store(response)


def test_unhandled_server_error_is_no_store_and_does_not_leak(web, monkeypatch):
    def boom():
        raise RuntimeError("synthetic internal failure")

    monkeypatch.setattr(web.db, "count_users", boom)
    session = TestClient(web.app, raise_server_exceptions=False)
    try:
        response = session.get("/api/auth/status")
    finally:
        session.close()
    assert response.status_code == 500
    assert_no_store(response)
    assert "synthetic internal failure" not in response.text
    assert response.json() == {"detail": "internal server error"}
