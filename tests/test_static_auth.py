"""Static wiring checks for login, session handling, users and audit log UI.

These checks are fast contract guards for the auth/audit frontend; they are not
a substitute for a browser or the backend API tests.
"""
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

STATIC = Path(__file__).resolve().parents[1] / 'static'
# The main SPA template must live outside the public static tree (M4); only
# the login page and public CSS/JS/HLS assets stay under static/.
TEMPLATE = Path(__file__).resolve().parents[1] / 'app' / 'templates' / 'index.html'
INDEX_HTML = TEMPLATE.read_text(encoding='utf-8')
APP_JS = (STATIC / 'app.js').read_text(encoding='utf-8')
LOGIN_HTML = (STATIC / 'login.html').read_text(encoding='utf-8')
LOGIN_JS = (STATIC / 'login.js').read_text(encoding='utf-8')


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = {}
        self.scripts = []
        self.stylesheets = []
        self.forms = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if 'id' in attrs:
            assert attrs['id'] not in self.elements, attrs['id']
            self.elements[attrs['id']] = attrs
        if tag == 'script':
            self.scripts.append(attrs.get('src'))
        if tag == 'link' and attrs.get('rel') == 'stylesheet':
            self.stylesheets.append(attrs.get('href'))
        if tag == 'form':
            self.forms.append(attrs)


def parse(html):
    page = Page()
    page.feed(html)
    page.close()
    return page


def js_function(source, name):
    match = re.search(rf'\bfunction\s+{name}\s*\(.*?^\}}', source, re.S | re.M)
    assert match, name
    code = re.sub(r'//[^\n]*', '', match.group())
    return re.sub(r'\s+', '', code).replace('"', "'")


def asset_url(urls, path):
    matches = [url for url in urls if url and url.split('?', 1)[0] == path]
    assert len(matches) == 1, (path, urls)
    return matches[0]


def asset_version(url):
    values = parse_qs(urlsplit(url).query).get('v', [])
    assert len(values) == 1 and values[0], url
    return values[0]


# ---- login / setup page ---------------------------------------------------


def test_spa_template_is_not_served_from_public_static_tree():
    assert TEMPLATE.is_file()
    assert not (STATIC / 'index.html').exists()
    # Only the login page remains as HTML in the public static directory.
    assert sorted(path.name for path in STATIC.glob('*.html')) == ['login.html']
    # The template keeps referencing the public SPA assets.
    assert '/static/app.js' in INDEX_HTML
    assert '/static/style.css' in INDEX_HTML


def test_public_assets_have_cache_busting_version_parameters():
    index = parse(INDEX_HTML)
    login = parse(LOGIN_HTML)
    index_css_version = asset_version(asset_url(index.stylesheets, '/static/style.css'))
    login_css_version = asset_version(asset_url(login.stylesheets, '/static/style.css'))
    # Both pages must pin the same stylesheet version.
    assert index_css_version == login_css_version
    assert asset_version(asset_url(index.scripts, '/static/app.js'))
    assert asset_version(asset_url(login.scripts, '/static/login.js'))


def test_login_page_is_standalone_with_login_and_setup_forms():
    page = parse(LOGIN_HTML)
    assert any(src and src.split('?', 1)[0] == '/static/style.css' for src in page.stylesheets)
    assert any(src and src.split('?', 1)[0] == '/static/login.js' for src in page.scripts)
    assert not any(src and ('app.js' in src or 'hls' in src.lower()) for src in page.scripts)
    assert 'hls' not in LOGIN_HTML.lower()
    assert {
        'login-form', 'setup-form', 'auth-loading', 'auth-retry', 'auth-error',
        'auth-subtitle', 'login-username', 'login-password', 'login-submit',
        'setup-username', 'setup-password', 'setup-confirm', 'setup-submit',
    } <= page.elements.keys()
    # The page starts on the status check; both forms stay hidden until known.
    for hidden_id in ('login-form', 'setup-form', 'auth-error', 'auth-retry'):
        assert 'hidden' in page.elements[hidden_id], hidden_id
    for password_id in ('login-password', 'setup-password', 'setup-confirm'):
        assert page.elements[password_id]['type'] == 'password'
    assert len(page.forms) == 2


