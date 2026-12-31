"""P1-05 / P2: static UI wiring checks, not a substitute for a browser."""
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / 'static'
# The SPA template is intentionally outside the public static tree (M4).
TEMPLATE = Path(__file__).resolve().parents[1] / 'app' / 'templates' / 'index.html'
TEMPLATE_HTML = TEMPLATE.read_text(encoding='utf-8')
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
    html.feed(TEMPLATE_HTML)
    html.close()
    return html


def function(name):
    # Restrict matches to one top-level function, ignoring comments/formatting.
    match = re.search(rf'\bfunction\s+{name}\s*\(.*?^\}}', JS, re.S | re.M)
    assert match, name
    code = re.sub(r'//[^\n]*', '', match.group())
    return re.sub(r'\s+', '', code).replace('"', "'")


def test_literal_dom_references(page):
    assert any(src and src.startswith('/static/app.js') for src in page.scripts)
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
    body = re.search(r'JSON\.stringify\(\{(.*?)\}', play).group(1)
    assert re.search(r'(?:^|,)transcode(?::transcode)?(?:,|$)', body)


def test_allow_gaps_is_opt_in_playback_only(page):
    allow = page.elements['allow-gaps']
    assert allow['type'] == 'checkbox'
    assert 'checked' not in allow
    assert '允许跳过缺口播放（仅本次回放）' in TEMPLATE_HTML
    play = function('playRange')
    assert "allowGaps=$('allow-gaps').checked===true;" in play
    body = re.search(r'JSON\.stringify\(\{(.*?)\}', play).group(1)
    assert re.search(r'(?:^|,)allow_gaps:allowGaps(?:,|$)', body)
    assert "setAllowGapsState(true,response.missing_intervals)" in play
    export_code = function('createExport')
    assert 'allow_gaps' not in export_code
    assert 'allow-gaps' not in export_code
    stop = function('stopPlayback')
    assert 'allowGapsState' in stop or 'allowGapsSessionId' in stop
    cleanup = function('setAllowGapsState')
    assert 'allow-gaps-notice' in cleanup
    assert 'formatRangePrecise' in cleanup
    assert 'state.allowGapsSessionId' in function('stopPlayback')


@pytest.mark.parametrize('kind,loader', [('events', 'loadEvents'), ('exports', 'fetchExports'),
                                         ('segments', 'fetchSegments')])
def test_pager_and_query(page, kind, loader):
    assert {f'{kind}-{suffix}' for suffix in ('pager', 'page-info', 'prev', 'next')} <= page.elements.keys()
    for button, delta in [('prev', -1), ('next', 1)]:
        assert f"$('{kind}-{button}').addEventListener('click',()=>changePage('{kind}',{delta}))" in function('init')
    code = function(loader)
    assert f'state.{kind}Offset' in code and 'payload.total' in code
    query = re.search(rf'/api/{kind}\?([^`]+)', code).group(1)
    # List loaders may append an optional `${audit}` suffix for user-triggered
    # requests; the required paging params must still be present.
    query = re.sub(r'\$\{audit\}$', '', query)
    assert {'limit=${limit}', 'offset=${offset}'} <= set(query.split('&'))


def test_tabs_include_segments_events_users_and_audit(page):
    html = TEMPLATE_HTML
    tabs = re.findall(r'<button class="tab[^"]*" data-tab="([^"]+)">([^<]+)</button>', html)
    assert tabs == [
        ('playback', '回放与导出'),
        ('segments', '分片'),
        ('events', '事件'),
        ('yolo', 'YOLO 监控'),
        ('users', '用户'),
        ('audit', '行为日志'),
    ]
    assert page.elements['segments-pager'] is not None
    assert page.elements['segments-count'] is not None
    assert {'tab-segments', 'segment-grid', 'segments-empty',
            'segments-prev', 'segments-next', 'segments-page-info'} <= page.elements.keys()
    assert {'tab-users', 'tab-audit', 'tab-yolo', 'yolo-preview',
            'yolo-draw-target', 'yolo-confirm', 'yolo-reject'} <= page.elements.keys()


def test_live_default_button_and_playback_wiring(page):
    html = TEMPLATE_HTML
    assert html.index('id="live-btn"') < html.index('id="play-btn"')
    assert page.elements['live-btn']['type'] == 'button'
    init = function('init')
    assert 'startLive(true)' in init
    assert "$('live-btn').addEventListener('click',()=>startLive(false))" in init
    start_live = function('startLive')
    assert "api('/api/live/start'" in start_live
    assert 'playVideoBestEffort' in start_live
    assert 'state.playerMode=' in start_live
    # Segment cards carry explicit timestamps and use the live-index thumbnail
    # endpoint; the tab is loaded on demand and polled while active.
    render = function('buildSegmentCard')
    assert 'formatRangePrecise(seg.start_ms,seg.end_ms)' in render
    assert 'seg.thumbnail_url' in render and 'formatDuration' in render
    assert "loadSegments()" in function('switchTab')
    assert 'SEGMENTS_REFRESH_MS' in function('init')
    assert 'startLive(true)' in init


def test_exact_export_defaults_to_original_resolution(page):
    html = TEMPLATE_HTML
    select = re.search(r'<select id="exact-height">(.*?)</select>', html, re.S)
    assert select
    options = re.findall(r'<option value="([^"]+)"([^>]*)>([^<]+)</option>', select.group(1))
    assert options[0][0] == '0'
    assert 'selected' in options[0][1]
    assert {'0', '1080', '720'} <= {value for value, _, _ in options}
    assert '原始分辨率' in select.group(1) and '内存不足' in select.group(1)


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
