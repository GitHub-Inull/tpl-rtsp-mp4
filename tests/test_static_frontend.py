"""P1-05 / P2: static UI wiring checks, not a substitute for a browser."""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / 'static'
JS = (STATIC / 'app.js').read_text(encoding='utf-8')


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = {}
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if 'id' in attrs:
            assert attrs['id'] not in self.elements
            self.elements[attrs['id']] = attrs
        if tag == 'script':
            self.scripts.append(attrs.get('src'))


@pytest.fixture(scope='module')
def page():
    html = Page()
    html.feed((STATIC / 'index.html').read_text(encoding='utf-8'))
    html.close()
    return html


def function(name):
    # Restrict matches to one top-level function, ignoring comments/formatting.
    match = re.search(rf'\bfunction\s+{name}\s*\(.*?^\}}', JS, re.S | re.M)
    assert match, name
    code = re.sub(r'//[^\n]*', '', match.group())
    return re.sub(r'\s+', '', code).replace('"', "'")


def test_literal_dom_references(page):
    assert '/static/app.js' in page.scripts
    ids = set(re.findall(r'''(?:\$|document\.getElementById)\(\s*['"]([\w-]+)['"]\s*\)''', JS))
    assert {'play-btn', 'video', 'event-dialog'} <= ids <= page.elements.keys()


def test_event_jump_and_requests_preserve_subseconds(page):
    card = function('buildEventCard')
    assert 'eventWindow(event)' in card and 'setRangeInputs(range.start,range.end)' in card
    assert 'ms:total-base' in function('splitTimeForInput')
    assert '+readMsInput(msId)' in function('readTimeInput')
    for side in ('start', 'end'):
        attrs = page.elements[f'{side}-ms']
        assert (attrs['min'], attrs['max'], attrs['step']) == ('0', '999', '1')
        assert f'event.detection_{side}_ms' in function('eventWindow')
        assert f"$('{side}-ms').value=String({side}.ms)" in function('setRangeInputs')
        assert f"readTimeInput('{side}','{side}-ms')" in function('validateRange')
        for action, url in [('playRange', '/api/play'), ('createExport', '/api/exports')]:
            code = function(action)
            assert 'validateRange()' in code and f"api('{url}'," in code
            assert f'{side}:newDate(range.{side}).toISOString()' in code


def test_explicit_unchecked_transcode(page):
    assert page.elements['transcode']['type'] == 'checkbox'
    assert "$('transcode').checked=info.playback_transcode_default" in function('applyTranscodeInfo')
    play = function('playRange')
    assert "transcode=$('transcode').checked===true;" in play
    assert re.search(r'JSON\.stringify\(\{[^}]*,transcode(?::transcode)?,?\}', play)


@pytest.mark.parametrize('kind,loader', [('events', 'loadEvents'), ('exports', 'fetchExports')])
def test_pager_and_query(page, kind, loader):
    assert {f'{kind}-{suffix}' for suffix in ('pager', 'page-info', 'prev', 'next')} <= page.elements.keys()
    for button, delta in [('prev', -1), ('next', 1)]:
        assert f"$('{kind}-{button}').addEventListener('click',()=>changePage('{kind}',{delta}))" in function('init')
    code = function(loader)
    assert f'state.{kind}Offset' in code and 'payload.total' in code
    query = re.search(rf'/api/{kind}\?([^`]+)', code).group(1)
    assert {'limit=${limit}', 'offset=${offset}'} <= set(query.split('&'))


def test_health_polling_and_dynamic_tiles(page):
    assert 'startHealthPolling()' in function('init')
    assert re.search(r'setInterval\(.*loadHealth\(', function('startHealthPolling'))
    assert "api('/api/health')" in function('loadHealth')
    render = function('renderRichHealth')
    for field in ('recorder_online', 'recording', 'last_write_at_ms', 'disk_free_bytes',
                  'disk_total_bytes', 'pending_events', 'pending_exports', 'worker_healthy', 'indexer_healthy'):
        assert f'health.{field}' in render
    for tile in ('recorder', 'recording', 'last-write', 'latest', 'disk', 'pending', 'worker', 'indexer'):
        assert f"setHealthTile('{tile}'," in render
        assert {f'health-{tile}', f'health-{tile}-sub'} <= page.elements.keys()
    notes = function('buildHealthNotes')
    assert 'health.recorder_last_error' in notes and 'recorder_last_error_history' not in notes