def test_login_js_uses_contract_endpoints_headers_and_errors():
    assert "'X-Requested-With': 'XMLHttpRequest'" in LOGIN_JS
    assert "'Content-Type': 'application/json'" in LOGIN_JS
    for url in ('/api/auth/status', '/api/setup', '/api/login'):
        assert url in LOGIN_JS

    request = js_function(LOGIN_JS, 'authRequest')
    assert "'X-Requested-With':'XMLHttpRequest'" in request
    assert "'Content-Type':'application/json'" in request

    status = js_function(LOGIN_JS, 'loadAuthStatus')
    assert 'authenticated' in status and 'setup_required' in status
    assert "window.location.replace(HOME_URL)" in status

    login = js_function(LOGIN_JS, 'submitLogin')
    assert "authRequest(LOGIN_URL,{method:'POST'" in login
    assert "setFormBusy('login',true)" in login

    setup = js_function(LOGIN_JS, 'submitSetup')
    assert "authRequest(SETUP_URL,{method:'POST'" in setup
    assert "setFormBusy('setup',true)" in setup
    assert '两次输入的密码不一致' in setup

    busy = js_function(LOGIN_JS, 'setFormBusy')
    assert 'button.disabled=busy' in busy

    errors = js_function(LOGIN_JS, 'loginErrorMessage')
    assert 'error.status===401' in errors and '用户名或密码错误' in errors
    assert 'error.status===429' in errors and '尝试次数过多' in errors
    assert '网络错误' in LOGIN_JS
    assert 'innerHTML' not in LOGIN_JS


# ---- main SPA header / session -------------------------------------------


def test_main_spa_header_has_current_user_and_logout():
    page = parse(INDEX_HTML)
    assert {'current-user', 'logout-btn', 'status-dot', 'status-text'} <= page.elements.keys()
    assert '当前用户' in INDEX_HTML and '退出登录' in INDEX_HTML

    logout = js_function(APP_JS, 'logout')
    assert "api('/api/logout',{method:'POST'})" in logout
    assert "window.location.replace('/login')" in logout

    init = js_function(APP_JS, 'init')
    assert "$('logout-btn').addEventListener('click',logout)" in init
    assert 'loadMe()' in init

    load_me = js_function(APP_JS, 'loadMe')
    assert "api('/api/me')" in load_me
    assert "current-user" in load_me and 'username' in load_me


def test_api_and_direct_fetch_helpers_send_csrf_and_redirect_on_401():
    api = js_function(APP_JS, 'api')
    assert "'X-Requested-With':'XMLHttpRequest'" in api
    assert "headers['Content-Type']='application/json'" in api
    assert 'response.status===401' in api
    assert 'redirectToLogin()' in api

    helper = js_function(APP_JS, 'authFetch')
    assert "'X-Requested-With':'XMLHttpRequest'" in helper
    assert 'response.status===401' in helper
    assert 'redirectToLogin()' in helper

    redirect = js_function(APP_JS, 'redirectToLogin')
    assert '/login' in redirect and 'window.location.replace' in redirect

    # Only the two guarded helpers may call fetch(): every request (including
    # the playback cleanup DELETEs) then carries the CSRF header and handles 401.
    assert len(re.findall(r'(?<![\w.])fetch\(', APP_JS)) == 2


def test_playback_cleanup_uses_guarded_delete_helper():
    release = js_function(APP_JS, 'releasePlaybackSession')
    assert "method:'DELETE'" in release
    assert 'authFetch(' in release

    stop = js_function(APP_JS, 'stopPlayback')
    assert 'releasePlaybackSession(state.sessionId,true)' in stop
    assert 'fetch(' not in stop

    play = js_function(APP_JS, 'playRange')
    assert 'releasePlaybackSession(response.session_id,true)' in play
    assert 'fetch(' not in play

    init = js_function(APP_JS, 'init')
    assert 'releasePlaybackSession(state.sessionId,true)' in init


