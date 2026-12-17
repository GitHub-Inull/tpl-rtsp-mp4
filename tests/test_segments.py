"""分片 browser API: paginated segments, timestamps and thumbnails."""

from pathlib import Path

from _api_helpers import START, client, web


def _add_segment(web, name, start, duration=30000, status='available', size=1234):
    path = web.settings.record_camera_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'x' * size)
    return web.db.upsert_segment(
        dict(
            camera_id='camera1',
            path=str(path),
            start_ms=start,
            end_ms=start + duration,
            duration_ms=duration,
            size_bytes=size,
            mtime_ns=path.stat().st_mtime_ns,
            video_codec='hevc',
            width=3840,
            height=2160,
            keyframes_ms='[0,2000]',
            status=status,
        )
    )


def test_segments_are_newest_first_and_do_not_expose_paths(client, web):
    first = _add_segment(web, 'a.mp4', START, 30000)
    second = _add_segment(web, 'b.mp4', START + 30000, 30000)
    _add_segment(web, 'gone.mp4', START + 60000, 30000, status='missing')
    response = client.get('/api/segments')
    assert response.status_code == 200
    data = response.json()
    assert data['total'] == 2 and data['limit'] == 12 and data['offset'] == 0
    items = data['items']
    assert [i['id'] for i in items] == [second, first]
    assert 'path' not in items[0]
    assert items[0]['start_ms'] == START + 30000
    assert items[0]['end_ms'] == START + 60000
    assert items[0]['duration_ms'] == 30000
    assert items[0]['video_codec'] == 'hevc'
    assert items[0]['width'] == 3840 and items[0]['height'] == 2160
    assert items[0]['size_bytes'] == 1234
    assert items[0]['thumbnail_url'] == f"/api/segments/{second}/thumbnail"
    assert items[1]['thumbnail_url'] == f"/api/segments/{first}/thumbnail"


def test_segments_pagination_and_filter(client, web):
    for index in range(5):
        _add_segment(web, f'seg-{index}.mp4', START + index * 30000, 30000)
    first = client.get('/api/segments?limit=2&offset=0').json()
    second = client.get('/api/segments?limit=2&offset=2').json()
    assert first['total'] == second['total'] == 5
    assert len(first['items']) == len(second['items']) == 2
    assert first['items'][0]['start_ms'] == START + 120000
    assert second['items'][0]['start_ms'] == START + 60000
    assert all(i['id'] != j['id'] for i in first['items'] for j in second['items'])


def test_segment_thumbnail_cache_and_missing(client, web, monkeypatch):
    segment = _add_segment(web, 'thumb.mp4', START, 30000)
    calls = []

    def fake_extract(settings, source, offset_ms, output_path, width=320):
        calls.append((source, offset_ms, width))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b'\xff\xd8\xff\xd9')

    monkeypatch.setattr(web, 'extract_thumbnail', fake_extract)
    response = client.get(f'/api/segments/{segment}/thumbnail')
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('image/jpeg')
    assert response.content.startswith(b'\xff\xd8')
    assert calls == [(web.settings.record_camera_dir / 'thumb.mp4', 1000, 320)]

    # Cached JPEG is served without another FFmpeg call.
    assert client.get(f'/api/segments/{segment}/thumbnail').status_code == 200
    assert len(calls) == 1

    # Removing the recording makes the route 404 even though a cached thumb
    # exists; the browser should not display stale content for a missing file.
    (web.settings.record_camera_dir / 'thumb.mp4').unlink()
    assert client.get(f'/api/segments/{segment}/thumbnail').status_code == 404
    assert client.get('/api/segments/999999/thumbnail').status_code == 404


def test_segment_thumbnail_failure_is_service_unavailable(client, web, monkeypatch):
    segment = _add_segment(web, 'broken.mp4', START, 30000)

    def fail(*args, **kwargs):
        raise web.MediaError('ffmpeg failed')

    monkeypatch.setattr(web, 'extract_thumbnail', fail)
    response = client.get(f'/api/segments/{segment}/thumbnail')
    assert response.status_code == 503
