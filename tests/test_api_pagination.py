"""P2: pagination uses the filtered total, not the page size."""
import pytest

from _api_helpers import START, client, web


@pytest.mark.parametrize('kind,default,maximum', [('events', 100, 500), ('exports', 50, 200)])
def test_pages_and_bounds(web, client, kind, default, maximum):
    url = '/api/' + kind
    ids = []
    for i in range(5):
        start = START + 1000 * i
        if kind == 'events':
            row = client.post(url, json=dict(start=start, end=start + 700,
                                             caption='door' if i % 2 else 'yard')).json()
            ids.append(row['event']['id'])
        else:
            ids.append(web.db.create_export_job(dict(id=f'exp-{i}', camera_id='camera1',
                                                      start_ms=start, end_ms=start + 700,
                                                      created_at_ms=start)))
    ids.reverse()
    page = client.get(url).json()
    assert (page['limit'], page['offset'], page['total']) == (default, 0, 5)
    assert [item['id'] for item in page['items']] == ids
    for offset in (0, 2, 4, 8):
        page = client.get(url, params=dict(offset=offset, limit=2)).json()
        assert (page['limit'], page['offset'], page['total']) == (2, offset, 5)
        assert [item['id'] for item in page['items']] == ids[offset:offset + 2]
    if kind == 'events':
        page = client.get(url, params=dict(q='door', limit=1, offset=1)).json()
        assert page['total'] == 2 and [item['id'] for item in page['items']] == [ids[3]]
    assert client.get(url, params={'limit': maximum}).status_code == 200
    for params in ({'limit': 0}, {'limit': maximum + 1}, {'offset': -1}, {'offset': 'abc'}):
        assert client.get(url, params=params).status_code == 422