# ---- users tab ------------------------------------------------------------


def test_users_tab_ids_and_forms_exist():
    page = parse(INDEX_HTML)
    expected = {
        'tab-users', 'create-user-form', 'change-password-form', 'new-username', 'new-password',
        'create-user-btn', 'my-current-password', 'my-new-password', 'my-confirm-password',
        'change-password-btn', 'users-list', 'users-empty', 'users-count', 'refresh-users',
        'reset-password-dialog', 'reset-password-title', 'reset-password-form',
        'reset-password-input', 'reset-password-confirm', 'reset-password-error',
        'reset-password-submit', 'reset-password-cancel', 'reset-password-close',
    }
    assert expected <= page.elements.keys()
    assert '当前所有登录用户权限相同，均可管理用户和查看日志' in INDEX_HTML


def test_users_ui_wiring_matches_contract():
    loader = js_function(APP_JS, 'loadUsers')
    assert "api('/api/users')" in loader
    assert 'payload.items' in loader and 'payload.total' in loader

    create = js_function(APP_JS, 'createUser')
    assert "api('/api/users',{method:'POST'" in create
    assert 'username,password' in create

    change = js_function(APP_JS, 'changeOwnPassword')
    assert "api('/api/me/password',{method:'POST'" in change
    assert 'current_password:current,new_password:next' in change

    reset = js_function(APP_JS, 'submitResetPassword')
    assert "method:'POST'" in reset
    assert '/password' in reset and 'new_password:next' in reset

    delete = js_function(APP_JS, 'deleteUser')
    assert "method:'DELETE'" in delete
    assert '/api/users/' in delete
    assert '不能删除当前登录用户' in delete and '不能删除最后一个用户' in delete

    row = js_function(APP_JS, 'buildUserRow')
    assert 'innerHTML' not in row
    assert 'name.textContent=user.username' in row
    assert 'isSelf' in row
    assert 'remove.disabled=isSelf||total<=1' in row
    assert '重置密码' in row and '删除' in row
    # The reset-password button is only built for other users; the current
    # user changes their own password with the form above (the backend also
    # rejects self resets).
    assert "if(!isSelf){constreset=document.createElement('button');" in row
    reset_block = row.split('if(!isSelf){', 1)[1].split('constremove=', 1)[0]
    assert '重置密码' in reset_block and 'openResetPassword(user)' in reset_block

    render = js_function(APP_JS, 'renderUsers')
    assert 'innerHTML' not in render

    init = js_function(APP_JS, 'init')
    assert "$('create-user-form').addEventListener('submit',createUser)" in init
    assert "$('change-password-form').addEventListener('submit',changeOwnPassword)" in init
    assert "$('reset-password-form').addEventListener('submit',submitResetPassword)" in init


# ---- audit log tab --------------------------------------------------------


def test_audit_tab_ids_filters_and_pager_exist():
    page = parse(INDEX_HTML)
    expected = {
        'tab-audit', 'audit-filter-form', 'audit-action', 'audit-actor', 'audit-apply',
        'audit-reset', 'audit-count', 'refresh-audit', 'audit-list', 'audit-empty',
        'audit-empty-text', 'audit-pager', 'audit-prev', 'audit-next', 'audit-page-info',
    }
    assert expected <= page.elements.keys()
    for action in (
        'auth.setup', 'auth.login.success', 'auth.login.failure', 'auth.login.blocked',
        'auth.logout', 'user.create', 'user.delete', 'user.password.change',
        'user.password.reset', 'play.start', 'play.stop', 'live.start', 'live.stop',
        'export.create', 'export.download', 'event.list', 'event.view', 'event.clip',
        'segment.list', 'rescan', 'event.ingest',
    ):
        assert f'<option value="{action}">' in INDEX_HTML, action


