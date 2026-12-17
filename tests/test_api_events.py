"""P1-03 / P1-04: concurrent ingestion and staged detector/VLM updates."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from _api_helpers import START, WINDOW, client, web


def post(client, **fields):
    response = client.post('/api/events', json={**WINDOW, 'external_id': 'door-1', **fields})
    assert response.status_code == 200, response.text
    return response.json()


def test_detector_then_independent_vlm_updates(client):
    expected = {'person_count': 1, 'confidence': 0.9, 'source': 'detector'}
    first = post(client, **expected)
    assert first['created'] is True
    event_id = first['event']['id']
    for change in ({'caption': '有人经过'}, {'model': 'local'}, {'prompt_version': 'v1'},
                   {'caption_json': {'labels': ['person'], 'score': 0.95}},
                   {'model': 'new'}, {'prompt_version': 'v2'}, {'caption': '有人进门'}, {}):
        result = post(client, **change)
        expected.update(change)
        assert result['created'] is False
        event = result['event']
        assert event['id'] == event_id and event['revision'] == 1
        assert expected.items() <= event.items()
    assert client.get(f'/api/events/{event_id}').json() == event
    assert client.post('/api/events', json={**WINDOW, 'event_id': 'door-1'}).json()['event']['id'] == event_id
    assert client.get('/api/events').json()['total'] == 1


def test_concurrent_same_external_id(client, web):
    fields = [{'caption': 'entry'}, {'caption_json': {'count': 1}}, {'model': 'local'},
              {'prompt_version': 'v1'}, {'source': 'camera'}, {'confidence': 0.9},
              {'person_count': 1}, {}]
    barrier = Barrier(len(fields), timeout=15)

    def submit(change):
        barrier.wait()
        return post(client, **change)

    with ThreadPoolExecutor(max_workers=len(fields)) as pool:
        responses = list(pool.map(submit, fields))
    assert sum(r['created'] for r in responses) == 1
    ids = {r['event']['id'] for r in responses}
    assert len(ids) == web.db.count_events() == 1
    event = client.get(f'/api/events/{ids.pop()}').json()
    assert event['revision'] == 1
    for change in fields:
        assert change.items() <= event.items()


@pytest.mark.parametrize('change', [{'start': START + 50}, {'end': START + 800}])
def test_time_change_invalidates_generated_results(web, client, tmp_path, change):
    event = post(client, caption='entry')['event']
    clip, thumb = tmp_path / 'old.mp4', tmp_path / 'old.jpg'
    clip.touch()
    thumb.touch()
    web.db.update_event(event['id'], dict(clip_path=str(clip), clip_status='ready',
                                         thumbnail_path=str(thumb), thumbnail_status='ready'))
    ready = post(client)['event']
    assert ready['has_clip'] and ready['has_thumbnail']
    moved = post(client, **change)['event']
    assert moved['id'] == event['id'] and moved['revision'] == 2
    assert moved['caption'] == 'entry'
    for key, value in (WINDOW | change).items():
        assert moved[f'detection_{key}_ms'] == moved[f'clip_{key}_ms'] == value
    assert moved['clip_status'] == moved['thumbnail_status'] == 'pending'
    assert moved['clip_url'] is moved['thumbnail_url'] is None
    for resource in ('clip', 'thumbnail'):
        assert client.get(f"/api/events/{event['id']}/{resource}").status_code == 404
    assert post(client, **change)['event']['revision'] == 2
