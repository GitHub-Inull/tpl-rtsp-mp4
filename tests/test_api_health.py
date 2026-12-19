"""P1-05: recorder status is independent of the web container's readiness."""
import pytest

from app.recorder_status import build_status_payload, write_status_atomic
from _api_helpers import START, WINDOW, client, web

FIELDS = set('''ok camera_id database recorder_online recording last_write_at_ms
    last_segment_end_ms current_segment_bytes disk_free_bytes disk_total_bytes
    pending_events pending_exports indexer_healthy worker_healthy indexer_last_scan_ms
    worker_last_heartbeat_ms recorder_last_error recorder_last_error_history
    recorder_last_error_at_ms'''.split())


@pytest.fixture
def snapshot(web, client, monkeypatch):
    # Fixed clock and component heartbeats; the DB, status file and disk are real.
    monkeypatch.setattr(web, 'now_ms', lambda: START)
    monkeypatch.setattr(web.worker, 'health_fields', lambda now: dict(
        worker_healthy=True, worker_last_heartbeat_ms=now))
    monkeypatch.setattr(web.indexer, 'health_fields', lambda now: dict(
        indexer_healthy=True, indexer_last_scan_ms=now, indexer_last_error=''))

    def read():
        for endpoint in ('health', 'status'):
            response = client.get('/api/' + endpoint)
            assert response.status_code == 200
            data = response.json()
            assert FIELDS <= data.keys()
            if endpoint == 'health':
                health = data
            else:
                assert {'latest_end_ms', 'server_time_ms', 'indexer_last_error'} <= data.keys()
                for key in FIELDS - {'disk_free_bytes'}:
                    assert data[key] == health[key], key
        return health
    return read


def write(web, **changes):
    payload = build_status_payload('camera1')
    payload.update(online=True, recording=True, updated_at_ms=START, last_write_at_ms=START,
                   last_error='camera timeout', last_error_at_ms=START - 3000, ffmpeg_pid=4321)
    payload.update(changes)
    write_status_atomic(web.settings.recorder_status_path, payload)


def test_missing_recorder_and_queue_counts(snapshot, client, web):
    h = snapshot()
    assert h['ok'] is h['database'] is True
    assert h['recorder_online'] is h['recording'] is False
    assert h['recorder_last_error'] == h['recorder_last_error_history'] == ''
    assert h['disk_total_bytes'] >= h['disk_free_bytes'] > 0
    assert h['pending_events'] == h['pending_exports'] == h['last_segment_end_ms'] == 0
    assert client.post('/api/events', json=WINDOW).status_code == 200
    web.db.create_export_job(dict(id='one', camera_id='camera1', start_ms=START, end_ms=START+700))
    h = snapshot()
    assert h['pending_events'] == h['pending_exports'] == 1


@pytest.mark.parametrize('changes,online', [({'online': False}, False),
    ({'updated_at_ms': START - 16000}, False), ({'recording': False}, True),
    ({'last_write_at_ms': START - 31000}, True), ({'last_write_at_ms': 0}, True)])
def test_recorder_failure_then_recovery(snapshot, web, tmp_path, changes, online):
    write(web, **changes)
    h = snapshot()
    assert h['ok'] is True and h['recorder_online'] is online and h['recording'] is False
    assert h['recorder_last_error'] == h['recorder_last_error_history'] == 'camera timeout'
    segment = tmp_path / 'current.mp4'
    segment.write_bytes(b'x' * 1234)
    write(web, last_segment_path=str(segment))
    h = snapshot()
    assert h['ok'] is h['recorder_online'] is h['recording'] is True
    assert h['recorder_last_error'] == '' and h['recorder_last_error_history'] == 'camera timeout'
    assert h['recorder_last_error_at_ms'] == START - 3000
    assert h['current_segment_bytes'] == 1234 and h['last_write_at_ms'] == START
    assert h['ffmpeg_pid'] == 4321


@pytest.mark.parametrize('failed', ['database', 'worker_healthy', 'indexer_healthy'])
def test_web_unhealthy_still_http_200(snapshot, web, monkeypatch, failed):
    write(web)
    if failed == 'database':
        monkeypatch.setattr(web.db, 'ping', lambda: False)
    else:
        component = web.worker if failed == 'worker_healthy' else web.indexer
        previous = component.health_fields
        monkeypatch.setattr(component, 'health_fields', lambda now: previous(now) | {failed: False})
    h = snapshot()
    assert h['recording'] is True and h[failed] is h['ok'] is False


def test_real_web_http_smoke(web, monkeypatch):
    """Exercise lifespan, static files and the actual Docker web probe together."""
    import socket
    import time
    from threading import Thread

    import httpx
    import uvicorn
    from scripts.healthcheck import check_http_health

    monkeypatch.setenv('NO_PROXY', '*')
    monkeypatch.setenv('no_proxy', '*')

    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(web.app, log_config=None, access_log=False, ws='none', lifespan='on')
        server = uvicorn.Server(config)
        thread = Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            with httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False) as http:
                # Without a session the SPA redirects to /login, while the
                # health probe and static assets stay public.
                page = http.get('/')
                assert page.status_code == 302 and page.headers.get('location') == '/login'
                assert http.get('/login').status_code == 200
                assert http.get('/static/app.js').status_code == 200
                # First-run setup establishes the session cookie; the SPA is
                # then reachable with that cookie.
                setup = http.post(
                    '/api/setup',
                    json={'username': 'smoke-admin', 'password': 'smoke-password-123'},
                    headers={'X-Requested-With': 'XMLHttpRequest'},
                )
                assert setup.status_code == 200, setup.text
                assert '/static/app.js' in http.get('/').text
                health = http.get('/api/health').json()
                while not health['ok'] and time.monotonic() < deadline:
                    time.sleep(0.05)
                    health = http.get('/api/health').json()
                assert FIELDS <= health.keys() and health['ok'] is True
                assert health['worker_last_heartbeat_ms'] > 0
                assert health['recorder_online'] is False
                assert check_http_health(port=port, require_components=True) == []
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()