def test_audit_log_ui_query_and_text_only_rendering():
    query = js_function(APP_JS, 'auditQuery')
    assert 'limit=${limit}' in query and 'offset=${offset}' in query
    assert 'action=${encodeURIComponent(action)}' in query
    assert 'actor=${encodeURIComponent(actor)}' in query

    loader = js_function(APP_JS, 'loadAuditLogs')
    assert 'api(`/api/audit-logs?${query}`)' in loader
    assert 'payload.items' in loader and 'payload.total' in loader

    row = js_function(APP_JS, 'buildAuditRow')
    assert 'innerHTML' not in row
    assert 'actorCell.textContent=entry.actor' in row
    assert 'targetCell.textContent=entry.target' in row
    assert 'detail.textContent=detailText' in row
    assert "'展开'" in row and "'收起'" in row
    assert 'aria-expanded' in row

    for name in ('formatAuditDetail', 'auditSuccess', 'buildAuditRow', 'renderAuditLogs'):
        assert 'innerHTML' not in js_function(APP_JS, name)

    render = js_function(APP_JS, 'renderAuditLogs')
    assert 'replaceChildren()' in render
    assert 'audit-empty-text' in render


def test_audit_and_users_wired_into_tabs_and_paging():
    switch = js_function(APP_JS, 'switchTab')
    assert 'loadUsers()' in switch and 'loadAuditLogs()' in switch

    change = js_function(APP_JS, 'changePage')
    assert "kind==='audit'" in change
    assert 'AUDIT_PAGE_SIZE' in change and 'auditOffset' in change
    assert 'loadAuditLogs()' in change

    init = js_function(APP_JS, 'init')
    for snippet in (
        "$('audit-prev').addEventListener('click',()=>changePage('audit',-1))",
        "$('audit-next').addEventListener('click',()=>changePage('audit',1))",
        "$('audit-filter-form').addEventListener('submit',applyAuditFilters)",
        "$('audit-reset').addEventListener('click',resetAuditFilters)",
        "$('refresh-audit').addEventListener('click',()=>loadAuditLogs())",
        "$('refresh-users').addEventListener('click',()=>loadUsers())",
    ):
        assert snippet in init, snippet

    filters = js_function(APP_JS, 'applyAuditFilters')
    assert 'state.auditOffset=0' in filters and 'loadAuditLogs()' in filters
    reset = js_function(APP_JS, 'resetAuditFilters')
    assert "audit-action" in reset and "audit-actor" in reset


# ---- list polling vs. user-triggered list audits -------------------------


def test_list_requests_carry_audit_only_when_not_quiet():
    for loader, path in (('loadEvents', '/api/events?'), ('fetchSegments', '/api/segments?')):
        code = js_function(APP_JS, loader)
        assert "quiet===false?'&audit=1':''" in code, loader
        assert '${audit}' in code, loader
        assert f'api(`{path}limit=${{limit}}&offset=${{offset}}' in code, loader
        # Retrying after an out-of-range page keeps the caller's quiet flag.
        assert f'return{loader}(quiet)' in code, loader


def test_list_polling_is_quiet_while_opening_and_refreshing_are_not():
    init = js_function(APP_JS, 'init')
    # 15s timers and visibility refreshes are quiet: no audit=1.
    assert 'loadEvents(true)' in init
    assert 'loadSegments(true)' in init
    # User-triggered refresh buttons are not quiet: audit=1 is sent.
    assert "$('refresh-events').addEventListener('click',()=>loadEvents())" in init
    assert "$('refresh-segments').addEventListener('click',()=>loadSegments())" in init

    switch = js_function(APP_JS, 'switchTab')
    assert 'loadEvents()' in switch
    assert 'loadSegments()' in switch

    reset = js_function(APP_JS, 'resetSearchAndReload')
    assert 'loadEvents()' in reset
