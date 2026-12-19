'use strict';

const $ = (id) => document.getElementById(id);

const EVENTS_PAGE_SIZE = 24;
const EXPORTS_PAGE_SIZE = 20;
const SEGMENTS_PAGE_SIZE = 12;
const AUDIT_PAGE_SIZE = 50;
const EXPORTS_LEGACY_LIMIT = 50;
const EVENTS_REFRESH_MS = 15000;
const SEGMENTS_REFRESH_MS = 15000;
const EXPORTS_POLL_MS = 1500;
const HEALTH_POLL_MS = 5000;
const LIVE_RETRY_MAX_MS = 30000;
const USERNAME_PATTERN = /^[A-Za-z0-9_.-]{3,32}$/;

const state = {
  info: null,
  activeTab: 'playback',
  hls: null,
  sessionId: null,
  bounds: null,
  playerMode: 'idle',
  playbackToken: 0,
  liveSessionId: null,
  liveRetryTimer: null,
  liveRetryCount: 0,
  exportsTimer: null,
  eventsTimer: null,
  segmentsTimer: null,
  healthTimer: null,
  searchTimer: null,
  toastTimer: null,
  nativeHls: false,
  hlsSupported: false,
  loadedDefaults: false,
  latestEndMs: null,
  eventsOffset: 0,
  eventsTotal: null,
  eventsRequestId: 0,
  eventsPaginationSupported: true,
  exportsOffset: 0,
  exportsTotal: null,
  exportsRequestId: 0,
  exportsPaginationSupported: true,
  exportsLegacyMode: false,
  segmentsOffset: 0,
  segmentsTotal: null,
  segmentsRequestId: 0,
  health: null,
  healthAt: null,
  healthError: null,
  healthRequestId: 0,
  transcodeTouched: false,
  me: null,
  users: [],
  usersTotal: null,
  usersRequestId: 0,
  auditOffset: 0,
  auditTotal: null,
  auditRequestId: 0,
  resetTarget: null,
};

// ---- formatting helpers -------------------------------------------------

function pad(value) {
  return String(value).padStart(2, '0');
}

function padMs(value) {
  const d = new Date(value);
  return String(d.getMilliseconds()).padStart(3, '0');
}

function formatClock(ms) {
  const d = new Date(ms);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function formatClockMs(ms) {
  const d = new Date(ms);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}.${padMs(ms)}`;
}

function formatDate(ms) {
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function formatFull(ms) {
  return `${formatDate(ms)} ${formatClock(ms)}`;
}

function formatFullMs(ms) {
  return `${formatDate(ms)} ${formatClockMs(ms)}`;
}

function sameLocalDay(a, b) {
  const da = new Date(a);
  const db = new Date(b);
  return (
    da.getFullYear() === db.getFullYear() &&
    da.getMonth() === db.getMonth() &&
    da.getDate() === db.getDate()
  );
}

function formatRangeShort(startMs, endMs) {
  if (sameLocalDay(startMs, endMs)) {
    return `${formatClock(startMs)}–${formatClock(endMs)}`;
  }
  return `${formatDate(startMs)} ${formatClock(startMs)}–${formatDate(endMs)} ${formatClock(endMs)}`;
}

function formatRangeLong(startMs, endMs) {
  return `${formatFull(startMs)} – ${formatFull(endMs)}`;
}

function hasSubSecond(ms) {
  const n = Math.round(Number(ms) || 0);
  return ((n % 1000) + 1000) % 1000 !== 0;
}

// Keep the old whole-second look for whole-second ranges, but never hide
// millisecond precision (e.g. a 700ms event window) when it is present.
function formatRangePrecise(startMs, endMs) {
  if (hasSubSecond(startMs) || hasSubSecond(endMs)) {
    return `${formatFullMs(startMs)} – ${formatFullMs(endMs)}`;
  }
  return formatRangeLong(startMs, endMs);
}

function numberOrNull(value) {
  if (value === null || value === undefined || value === '') return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function boolOrNull(value) {
  if (value === true || value === false) return value;
  return null;
}

function formatSafeRange(startMs, endMs) {
  const start = numberOrNull(startMs);
  const end = numberOrNull(endMs);
  if (start === null || end === null) return '时间未知';
  return formatRangePrecise(start, end);
}

function formatRelative(ms, now = Date.now()) {
  const value = numberOrNull(ms);
  if (value === null) return '—';
  const diff = now - value;
  if (diff < 0) return '刚刚';
  const seconds = Math.floor(diff / 1000);
  if (seconds < 5) return '刚刚';
  if (seconds < 60) return `${seconds} 秒前`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分钟前`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时前`;
  return `${Math.floor(hours / 24)} 天前`;
}

function formatDuration(ms) {
  const total = Math.max(0, Math.round((Number(ms) || 0) / 1000));
  if (total < 60) return `${total} 秒`;
  const minutes = Math.floor(total / 60);
  const seconds = total % 60;
  if (minutes < 60) return seconds ? `${minutes} 分 ${seconds} 秒` : `${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest ? `${hours} 小时 ${rest} 分` : `${hours} 小时`;
}

function formatBytes(value) {
  const n = numberOrNull(value);
  if (n === null || n < 0) return '—';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let v = n;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return `${v.toFixed(i >= 3 ? 1 : 0)} ${units[i]}`;
}

function toLocalInputValue(ms) {
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function parseLocalInput(value) {
  if (!value) return null;
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return null;
  return d.getTime();
}

// ---- A/B range precision ------------------------------------------------

// datetime-local only carries whole seconds (step=1). The millisecond part of
// A/B lives in #start-ms / #end-ms so a 700ms event never collapses to an
// empty range. Both 在回放中打开 and /api/play use these helpers.
function readMsInput(id) {
  const el = $(id);
  if (!el) return 0;
  const raw = String(el.value ?? '').trim();
  if (!raw) return 0;
  const n = Math.round(Number(raw));
  if (!Number.isFinite(n)) return 0;
  return Math.min(999, Math.max(0, n));
}

function readTimeInput(inputId, msId) {
  const raw = $(inputId).value;
  if (!raw) return null;
  const parsed = parseLocalInput(raw);
  if (parsed === null) return null;
  const base = Math.floor(parsed / 1000) * 1000;
  return base + readMsInput(msId);
}

function validateRange() {
  const start = readTimeInput('start', 'start-ms');
  const end = readTimeInput('end', 'end-ms');
  if (start === null || end === null) {
    throw new Error('请填写有效的开始和结束时间');
  }
  if (end <= start) {
    throw new Error('结束时间必须晚于开始时间（含毫秒）');
  }
  return { start, end };
}

function splitTimeForInput(ms) {
  const total = Math.round(Number(ms));
  if (!Number.isFinite(total)) return null;
  const base = Math.floor(total / 1000) * 1000;
  return { value: toLocalInputValue(base), ms: total - base };
}

function setRangeInputs(startMs, endMs) {
  const start = splitTimeForInput(startMs);
  const end = splitTimeForInput(endMs);
  if (!start || !end) return false;
  $('start').value = start.value;
  $('start-ms').value = String(start.ms);
  $('end').value = end.value;
  $('end-ms').value = String(end.ms);
  return true;
}

function bindRangePrecision() {
  // Manual datetime edits work on whole seconds; reset the millisecond part so
  // it cannot silently stick to a previously selected event.
  $('start').addEventListener('input', () => {
    $('start-ms').value = '0';
  });
  $('end').addEventListener('input', () => {
    $('end-ms').value = '0';
  });
  for (const id of ['start-ms', 'end-ms']) {
    $(id).addEventListener('change', () => {
      $(id).value = String(readMsInput(id));
    });
  }
}

// ---- misc UI helpers ----------------------------------------------------

function showToast(message, error = false) {
  const el = $('toast');
  el.textContent = message;
  el.classList.toggle('error', error);
  el.classList.add('show');
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => el.classList.remove('show'), 4200);
}

function redirectToLogin() {
  if (window.location.pathname !== '/login') {
    window.location.replace('/login');
  }
}

// Every request from the SPA carries the CSRF marker. authFetch is for the
// few direct calls that cannot go through api() (playback cleanup with
// keepalive); it also redirects to /login when the session has expired.
function authFetch(path, options = {}) {
  const headers = {
    'X-Requested-With': 'XMLHttpRequest',
    ...(options.headers || {}),
  };
  return fetch(path, { ...options, headers }).then((response) => {
    if (response.status === 401) redirectToLogin();
    return response;
  });
}

function releasePlaybackSession(sessionId, keepalive = false) {
  if (!sessionId) return;
  const options = { method: 'DELETE' };
  if (keepalive) options.keepalive = true;
  authFetch(`/api/play/${encodeURIComponent(sessionId)}`, options).catch(() => {});
}

async function api(path, options = {}) {
  const headers = {
    'X-Requested-With': 'XMLHttpRequest',
    ...(options.headers || {}),
  };
  if (options.body && !(options.body instanceof FormData)) {
    headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(path, { ...options, headers });
  if (response.status === 401) {
    redirectToLogin();
    const error = new Error('登录已失效，请重新登录');
    error.status = 401;
    throw error;
  }
  const text = await response.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { detail: text };
    }
  }
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    if (data && data.detail) {
      detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
    }
    const error = new Error(detail);
    error.status = response.status;
    throw error;
  }
  return data;
}

// ---- session (登录状态) --------------------------------------------------

async function loadMe() {
  try {
    const data = await api('/api/me');
    state.me = data && data.user ? data.user : null;
  } catch {
    state.me = null;
  }
  const label = $('current-user');
  if (label) label.textContent = state.me ? state.me.username : '未登录';
  return state.me;
}

async function ensureMe() {
  if (state.me) return state.me;
  return loadMe();
}

async function logout() {
  const button = $('logout-btn');
  if (button) button.disabled = true;
  try {
    await api('/api/logout', { method: 'POST' });
    window.location.replace('/login');
  } catch (err) {
    // A 401 already triggered the redirect inside api().
    if (err && err.status === 401) return;
    showToast(`退出登录失败：${err.message}`, true);
    if (button) button.disabled = false;
  }
}

function setPlaceholder(title, detail = '') {
  const el = $('player-placeholder');
  el.innerHTML = '';
  const strong = document.createElement('strong');
  strong.textContent = title;
  el.appendChild(strong);
  if (detail) {
    const span = document.createElement('span');
    span.textContent = detail;
    el.appendChild(span);
  }
  el.hidden = false;
}

function showPlaceholder() {
  $('player-placeholder').hidden = false;
}

function hidePlaceholder() {
  $('player-placeholder').hidden = true;
}

function setStatus(kind, text) {
  const dot = $('status-dot');
  dot.classList.remove('ok', 'warn', 'error');
  if (kind) dot.classList.add(kind);
  $('status-text').textContent = text;
}

function updateLatestEnd(value) {
  const n = numberOrNull(value);
  state.latestEndMs = n !== null && n > 0 ? n : null;
  const label = $('latest-label');
  if (label) {
    label.textContent = state.latestEndMs ? `最新片段 ${formatFull(state.latestEndMs)}` : '暂无录像';
  }
}

function eventWindow(event) {
  return {
    start: event.clip_start_ms ?? event.detection_start_ms,
    end: event.clip_end_ms ?? event.detection_end_ms,
  };
}

// Backend failure_reason values are machine-prefixed, e.g.
// "waiting_for_recording: ...", "recording_missing: ...",
// "processing_failed: clip: ...". Translate the prefix for the Chinese UI but
// keep the detail text (and any unknown reason) verbatim.
const FAILURE_REASON_LABELS = {
  waiting_for_recording: '等待录像覆盖该区间',
  recording_missing: '录像缺失',
  recording_missing_timeout: '等待录像超时',
  processing_failed: '处理失败',
  no_progress: '处理暂未推进',
};

function formatFailureReason(reason) {
  const text = String(reason || '').trim();
  if (!text) return '';
  if (text === 'waiting_for_recording') return FAILURE_REASON_LABELS.waiting_for_recording;
  const match = text.match(/^([a-z][a-z0-9_]*):\s*(.*)$/s);
  if (!match) return text;
  const label = FAILURE_REASON_LABELS[match[1]];
  if (!label) return text;
  const detail = match[2].trim();
  if (match[1] === 'processing_failed') {
    const kindMatch = detail.match(/^(clip|thumbnail):\s*(.*)$/s);
    if (kindMatch) {
      const kind = kindMatch[1] === 'clip' ? '事件片段' : '缩略图';
      return `${label}（${kind}）：${kindMatch[2]}`;
    }
  }
  return detail ? `${label}：${detail}` : label;
}

// ---- info / transcode ---------------------------------------------------

function applyTranscodeInfo(info) {
  const height = numberOrNull(info.transcode_height);
  const spec = height !== null && height > 0 ? `H.264 ${height}p` : 'H.264';
  $('transcode-label').textContent = `兼容转码播放（${spec}，NAS CPU 压力较大）`;
  if (!state.transcodeTouched) {
    $('transcode').checked = info.playback_transcode_default === true;
  }
  updateTranscodeState();
}

function updateTranscodeState() {
  const enabled = $('transcode').checked === true;
  const mode = enabled ? '兼容转码' : '原码流复制';
  const flag = enabled ? 'true' : 'false';
  const parts = [`当前选择：${mode}（播放请求显式发送 transcode=${flag}）`];
  if (state.info && typeof state.info.playback_transcode_default === 'boolean') {
    parts.push(`环境默认：${state.info.playback_transcode_default ? '开启' : '关闭'}`);
  }
  $('transcode-state').textContent = parts.join('；');
}

function loadInfo() {
  return api('/api/info')
    .then((info) => {
      state.info = info || {};
      $('camera-name').textContent = state.info.camera_name || state.info.camera_id || '未命名摄像头';
      updateLatestEnd(state.info.latest_end_ms);
      if (!state.loadedDefaults) {
        const end = numberOrNull(state.info.latest_end_ms) || Date.now();
        const start = end - 10 * 60 * 1000;
        setRangeInputs(Math.floor(start / 1000) * 1000, Math.floor(end / 1000) * 1000);
        state.loadedDefaults = true;
      }
      applyTranscodeInfo(state.info);
      if (!state.health && !state.healthError) {
        if (state.latestEndMs) setStatus('ok', `录像可用至 ${formatFull(state.latestEndMs)}`);
        else setStatus('ok', '暂无录像');
      }
    })
    .catch((err) => {
      if (!state.health) setStatus('error', `连接失败：${err.message}`);
    });
}

// ---- health polling -----------------------------------------------------

function isRichHealth(health) {
  if (!health || typeof health !== 'object') return false;
  return [
    'recorder_online',
    'recording',
    'database',
    'disk_free_bytes',
    'pending_events',
    'pending_exports',
    'worker_healthy',
    'indexer_healthy',
    'last_segment_end_ms',
  ].some((key) => key in health);
}

function setHealthTile(key, value, sub = '', tone = '', title = '') {
  const valueEl = $(`health-${key}`);
  const subEl = $(`health-${key}-sub`);
  if (valueEl) {
    valueEl.textContent = value;
    valueEl.classList.remove('ok', 'warn', 'error');
    if (tone) valueEl.classList.add(tone);
    if (title) valueEl.title = title;
    else valueEl.removeAttribute('title');
  }
  if (subEl) {
    subEl.textContent = sub || '';
    subEl.hidden = !sub;
  }
}

function renderHealthNote(text, warn = false) {
  const note = $('health-note');
  if (!note) return;
  const value = text || '';
  note.textContent = value;
  note.hidden = !value;
  note.classList.toggle('warn', !!warn && !!value);
}

function buildHealthNotes(health) {
  const notes = [];
  if (health.database === false) notes.push('数据库状态异常。');
  if (health.recorder_online === false) {
    notes.push('录像器离线：请检查 recorder 容器/进程与 RTSP 连接。');
  } else if (health.recording === false) {
    notes.push(`${health.recorder_online === true ? '录像器在线但当前未在录像' : '当前未在录像'}（可能正在重连或写入失败）。`);
  }
  if (health.worker_healthy === false) notes.push('媒体 Worker 心跳异常，事件片段与导出可能停滞。');
  if (health.indexer_healthy === false) notes.push('索引器心跳异常，新录像可能尚未进入索引。');
  if (health.ok === false && !notes.length) notes.push('服务健康检查返回异常。');
  const recorderError = health.recorder_error || health.recorder_last_error || health.last_error;
  if (recorderError) notes.push(`录像器最近错误：${String(recorderError)}`);
  if (health.indexer_last_error) notes.push(`索引器最近错误：${String(health.indexer_last_error)}`);
  if (health.retention_last_error) notes.push(`保留清理最近错误：${String(health.retention_last_error)}`);
  const free = numberOrNull(health.disk_free_bytes);
  const total = numberOrNull(health.disk_total_bytes);
  let diskNoteAdded = false;
  if (free !== null && total !== null && total > 0) {
    const pct = (free / total) * 100;
    if (pct <= 5) {
      notes.push(`磁盘剩余空间严重不足（${pct.toFixed(1)}%）。`);
      diskNoteAdded = true;
    } else if (pct <= 10) {
      notes.push(`磁盘剩余空间偏低（${pct.toFixed(1)}%）。`);
      diskNoteAdded = true;
    }
  }
  if (health.disk_low === true && !diskNoteAdded) {
    notes.push(free !== null ? `磁盘剩余空间低于配置阈值（剩余 ${formatBytes(free)}）。` : '磁盘剩余空间低于配置阈值。');
  }
  return notes;
}

function renderRichHealth(health) {
  const has = (key) => key in health;
  // Prefer the server clock for relative ages so a skewed browser clock does
  // not make a healthy recorder look stale.
  const now = numberOrNull(health.server_time_ms) ?? Date.now();

  if (has('recorder_online')) {
    const online = boolOrNull(health.recorder_online);
    if (online !== null) {
      setHealthTile(
        'recorder',
        online ? '在线' : '离线',
        health.camera_id ? String(health.camera_id) : '',
        online ? 'ok' : 'error'
      );
    } else {
      setHealthTile('recorder', '—');
    }
  } else {
    setHealthTile('recorder', '—');
  }

  if (has('recording')) {
    const recording = boolOrNull(health.recording);
    if (recording !== null) {
      const bytes = numberOrNull(health.current_segment_bytes);
      const sub = bytes !== null && bytes > 0 ? `当前片段 ${formatBytes(bytes)}` : '';
      setHealthTile('recording', recording ? '正在录像' : '未在录像', sub, recording ? 'ok' : 'warn');
    } else {
      setHealthTile('recording', '—');
    }
  } else {
    setHealthTile('recording', '—');
  }

  if (has('last_write_at_ms')) {
    const lastWrite = numberOrNull(health.last_write_at_ms);
    if (lastWrite !== null && lastWrite > 0) {
      const age = now - lastWrite;
      let tone = '';
      if (health.recording !== false) {
        if (age <= 30000) tone = 'ok';
        else if (age <= 180000) tone = 'warn';
        else tone = 'error';
      }
      setHealthTile('last-write', formatRelative(lastWrite, now), formatFull(lastWrite), tone, formatFullMs(lastWrite));
    } else {
      setHealthTile(
        'last-write',
        '暂无写入',
        health.recording === true ? '等待首个分片写入' : '',
        health.recording === true ? 'warn' : ''
      );
    }
  } else {
    setHealthTile('last-write', '—');
  }

  let latest = state.latestEndMs;
  if (has('last_segment_end_ms')) {
    const n = numberOrNull(health.last_segment_end_ms);
    latest = n !== null && n > 0 ? n : null;
  }
  setHealthTile(
    'latest',
    latest ? formatFull(latest) : '暂无录像',
    latest ? '最新片段终点' : '',
    latest ? 'ok' : '',
    latest ? formatFullMs(latest) : ''
  );

  const free = numberOrNull(health.disk_free_bytes);
  const total = numberOrNull(health.disk_total_bytes);
  if (free !== null && free >= 0) {
    const pct = total !== null && total > 0 ? (free / total) * 100 : null;
    let tone = '';
    if (pct !== null) {
      if (pct <= 5) tone = 'error';
      else if (pct <= 10 || health.disk_low === true) tone = 'warn';
      else tone = 'ok';
    } else if (health.disk_low === true) {
      tone = 'warn';
    }
    const sub = total !== null && total > 0
      ? `共 ${formatBytes(total)}${pct !== null ? ` · 剩余 ${pct.toFixed(1)}%` : ''}`
      : '';
    setHealthTile('disk', `剩余 ${formatBytes(free)}`, sub, tone);
  } else {
    setHealthTile('disk', '—');
  }

  const pendingEvents = numberOrNull(health.pending_events);
  const pendingExports = numberOrNull(health.pending_exports);
  if (pendingEvents !== null || pendingExports !== null) {
    const media = pendingEvents !== null ? pendingEvents : 0;
    const exports = pendingExports !== null ? pendingExports : 0;
    const any = media + exports > 0;
    const text = `事件 ${pendingEvents !== null ? pendingEvents : '—'} · 导出 ${pendingExports !== null ? pendingExports : '—'}`;
    setHealthTile('pending', text, any ? '媒体任务处理中' : '无待处理任务', any ? 'warn' : 'ok');
  } else {
    setHealthTile('pending', '—');
  }

  if (has('worker_healthy')) {
    const healthy = boolOrNull(health.worker_healthy);
    if (healthy !== null) {
      const heartbeat = numberOrNull(health.worker_last_heartbeat_ms);
      const sub = heartbeat !== null && heartbeat > 0 ? `最近心跳 ${formatRelative(heartbeat, now)}` : '';
      setHealthTile(
        'worker',
        healthy ? '正常' : '异常',
        sub,
        healthy ? 'ok' : 'error',
        heartbeat !== null && heartbeat > 0 ? formatFullMs(heartbeat) : ''
      );
    } else {
      setHealthTile('worker', '—');
    }
  } else {
    setHealthTile('worker', '—');
  }

  if (has('indexer_healthy')) {
    const healthy = boolOrNull(health.indexer_healthy);
    if (healthy !== null) {
      const scan = numberOrNull(health.indexer_last_scan_ms);
      let sub = '';
      if (scan !== null && scan > 0) sub = `最近扫描 ${formatRelative(scan, now)}`;
      else if (healthy) sub = '尚未扫描';
      setHealthTile(
        'indexer',
        healthy ? '正常' : '异常',
        sub,
        healthy ? 'ok' : 'error',
        scan !== null && scan > 0 ? formatFullMs(scan) : ''
      );
    } else {
      setHealthTile('indexer', '—');
    }
  } else {
    setHealthTile('indexer', '—');
  }

  const notes = buildHealthNotes(health);
  renderHealthNote(notes.join(' '), notes.length > 0);
}

function legacyLatest(status) {
  const n = status ? numberOrNull(status.latest_end_ms) : null;
  if (n !== null && n > 0) return n;
  return state.latestEndMs;
}

function renderLegacyHealth(health, status) {
  const latest = legacyLatest(status);
  const now = status ? (numberOrNull(status.server_time_ms) ?? Date.now()) : Date.now();
  setHealthTile('recorder', '—', '旧版 /api/health');
  setHealthTile('recording', '—');
  setHealthTile('last-write', '—');
  setHealthTile('latest', latest ? formatFull(latest) : '暂无录像', latest ? '来自 /api/status' : '', latest ? 'ok' : '');
  setHealthTile('disk', '—');
  setHealthTile('pending', '—');
  setHealthTile('worker', '—');
  const scan = status ? numberOrNull(status.indexer_last_scan_ms) : null;
  if (scan !== null && scan > 0) {
    setHealthTile('indexer', '—', `最近扫描 ${formatRelative(scan, now)}`, '', formatFullMs(scan));
  } else {
    setHealthTile('indexer', '—');
  }
  renderHealthNote('当前后端仅返回基础健康信息；录像器在线/录像/磁盘/队列等详细状态将在后端升级后显示。', false);
}

function applyLegacyHeader(status) {
  const latest = legacyLatest(status);
  updateLatestEnd(latest);
  if (latest) {
    setStatus('ok', `录像可用至 ${formatFull(latest)}`);
  } else if (!status) {
    setStatus('warn', '已连接，但无法读取录像状态');
  } else {
    setStatus('ok', '暂无录像');
  }
}

function applyHealthHeader(health) {
  const has = (key) => key in health;
  let latest = state.latestEndMs;
  if (has('last_segment_end_ms')) {
    const n = numberOrNull(health.last_segment_end_ms);
    latest = n !== null && n > 0 ? n : null;
  }
  updateLatestEnd(latest);
  const suffix = latest ? ` · 可用至 ${formatFull(latest)}` : '';
  const online = has('recorder_online') ? boolOrNull(health.recorder_online) : null;

  if (has('database') && health.database === false) {
    setStatus('error', '数据库状态异常');
    return;
  }
  if (online === false) {
    setStatus('error', `录像器离线${suffix}`);
    return;
  }
  if (health.worker_healthy === false || health.indexer_healthy === false) {
    const parts = [];
    if (health.worker_healthy === false) parts.push('媒体 Worker 异常');
    if (health.indexer_healthy === false) parts.push('索引器异常');
    setStatus('warn', `${parts.join(' · ')}${suffix}`);
    return;
  }
  // Backend defines health.ok as database + worker + indexer health; recorder
  // state is reported separately, so check the specific causes above first.
  if (health.ok === false) {
    setStatus('error', `服务健康检查异常${suffix}`);
    return;
  }
  if (has('recording') && health.recording === false) {
    setStatus('warn', `${online === true ? '录像器在线但未在录像' : '未在录像'}${suffix}`);
    return;
  }
  if (has('recording') && health.recording === true) {
    setStatus('ok', `录像中${suffix}`);
    return;
  }
  if (latest) setStatus('ok', `录像可用至 ${formatFull(latest)}`);
  else setStatus('ok', '暂无录像');
}

function renderHealthError(err, at) {
  $('health-card').classList.add('stale');
  $('health-updated').textContent = `检查失败 · ${formatClock(at)}`;
  $('health-updated').title = `健康检查失败：${formatFullMs(at)}`;
  renderHealthNote(`无法读取 /api/health：${err.message}。页面将自动重试。`, true);
  setStatus('error', `健康检查失败：${err.message}`);
}

async function loadHealth() {
  const requestId = ++state.healthRequestId;
  try {
    const health = await api('/api/health');
    if (requestId !== state.healthRequestId) return;
    state.health = health && typeof health === 'object' ? health : {};
    state.healthError = null;
    $('health-card').classList.remove('stale');

    if (isRichHealth(state.health)) {
      const at = Date.now();
      state.healthAt = at;
      renderRichHealth(state.health);
      applyHealthHeader(state.health);
      $('health-updated').textContent = `更新于 ${formatClock(at)}`;
      $('health-updated').title = `最近一次健康检查：${formatFullMs(at)}`;
    } else {
      let status = null;
      try {
        status = await api('/api/status');
      } catch {
        status = null;
      }
      if (requestId !== state.healthRequestId) return;
      const at = Date.now();
      state.healthAt = at;
      renderLegacyHealth(state.health, status);
      applyLegacyHeader(status);
      $('health-updated').textContent = `更新于 ${formatClock(at)}（旧版接口）`;
      $('health-updated').title = `最近一次健康检查：${formatFullMs(at)}`;
    }
  } catch (err) {
    if (requestId !== state.healthRequestId) return;
    state.healthError = err.message;
    const at = Date.now();
    state.healthAt = at;
    renderHealthError(err, at);
  }
}

function startHealthPolling() {
  if (state.healthTimer) return;
  state.healthTimer = setInterval(() => {
    if (document.hidden) return;
    loadHealth();
  }, HEALTH_POLL_MS);
}

// ---- pagination helpers -------------------------------------------------

function clampOffset(offset, limit, total, count) {
  if (offset <= 0) return 0;
  if (total !== null) {
    if (total <= 0) return 0;
    if (offset >= total) return Math.floor((total - 1) / limit) * limit;
    return offset;
  }
  if (count === 0) return Math.max(0, offset - limit);
  return offset;
}

function updatePager(prefix, options) {
  const pager = $(`${prefix}-pager`);
  if (!pager) return;
  const prev = $(`${prefix}-prev`);
  const next = $(`${prefix}-next`);
  const info = $(`${prefix}-page-info`);
  if (!options.supported) {
    pager.hidden = true;
    return;
  }
  const totalKnown = typeof options.total === 'number' && Number.isFinite(options.total);
  const page = Math.floor(options.offset / options.limit) + 1;
  const pages = totalKnown ? Math.max(1, Math.ceil(options.total / options.limit)) : null;
  const show = totalKnown ? pages > 1 : options.count >= options.limit || options.offset > 0;
  pager.hidden = !show;
  if (!show) return;
  if (prev) prev.disabled = options.offset <= 0;
  if (next) {
    const hasNext = totalKnown ? options.offset + options.limit < options.total : options.count >= options.limit;
    next.disabled = !hasNext;
  }
  if (info) info.textContent = pages ? `第 ${page} / ${pages} 页` : `第 ${page} 页`;
}

function changePage(kind, delta) {
  const limit =
    kind === 'events'
      ? EVENTS_PAGE_SIZE
      : kind === 'segments'
        ? SEGMENTS_PAGE_SIZE
        : kind === 'audit'
          ? AUDIT_PAGE_SIZE
          : EXPORTS_PAGE_SIZE;
  const key =
    kind === 'events'
      ? 'eventsOffset'
      : kind === 'segments'
        ? 'segmentsOffset'
        : kind === 'audit'
          ? 'auditOffset'
          : 'exportsOffset';
  const target = Math.max(0, state[key] + delta * limit);
  if (target === state[key]) return;
  state[key] = target;
  if (kind === 'events') loadEvents();
  else if (kind === 'segments') loadSegments();
  else if (kind === 'audit') loadAuditLogs();
  else loadExports();
}

// ---- exports ------------------------------------------------------------

function isActiveExport(job) {
  return job && (job.status === 'queued' || job.status === 'running');
}

function statusLabel(status) {
  return (
    {
      queued: '排队中',
      running: '处理中',
      done: '已完成',
      failed: '失败',
    }[status] || status
  );
}

function stopExportsPolling() {
  if (state.exportsTimer) {
    clearInterval(state.exportsTimer);
    state.exportsTimer = null;
  }
}

function ensureExportsPolling() {
  if (state.exportsTimer) return;
  state.exportsTimer = setInterval(async () => {
    if (document.hidden) return;
    const result = await fetchExports(true);
    if (result === null) {
      stopExportsPolling();
      return;
    }
    if (!result) return;
    if (!result.hasActive) stopExportsPolling();
  }, EXPORTS_POLL_MS);
}

function updateExportsMeta(count) {
  const offset = state.exportsOffset;
  const total = state.exportsTotal;
  const totalKnown = typeof total === 'number';
  $('exports-count').textContent = totalKnown
    ? `共 ${total} 条`
    : offset > 0 || count > 0
      ? `已显示 ${offset + 1}–${offset + count} 条`
      : '';
  updatePager('exports', {
    offset,
    limit: EXPORTS_PAGE_SIZE,
    count,
    total,
    supported: state.exportsPaginationSupported,
  });
}

function renderExports(items) {
  const list = $('export-list');
  list.innerHTML = '';
  if (!items.length) {
    const empty = document.createElement('div');
    empty.className = 'job-empty';
    empty.textContent = '暂无导出任务';
    list.appendChild(empty);
    return;
  }

  for (const job of items) {
    const row = document.createElement('div');
    row.className = 'job';

    const head = document.createElement('div');
    head.className = 'job-head';
    const left = document.createElement('div');
    const title = document.createElement('div');
    title.className = 'job-title';
    title.textContent = formatSafeRange(job.start_ms, job.end_ms);
    const sub = document.createElement('div');
    sub.className = 'job-sub';
    sub.textContent = `${job.exact ? '精确重编码' : '快速复制'}${job.exact && job.height ? ` · ${job.height}p` : ''}`;
    left.appendChild(title);
    left.appendChild(sub);

    const actualStart = numberOrNull(job.actual_start_ms);
    const actualEnd = numberOrNull(job.actual_end_ms);
    if (actualStart !== null && actualEnd !== null && actualStart > 0 && actualEnd > actualStart) {
      const actual = document.createElement('div');
      actual.className = 'job-sub job-actual';
      actual.textContent = `实际写入 ${formatRangePrecise(actualStart, actualEnd)}`;
      left.appendChild(actual);
    }
    head.appendChild(left);

    const status = document.createElement('span');
    status.className = 'pill';
    if (job.status === 'done') status.classList.add('ok');
    if (job.status === 'failed') status.classList.add('warn');
    status.textContent = statusLabel(job.status);
    head.appendChild(status);
    row.appendChild(head);

    const statusText = document.createElement('div');
    statusText.className = `job-status${job.status === 'failed' ? ' error' : ''}`;
    if (job.status === 'failed') {
      statusText.textContent = job.error || '处理失败';
    } else if (job.status === 'running') {
      statusText.textContent = `${Math.round((job.progress || 0) * 100)}%`;
    } else if (job.status === 'queued') {
      statusText.textContent = '等待 NAS 媒体任务队列';
    }
    row.appendChild(statusText);

    const progress = document.createElement('div');
    progress.className = 'job-progress';
    const bar = document.createElement('span');
    bar.style.width = `${Math.round((job.progress || 0) * 100)}%`;
    progress.appendChild(bar);
    row.appendChild(progress);

    if (job.download_url) {
      const link = document.createElement('a');
      link.className = 'job-link';
      link.href = job.download_url;
      link.textContent = '下载 MP4';
      row.appendChild(link);
    }
    list.appendChild(row);
  }
}

async function fetchExports(quiet = false) {
  const legacyMode = state.exportsLegacyMode === true;
  const offset = legacyMode ? 0 : state.exportsOffset;
  const limit = legacyMode ? EXPORTS_LEGACY_LIMIT : EXPORTS_PAGE_SIZE;
  const requestId = ++state.exportsRequestId;
  let data;
  try {
    data = await api(`/api/exports?limit=${limit}&offset=${offset}`);
  } catch (err) {
    if (requestId === state.exportsRequestId && !quiet) {
      showToast(`读取导出任务失败：${err.message}`, true);
    }
    return null;
  }
  if (requestId !== state.exportsRequestId) return undefined;

  const payload = data && typeof data === 'object' ? data : {};
  const items = Array.isArray(payload.items) ? payload.items : [];
  const totalKnown = typeof payload.total === 'number' && Number.isFinite(payload.total);
  const total = totalKnown ? payload.total : items.length < limit ? offset + items.length : null;
  // Old /api/exports ignores offset and returns neither total nor offset.
  const supported = totalKnown || typeof payload.offset === 'number';

  if (!supported && !legacyMode) {
    // Rollout compatibility: keep the previous 50-item export view instead of
    // silently truncating to the new 20-item page size.
    state.exportsLegacyMode = true;
    state.exportsOffset = 0;
    return fetchExports(quiet);
  }

  const target = clampOffset(offset, limit, total, items.length);
  if (target !== offset) {
    state.exportsOffset = target;
    return fetchExports(quiet);
  }

  state.exportsTotal = total;
  state.exportsPaginationSupported = supported;
  renderExports(items);
  updateExportsMeta(items.length);
  return { items, hasActive: items.some(isActiveExport), total };
}

async function loadExports(quiet = false) {
  const result = await fetchExports(quiet);
  if (result && result.hasActive) ensureExportsPolling();
}

async function createExport(exact) {
  let range;
  try {
    range = validateRange();
  } catch (err) {
    showToast(err.message, true);
    return;
  }
  const height = exact ? Number($('exact-height').value || 0) : 0;
  const button = $(exact ? 'export-exact' : 'export-fast');
  button.disabled = true;
  try {
    await api('/api/exports', {
      method: 'POST',
      body: JSON.stringify({
        camera_id: state.info ? state.info.camera_id : undefined,
        start: new Date(range.start).toISOString(),
        end: new Date(range.end).toISOString(),
        exact,
        height,
      }),
    });
    showToast('导出任务已创建');
    state.exportsOffset = 0;
    await loadExports();
    ensureExportsPolling();
  } catch (err) {
    showToast(`创建导出失败：${err.message}`, true);
  } finally {
    button.disabled = false;
  }
}

// ---- segments (分片) ----------------------------------------------------

function buildSegmentCard(seg) {
  const card = document.createElement('article');
  card.className = 'segment-card';

  const media = document.createElement('div');
  media.className = 'segment-media';
  if (seg.thumbnail_url && seg.has_file) {
    const img = document.createElement('img');
    img.loading = 'lazy';
    img.decoding = 'async';
    img.alt = `分片 ${formatRangePrecise(seg.start_ms, seg.end_ms)} 缩略图`;
    img.src = seg.thumbnail_url;
    img.addEventListener('error', () => {
      img.replaceWith(noThumb('缩略图不可用'));
    });
    media.appendChild(img);
  } else {
    media.appendChild(noThumb('无缩略图'));
  }
  const timeTag = document.createElement('span');
  timeTag.className = 'event-time';
  timeTag.textContent = formatClock(seg.start_ms);
  media.appendChild(timeTag);
  card.appendChild(media);

  const body = document.createElement('div');
  body.className = 'event-body';

  const time = document.createElement('p');
  time.className = 'segment-time';
  time.textContent = formatRangePrecise(seg.start_ms, seg.end_ms);
  body.appendChild(time);

  const meta = document.createElement('div');
  meta.className = 'segment-meta';
  const parts = ['MP4'];
  if (seg.video_codec) parts.push(String(seg.video_codec).toUpperCase());
  if (seg.width && seg.height) parts.push(`${seg.width}×${seg.height}`);
  parts.push(formatDuration(seg.duration_ms || seg.end_ms - seg.start_ms));
  if (seg.size_bytes) parts.push(formatBytes(seg.size_bytes));
  meta.textContent = parts.join(' · ');
  body.appendChild(meta);

  const actions = document.createElement('div');
  actions.className = 'segment-actions';
  const jump = document.createElement('button');
  jump.type = 'button';
  jump.textContent = '在回放中打开';
  jump.title = '将分片起止时间填入回放并保留毫秒精度';
  jump.addEventListener('click', () => {
    setRangeInputs(seg.start_ms, seg.end_ms);
    switchTab('playback');
    window.scrollTo({ top: 0, behavior: 'smooth' });
    showToast('已填入分片时间，点击“播放区间”开始播放');
  });
  actions.appendChild(jump);
  body.appendChild(actions);

  card.appendChild(body);
  return card;
}

function renderSegments(items) {
  const grid = $('segment-grid');
  grid.innerHTML = '';
  const empty = $('segments-empty');
  if (!items.length) {
    if (empty) empty.hidden = false;
    return;
  }
  if (empty) empty.hidden = true;
  for (const seg of items) grid.appendChild(buildSegmentCard(seg));
}

function updateSegmentsMeta(count) {
  const offset = state.segmentsOffset;
  const total = state.segmentsTotal;
  const totalKnown = typeof total === 'number';
  $('segments-count').textContent = totalKnown
    ? `共 ${total} 个分片`
    : offset > 0 || count > 0
      ? `已显示 ${offset + 1}–${offset + count} 个`
      : '';
  updatePager('segments', {
    offset,
    limit: SEGMENTS_PAGE_SIZE,
    count,
    total,
    supported: true,
  });
}

async function fetchSegments(quiet = false) {
  const offset = state.segmentsOffset;
  const limit = SEGMENTS_PAGE_SIZE;
  const requestId = ++state.segmentsRequestId;
  // Polls pass quiet=true and must not create audit noise; only user-triggered
  // loads (quiet=false) carry audit=1 so the backend records segment.list.
  const audit = quiet === false ? '&audit=1' : '';
  let data;
  try {
    data = await api(`/api/segments?limit=${limit}&offset=${offset}${audit}`);
  } catch (err) {
    if (requestId === state.segmentsRequestId && !quiet) {
      showToast(`读取分片失败：${err.message}`, true);
    }
    return null;
  }
  if (requestId !== state.segmentsRequestId) return undefined;

  const payload = data && typeof data === 'object' ? data : {};
  const items = Array.isArray(payload.items) ? payload.items : [];
  const total = typeof payload.total === 'number' ? payload.total : null;
  const target = clampOffset(offset, limit, total, items.length);
  if (target !== offset) {
    state.segmentsOffset = target;
    return fetchSegments(quiet);
  }
  state.segmentsTotal = total;
  renderSegments(items);
  updateSegmentsMeta(items.length);
  return { items, total };
}

function loadSegments(quiet = false) {
  return fetchSegments(quiet);
}

// ---- playback -----------------------------------------------------------

function clearLiveRetry() {
  if (state.liveRetryTimer) {
    clearTimeout(state.liveRetryTimer);
    state.liveRetryTimer = null;
  }
}

function destroyHlsInstance() {
  if (!state.hls) return;
  try {
    state.hls.destroy();
  } catch {
    // ignore
  }
  state.hls = null;
}

function resetVideoElement() {
  const video = $('video');
  video.onloadedmetadata = null;
  video.onerror = null;
  video.pause();
  video.removeAttribute('src');
  video.load();
}

function stopPlayback(showDefaultPlaceholder = true) {
  clearLiveRetry();
  state.playbackToken += 1;
  destroyHlsInstance();
  if (state.sessionId) {
    releasePlaybackSession(state.sessionId, true);
    state.sessionId = null;
  }
  state.liveSessionId = null;
  state.playerMode = 'idle';
  state.bounds = null;
  resetVideoElement();
  const liveButton = $('live-btn');
  if (liveButton) {
    liveButton.disabled = false;
    liveButton.textContent = '实时播放';
  }
  $('player-info').textContent = '';
  if (showDefaultPlaceholder) {
    setPlaceholder('选择 A–B 时间后在此播放');
  }
}

function markPlayerError(message) {
  stopPlayback(false);
  setPlaceholder('无法播放该区间', message);
  showToast(message, true);
}

function playVideoBestEffort(autoMuted) {
  const video = $('video');
  if (autoMuted) video.muted = true;
  const promise = video.play();
  if (!promise || typeof promise.catch !== 'function') return;
  promise.catch(() => {
    // Autoplay with sound may be blocked; keep the picture playing muted.
    if (!video.muted) {
      video.muted = true;
      video.play().catch(() => {});
    }
  });
}

function installVideoBounds(bounds) {
  state.bounds = bounds;
  const video = $('video');
  if (video.dataset.boundsInstalled === '1') return;
  video.dataset.boundsInstalled = '1';

  video.addEventListener('timeupdate', () => {
    if (!state.bounds) return;
    if (video.currentTime >= state.bounds.end - 0.02) {
      video.pause();
      if (video.currentTime > state.bounds.end) {
        video.currentTime = state.bounds.end;
      }
    }
  });

  video.addEventListener('seeking', () => {
    if (!state.bounds) return;
    if (video.currentTime < state.bounds.start) {
      video.currentTime = state.bounds.start;
    } else if (video.currentTime > state.bounds.end) {
      video.currentTime = state.bounds.end;
    }
  });
}

function scheduleLiveRetry() {
  if (state.playerMode !== 'live' || state.liveRetryTimer) return;
  const delay = Math.min(
    LIVE_RETRY_MAX_MS,
    2000 * Math.pow(2, Math.min(state.liveRetryCount, 4))
  );
  state.liveRetryCount += 1;
  state.liveRetryTimer = setTimeout(() => {
    state.liveRetryTimer = null;
    if (state.playerMode !== 'live') return;
    startLive(true);
  }, delay);
}

function handleLiveFailure(message) {
  if (state.playerMode !== 'live') return;
  destroyHlsInstance();
  state.liveSessionId = null;
  state.bounds = null;
  resetVideoElement();
  setPlaceholder('实时预览中断，正在重连…', message || '');
  scheduleLiveRetry();
}

async function startLive(auto = false) {
  const retryCount = auto ? state.liveRetryCount : 0;
  stopPlayback(false);
  state.liveRetryCount = retryCount;
  const token = state.playbackToken;
  state.playerMode = 'live';
  state.bounds = null;

  const button = $('live-btn');
  if (button) {
    button.disabled = true;
    button.textContent = '连接实时…';
  }
  setPlaceholder(
    '正在连接实时预览…',
    auto ? '默认播放摄像头 RTSP 直播' : '正在建立 HLS 实时流'
  );
  $('player-info').textContent = '';

  const video = $('video');
  try {
    const response = await api('/api/live/start', { method: 'POST' });
    if (token !== state.playbackToken || state.playerMode !== 'live') return;

    state.liveSessionId = response.session_id || null;
    state.bounds = null;
    // Initial/default playback is muted so the browser can autoplay; the
    // native controls let the viewer turn sound on. An explicit button click
    // gets sound first and falls back to muted if the browser blocks it.
    video.muted = !!auto;

    if (state.hlsSupported) {
      const hls = new window.Hls({
        enableWorker: true,
        lowLatencyMode: true,
        backBufferLength: 30,
      });
      state.hls = hls;
      hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
        if (token !== state.playbackToken || state.playerMode !== 'live') return;
        hidePlaceholder();
        state.liveRetryCount = 0;
        playVideoBestEffort(auto);
      });
      hls.on(window.Hls.Events.ERROR, (_, data) => {
        if (!data || !data.fatal) return;
        if (token !== state.playbackToken || state.playerMode !== 'live') return;
        let hint = '实时预览中断，正在重连…';
        if (data.details === 'manifestParsingError' || data.type === 'mediaError') {
          hint = '浏览器可能无法解码实时流，正在尝试重连…';
        }
        handleLiveFailure(hint);
      });
      hls.loadSource(response.playlist_url);
      hls.attachMedia(video);
    } else if (state.nativeHls) {
      video.src = response.playlist_url;
      video.onloadedmetadata = () => {
        if (token !== state.playbackToken || state.playerMode !== 'live') return;
        hidePlaceholder();
        state.liveRetryCount = 0;
        playVideoBestEffort(auto);
      };
      video.onerror = () => {
        if (token !== state.playbackToken || state.playerMode !== 'live') return;
        handleLiveFailure('浏览器无法播放实时 HLS');
      };
    } else {
      throw new Error('当前浏览器不支持 HLS 播放');
    }

    $('player-info').textContent =
      `实时预览 · ${response.transcode ? 'H.264 转码' : '原码流复制'}` +
      (response.started_at_ms ? ` · 开始于 ${formatClock(response.started_at_ms)}` : '');
  } catch (err) {
    if (token !== state.playbackToken || state.playerMode !== 'live') return;
    const message = err && err.message ? err.message : String(err);
    const unavailable = message.includes('未配置') || message.includes('LIVE_RTSP_URL');
    if (unavailable) {
      state.playerMode = 'idle';
      state.liveSessionId = null;
      resetVideoElement();
      setPlaceholder(
        '实时预览未配置',
        '请设置 LIVE_RTSP_URL（建议使用摄像头子码流），或选择 A–B 回放'
      );
      if (!auto) showToast(message, true);
    } else {
      setPlaceholder('实时预览连接失败，正在重试…', message);
      if (!auto) showToast(`实时预览失败：${message}`, true);
      scheduleLiveRetry();
    }
  } finally {
    if (button && token === state.playbackToken) {
      button.disabled = false;
      button.textContent = '实时播放';
    }
  }
}

async function playRange() {
  let range;
  try {
    range = validateRange();
  } catch (err) {
    showToast(err.message, true);
    return;
  }

  const transcode = $('transcode').checked === true;
  const button = $('play-btn');
  button.disabled = true;
  button.textContent = '准备播放…';
  stopPlayback(false);
  state.liveRetryCount = 0;
  const token = state.playbackToken;
  state.playerMode = 'archive';
  $('video').muted = false;
  setPlaceholder('正在生成 HLS 播放会话…', transcode ? '兼容转码模式，J3455 上可能需要较久' : '流复制模式');
  $('player-info').textContent = '';

  try {
    const response = await api('/api/play', {
      method: 'POST',
      body: JSON.stringify({
        camera_id: state.info ? state.info.camera_id : undefined,
        start: new Date(range.start).toISOString(),
        end: new Date(range.end).toISOString(),
        // Always explicit: false must be able to override PLAYBACK_TRANSCODE.
        transcode,
      }),
    });

    if (token !== state.playbackToken || state.playerMode !== 'archive') {
      // The user switched to live/another playback while this session was
      // being generated. Release the orphan server session.
      if (response && response.session_id) {
        releasePlaybackSession(response.session_id, true);
      }
      return;
    }

    state.sessionId = response.session_id;
    const bounds = {
      start: response.start_position_ms / 1000,
      end: response.end_position_ms / 1000,
    };
    installVideoBounds(bounds);

    const video = $('video');
    const playlistUrl = response.playlist_url;

    if (state.hlsSupported) {
      const hls = new window.Hls({
        startPosition: bounds.start,
        enableWorker: true,
        lowLatencyMode: false,
      });
      state.hls = hls;
      hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
        if (token !== state.playbackToken || state.playerMode !== 'archive') return;
        hidePlaceholder();
        if (Number.isFinite(bounds.start)) {
          video.currentTime = bounds.start;
        }
        playVideoBestEffort(false);
      });
      hls.on(window.Hls.Events.ERROR, (_, data) => {
        if (!data || !data.fatal) return;
        if (token !== state.playbackToken || state.playerMode !== 'archive') return;
        if (!state.sessionId) return;
        let hint = '请确认 NAS 媒体服务正常，或换一个时间段重试。';
        if (data.details === 'manifestParsingError' || data.type === 'mediaError') {
          hint = '浏览器可能无法解码 4K HEVC。请勾选“兼容转码播放”后重试。';
        }
        markPlayerError(hint);
      });
      hls.loadSource(playlistUrl);
      hls.attachMedia(video);
    } else if (state.nativeHls) {
      video.src = playlistUrl;
      video.onloadedmetadata = () => {
        if (token !== state.playbackToken || state.playerMode !== 'archive') return;
        hidePlaceholder();
        video.currentTime = bounds.start;
        playVideoBestEffort(false);
      };
      video.onerror = () => {
        if (token !== state.playbackToken || state.playerMode !== 'archive') return;
        markPlayerError('浏览器无法播放该 HLS（可能是 HEVC 编码）。');
      };
    } else {
      throw new Error('当前浏览器不支持 HLS 播放');
    }

    const mediaStart = numberOrNull(response.media_start_ms);
    $('player-info').textContent =
      `请求 ${formatRangePrecise(range.start, range.end)} · 媒体起点 ${mediaStart !== null ? formatFullMs(mediaStart) : '未知'} · ${response.transcode ? 'H.264 转码' : '原码流复制'}`;
  } catch (err) {
    if (token !== state.playbackToken || state.playerMode !== 'archive') return;
    setPlaceholder('无法播放该区间', err.message);
    showToast(`播放失败：${err.message}`, true);
  } finally {
    if (token === state.playbackToken) {
      button.disabled = false;
      button.textContent = '播放区间';
    }
  }
}

// ---- events -------------------------------------------------------------

async function loadEvents(quiet = false) {
  const q = $('event-search').value.trim();
  const offset = state.eventsOffset;
  const limit = EVENTS_PAGE_SIZE;
  const requestId = ++state.eventsRequestId;
  // Polls pass quiet=true and must not create audit noise; only user-triggered
  // loads (quiet=false) carry audit=1 so the backend records event.list.
  const audit = quiet === false ? '&audit=1' : '';
  let data;
  try {
    data = await api(`/api/events?limit=${limit}&offset=${offset}&q=${encodeURIComponent(q)}${audit}`);
  } catch (err) {
    if (requestId === state.eventsRequestId && !quiet) {
      showToast(`读取事件失败：${err.message}`, true);
    }
    return;
  }
  if (requestId !== state.eventsRequestId) return;

  const payload = data && typeof data === 'object' ? data : {};
  const items = Array.isArray(payload.items) ? payload.items : [];
  const totalKnown = typeof payload.total === 'number' && Number.isFinite(payload.total);
  const total = totalKnown ? payload.total : items.length < limit ? offset + items.length : null;
  const supported = totalKnown || typeof payload.offset === 'number';

  const target = clampOffset(offset, limit, total, items.length);
  if (target !== offset) {
    state.eventsOffset = target;
    return loadEvents(quiet);
  }

  state.eventsTotal = total;
  state.eventsPaginationSupported = supported;
  renderEvents(items);
  updateEventsMeta(items.length);
}

function updateEventsMeta(count) {
  const offset = state.eventsOffset;
  const total = state.eventsTotal;
  const totalKnown = typeof total === 'number';
  $('events-count').textContent = totalKnown
    ? `共 ${total} 条`
    : offset > 0 || count > 0
      ? `已显示 ${offset + 1}–${offset + count} 条`
      : '';
  updatePager('events', {
    offset,
    limit: EVENTS_PAGE_SIZE,
    count,
    total,
    supported: state.eventsPaginationSupported,
  });
}

function renderEvents(items) {
  const grid = $('event-grid');
  const empty = $('events-empty');
  grid.innerHTML = '';
  if (!items.length) {
    const q = $('event-search').value.trim();
    $('events-empty-title').textContent = q ? '没有匹配的事件。' : '暂无事件。';
    $('events-empty-detail').textContent = q
      ? '换个关键词，或清空搜索查看全部事件。'
      : '外部检测设备调用 POST /api/events 后，事件会出现在这里。';
    empty.hidden = false;
    return;
  }
  empty.hidden = true;

  const fragment = document.createDocumentFragment();
  for (const event of items) {
    fragment.appendChild(buildEventCard(event));
  }
  grid.appendChild(fragment);
}

function buildEventCard(event) {
  const range = eventWindow(event);
  const card = document.createElement('article');
  card.className = 'event-card';

  const media = document.createElement('div');
  media.className = 'event-media';

  if (event.has_thumbnail && event.thumbnail_url) {
    const img = document.createElement('img');
    img.alt = '事件视频缩略图';
    img.loading = 'lazy';
    img.src = `${event.thumbnail_url}?v=${event.updated_at_ms || ''}`;
    img.addEventListener('error', () => {
      img.remove();
      media.appendChild(noThumb('缩略图读取失败'));
    });
    media.appendChild(img);
  } else {
    media.appendChild(
      noThumb(event.thumbnail_status === 'pending' ? '缩略图生成中' : '暂无缩略图')
    );
  }

  const time = document.createElement('div');
  time.className = 'event-time';
  time.textContent = formatRangeShort(range.start, range.end);
  time.title = formatSafeRange(range.start, range.end);
  media.appendChild(time);

  if (event.has_clip && event.clip_url) {
    media.style.cursor = 'pointer';
    media.addEventListener('click', () => openEventDialog(event));
  }
  card.appendChild(media);

  const body = document.createElement('div');
  body.className = 'event-body';

  const caption = document.createElement('p');
  caption.className = 'event-caption';
  caption.textContent = event.caption || '等待转述…';
  body.appendChild(caption);

  const meta = document.createElement('div');
  meta.className = 'event-meta';
  const date = document.createElement('span');
  date.textContent = formatDate(range.start);
  meta.appendChild(date);

  if (event.person_count != null) {
    const people = document.createElement('span');
    people.textContent = `${event.person_count} 人`;
    meta.appendChild(people);
  }

  if (event.clip_status === 'pending') {
    meta.appendChild(pill('片段生成中', 'warn'));
  } else if (event.clip_status === 'failed') {
    meta.appendChild(pill('片段失败', 'warn'));
  } else if (event.clip_status === 'disabled') {
    meta.appendChild(pill('不生成片段'));
  } else if (event.clip_status === 'ready') {
    if (event.has_clip) meta.appendChild(pill('片段可用', 'ok'));
    else meta.appendChild(pill('片段文件缺失', 'warn'));
  }

  if (event.thumbnail_status === 'pending') {
    meta.appendChild(pill('缩略图待生成'));
  } else if (event.thumbnail_status === 'failed') {
    meta.appendChild(pill('缩略图失败', 'warn'));
  }
  if (!event.caption) {
    meta.appendChild(pill('等待转述'));
  }
  body.appendChild(meta);

  const failure = event.failure_reason || event.clip_error;
  if (failure && event.clip_status !== 'ready' && event.clip_status !== 'disabled') {
    const failureText = formatFailureReason(failure);
    if (failureText) {
      const error = document.createElement('p');
      error.className = `event-error${event.clip_status === 'pending' ? ' retry' : ''}`;
      error.textContent = failureText;
      error.title = failureText;
      body.appendChild(error);
    }
  }

  const actions = document.createElement('div');
  actions.className = 'event-actions';

  if (event.has_clip && event.clip_url) {
    const play = document.createElement('button');
    play.type = 'button';
    play.textContent = '播放片段';
    play.addEventListener('click', () => openEventDialog(event));
    actions.appendChild(play);
  }

  const jump = document.createElement('button');
  jump.type = 'button';
  jump.textContent = '在回放中打开';
  jump.title = '保留事件起止时间的毫秒精度';
  jump.addEventListener('click', () => {
    setRangeInputs(range.start, range.end);
    switchTab('playback');
    window.scrollTo({ top: 0, behavior: 'smooth' });
    showToast('已填入事件时间（保留毫秒），点击“播放区间”开始播放');
  });
  actions.appendChild(jump);

  body.appendChild(actions);
  card.appendChild(body);
  return card;
}

function noThumb(text) {
  const el = document.createElement('div');
  el.className = 'no-thumb';
  el.textContent = text;
  return el;
}

function pill(text, cls = '') {
  const el = document.createElement('span');
  el.className = `pill ${cls}`.trim();
  el.textContent = text;
  return el;
}

function openEventDialog(event) {
  if (!event.has_clip || !event.clip_url) {
    showToast('事件片段尚未生成', true);
    return;
  }
  const range = eventWindow(event);
  const dialog = $('event-dialog');
  const video = $('event-video');
  $('event-modal-title').textContent = '事件片段';
  $('event-modal-time').textContent = formatRangePrecise(range.start, range.end);
  $('event-modal-caption').textContent = event.caption || '';
  video.src = `${event.clip_url}?v=${event.updated_at_ms || ''}`;
  video.load();
  dialog.showModal();
  video.play().catch(() => {});
}

// ---- users (用户管理) ----------------------------------------------------

function buildUserRow(user, total) {
  const row = document.createElement('tr');
  const isSelf = !!(state.me && user.id === state.me.id);

  const nameCell = document.createElement('td');
  const name = document.createElement('span');
  name.className = 'user-name';
  name.textContent = user.username || '—';
  nameCell.appendChild(name);
  if (isSelf) {
    nameCell.appendChild(document.createTextNode(' '));
    nameCell.appendChild(pill('当前用户', 'ok'));
  }
  row.appendChild(nameCell);

  const createdCell = document.createElement('td');
  createdCell.className = 'user-time';
  const createdMs = numberOrNull(user.created_at_ms);
  createdCell.textContent = createdMs !== null ? formatFull(createdMs) : '—';
  if (createdMs !== null) createdCell.title = formatFullMs(createdMs);
  row.appendChild(createdCell);

  const loginCell = document.createElement('td');
  loginCell.className = 'user-time';
  const loginMs = numberOrNull(user.last_login_ms);
  loginCell.textContent = loginMs !== null && loginMs > 0 ? formatFull(loginMs) : '从未登录';
  if (loginMs !== null && loginMs > 0) loginCell.title = formatFullMs(loginMs);
  row.appendChild(loginCell);

  const actionsCell = document.createElement('td');
  const actions = document.createElement('div');
  actions.className = 'row-actions';

  if (!isSelf) {
    const reset = document.createElement('button');
    reset.type = 'button';
    reset.textContent = '重置密码';
    reset.title = '重置该用户的密码并使其所有会话失效';
    reset.addEventListener('click', () => openResetPassword(user));
    actions.appendChild(reset);
  }

  const remove = document.createElement('button');
  remove.type = 'button';
  remove.className = 'danger-button';
  remove.textContent = '删除';
  remove.disabled = isSelf || total <= 1;
  remove.title = isSelf
    ? '不能删除当前登录用户'
    : total <= 1
      ? '不能删除最后一个用户'
      : '删除该用户，并使其所有会话失效';
  remove.addEventListener('click', () => deleteUser(user));
  actions.appendChild(remove);

  actionsCell.appendChild(actions);
  row.appendChild(actionsCell);
  return row;
}

function renderUsers(items, total) {
  const list = $('users-list');
  list.replaceChildren();
  const empty = $('users-empty');
  if (!items.length) {
    if (empty) empty.hidden = false;
  } else if (empty) {
    empty.hidden = true;
  }
  const fragment = document.createDocumentFragment();
  for (const user of items) fragment.appendChild(buildUserRow(user, total));
  list.appendChild(fragment);
  $('users-count').textContent = `共 ${total} 个用户`;
}

async function loadUsers(quiet = false) {
  const me = await ensureMe();
  if (!me) return;
  const requestId = ++state.usersRequestId;
  let data;
  try {
    data = await api('/api/users');
  } catch (err) {
    if (requestId === state.usersRequestId && !quiet) {
      showToast(`读取用户失败：${err.message}`, true);
    }
    return;
  }
  if (requestId !== state.usersRequestId) return;
  const payload = data && typeof data === 'object' ? data : {};
  const items = Array.isArray(payload.items) ? payload.items : [];
  const total =
    typeof payload.total === 'number' && Number.isFinite(payload.total) ? payload.total : items.length;
  state.users = items;
  state.usersTotal = total;
  renderUsers(items, total);
}

async function createUser(event) {
  event.preventDefault();
  const username = $('new-username').value.trim();
  const password = $('new-password').value;
  if (!username || !password) {
    showToast('请填写用户名和初始密码', true);
    return;
  }
  if (!USERNAME_PATTERN.test(username)) {
    showToast('用户名需为 3–32 位字母、数字、下划线、点或短横线', true);
    return;
  }
  if (password.length < 8) {
    showToast('密码至少 8 位', true);
    return;
  }
  if (password.length > 200) {
    showToast('密码不能超过 200 位', true);
    return;
  }
  const button = $('create-user-btn');
  button.disabled = true;
  try {
    await api('/api/users', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    });
    $('new-username').value = '';
    $('new-password').value = '';
    showToast(`已创建用户 ${username}`);
    await loadUsers();
  } catch (err) {
    showToast(`创建用户失败：${err.message}`, true);
  } finally {
    button.disabled = false;
  }
}

async function changeOwnPassword(event) {
  event.preventDefault();
  const current = $('my-current-password').value;
  const next = $('my-new-password').value;
  const confirm = $('my-confirm-password').value;
  if (!current || !next) {
    showToast('请填写当前密码和新密码', true);
    return;
  }
  if (next.length < 8) {
    showToast('新密码至少 8 位', true);
    return;
  }
  if (next.length > 200) {
    showToast('新密码不能超过 200 位', true);
    return;
  }
  if (next !== confirm) {
    showToast('两次输入的新密码不一致', true);
    return;
  }
  const button = $('change-password-btn');
  button.disabled = true;
  try {
    await api('/api/me/password', {
      method: 'POST',
      body: JSON.stringify({ current_password: current, new_password: next }),
    });
    $('my-current-password').value = '';
    $('my-new-password').value = '';
    $('my-confirm-password').value = '';
    showToast('密码已修改，其他会话已退出');
  } catch (err) {
    showToast(`修改密码失败：${err.message}`, true);
  } finally {
    button.disabled = false;
  }
}

function openResetPassword(user) {
  state.resetTarget = user;
  $('reset-password-title').textContent = `重置 ${user.username} 的密码`;
  $('reset-password-input').value = '';
  $('reset-password-confirm').value = '';
  const error = $('reset-password-error');
  error.textContent = '';
  error.hidden = true;
  $('reset-password-dialog').showModal();
  $('reset-password-input').focus();
}

function resetResetPasswordForm() {
  state.resetTarget = null;
  $('reset-password-input').value = '';
  $('reset-password-confirm').value = '';
  const error = $('reset-password-error');
  error.textContent = '';
  error.hidden = true;
  $('reset-password-submit').disabled = false;
}

function showResetPasswordError(message) {
  const error = $('reset-password-error');
  error.textContent = message;
  error.hidden = !message;
}

async function submitResetPassword(event) {
  event.preventDefault();
  const target = state.resetTarget;
  if (!target) return;
  const next = $('reset-password-input').value;
  const confirm = $('reset-password-confirm').value;
  showResetPasswordError('');
  if (next.length < 8) {
    showResetPasswordError('新密码至少 8 位');
    return;
  }
  if (next.length > 200) {
    showResetPasswordError('新密码不能超过 200 位');
    return;
  }
  if (next !== confirm) {
    showResetPasswordError('两次输入的新密码不一致');
    return;
  }
  const button = $('reset-password-submit');
  button.disabled = true;
  try {
    await api(`/api/users/${encodeURIComponent(target.id)}/password`, {
      method: 'POST',
      body: JSON.stringify({ new_password: next }),
    });
    showToast(`已重置 ${target.username} 的密码，该用户需重新登录`);
    $('reset-password-dialog').close();
  } catch (err) {
    showResetPasswordError(`重置失败：${err.message}`);
    button.disabled = false;
  }
}

async function deleteUser(user) {
  if (!user) return;
  if (!state.me) {
    showToast('当前用户信息尚未加载，请稍后重试', true);
    return;
  }
  if (user.id === state.me.id) {
    showToast('不能删除当前登录用户', true);
    return;
  }
  if ((state.usersTotal ?? state.users.length) <= 1) {
    showToast('不能删除最后一个用户', true);
    return;
  }
  if (!window.confirm(`确定删除用户“${user.username}”吗？该用户的所有会话将立即失效。`)) return;
  try {
    await api(`/api/users/${encodeURIComponent(user.id)}`, { method: 'DELETE' });
    showToast(`已删除用户 ${user.username}`);
    await loadUsers();
  } catch (err) {
    showToast(`删除用户失败：${err.message}`, true);
  }
}

// ---- audit logs (行为日志) -----------------------------------------------

function formatAuditDetail(detail) {
  if (detail === null || detail === undefined) return '';
  if (typeof detail === 'string') {
    const trimmed = detail.trim();
    if (!trimmed) return '';
    if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
      try {
        return JSON.stringify(JSON.parse(trimmed), null, 2);
      } catch {
        return detail;
      }
    }
    return detail;
  }
  try {
    return JSON.stringify(detail, null, 2);
  } catch {
    return String(detail);
  }
}

function auditSuccess(entry) {
  return !(entry.success === false || entry.success === 0 || entry.success === '0');
}

function buildAuditRow(entry) {
  const row = document.createElement('tr');

  const timeCell = document.createElement('td');
  timeCell.className = 'audit-time';
  const ts = numberOrNull(entry.ts_ms);
  timeCell.textContent = ts !== null ? formatFullMs(ts) : '—';
  if (ts !== null) timeCell.title = formatFullMs(ts);
  row.appendChild(timeCell);

  const actorCell = document.createElement('td');
  actorCell.textContent = entry.actor || '—';
  row.appendChild(actorCell);

  const actionCell = document.createElement('td');
  actionCell.className = 'audit-action';
  actionCell.textContent = entry.action || '—';
  row.appendChild(actionCell);

  const targetCell = document.createElement('td');
  targetCell.className = 'audit-target';
  targetCell.textContent = entry.target || '—';
  row.appendChild(targetCell);

  const detailCell = document.createElement('td');
  detailCell.className = 'audit-detail-cell';
  const detailText = formatAuditDetail(entry.detail);
  if (detailText) {
    const detail = document.createElement('div');
    detail.className = 'audit-detail clamped';
    detail.textContent = detailText;
    detailCell.appendChild(detail);
    const lines = detailText.split('\n').length;
    if (detailText.length > 140 || lines > 3) {
      const toggle = document.createElement('button');
      toggle.type = 'button';
      toggle.className = 'text-button audit-toggle';
      toggle.textContent = '展开';
      toggle.setAttribute('aria-expanded', 'false');
      toggle.addEventListener('click', () => {
        const expanded = detail.classList.toggle('expanded');
        toggle.textContent = expanded ? '收起' : '展开';
        toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
      });
      detailCell.appendChild(toggle);
    }
  } else {
    detailCell.textContent = '—';
  }
  row.appendChild(detailCell);

  const ipCell = document.createElement('td');
  ipCell.className = 'audit-ip';
  ipCell.textContent = entry.ip || '—';
  row.appendChild(ipCell);

  const resultCell = document.createElement('td');
  const ok = auditSuccess(entry);
  resultCell.appendChild(pill(ok ? '成功' : '失败', ok ? 'ok' : 'warn'));
  row.appendChild(resultCell);

  return row;
}

function auditQuery() {
  const limit = AUDIT_PAGE_SIZE;
  const offset = state.auditOffset;
  const action = $('audit-action').value;
  const actor = $('audit-actor').value.trim();
  const parts = [`limit=${limit}`, `offset=${offset}`];
  if (action) parts.push(`action=${encodeURIComponent(action)}`);
  if (actor) parts.push(`actor=${encodeURIComponent(actor)}`);
  return parts.join('&');
}

function updateAuditMeta(count) {
  const offset = state.auditOffset;
  const total = state.auditTotal;
  const totalKnown = typeof total === 'number';
  $('audit-count').textContent = totalKnown
    ? `共 ${total} 条`
    : offset > 0 || count > 0
      ? `已显示 ${offset + 1}–${offset + count} 条`
      : '';
  updatePager('audit', {
    offset,
    limit: AUDIT_PAGE_SIZE,
    count,
    total,
    supported: true,
  });
}

function renderAuditLogs(items) {
  const list = $('audit-list');
  list.replaceChildren();
  const empty = $('audit-empty');
  if (!items.length) {
    const filtered = $('audit-action').value || $('audit-actor').value.trim();
    $('audit-empty-text').textContent = filtered ? '没有匹配的行为日志。' : '暂无行为日志。';
    if (empty) empty.hidden = false;
    return;
  }
  if (empty) empty.hidden = true;
  const fragment = document.createDocumentFragment();
  for (const entry of items) fragment.appendChild(buildAuditRow(entry));
  list.appendChild(fragment);
}

async function loadAuditLogs(quiet = false) {
  const limit = AUDIT_PAGE_SIZE;
  const offset = state.auditOffset;
  const query = auditQuery();
  const requestId = ++state.auditRequestId;
  let data;
  try {
    data = await api(`/api/audit-logs?${query}`);
  } catch (err) {
    if (requestId === state.auditRequestId && !quiet) {
      showToast(`读取行为日志失败：${err.message}`, true);
    }
    return;
  }
  if (requestId !== state.auditRequestId) return;
  const payload = data && typeof data === 'object' ? data : {};
  const items = Array.isArray(payload.items) ? payload.items : [];
  const total =
    typeof payload.total === 'number' && Number.isFinite(payload.total) ? payload.total : null;
  const target = clampOffset(offset, limit, total, items.length);
  if (target !== offset) {
    state.auditOffset = target;
    return loadAuditLogs(quiet);
  }
  state.auditTotal = total;
  renderAuditLogs(items);
  updateAuditMeta(items.length);
}

function applyAuditFilters(event) {
  if (event) event.preventDefault();
  state.auditOffset = 0;
  loadAuditLogs();
}

function resetAuditFilters() {
  $('audit-action').value = '';
  $('audit-actor').value = '';
  state.auditOffset = 0;
  loadAuditLogs();
}

// ---- tabs / init --------------------------------------------------------

function switchTab(name) {
  state.activeTab = name;
  document.querySelectorAll('.tab').forEach((tab) => {
    tab.classList.toggle('active', tab.dataset.tab === name);
  });
  document.querySelectorAll('.tab-panel').forEach((panel) => {
    panel.hidden = panel.id !== `tab-${name}`;
  });
  if (name === 'events') {
    loadEvents();
  } else if (name === 'segments') {
    loadSegments();
  } else if (name === 'users') {
    loadUsers();
  } else if (name === 'audit') {
    loadAuditLogs();
  }
}

function resetSearchAndReload() {
  clearTimeout(state.searchTimer);
  state.eventsOffset = 0;
  loadEvents();
}

function init() {
  state.hlsSupported = !!(window.Hls && window.Hls.isSupported());
  state.nativeHls = !!$('video').canPlayType('application/vnd.apple.mpegurl');

  document.querySelectorAll('.tab').forEach((tab) => {
    tab.addEventListener('click', () => switchTab(tab.dataset.tab));
  });

  $('live-btn').addEventListener('click', () => startLive(false));
  $('play-btn').addEventListener('click', playRange);
  $('export-fast').addEventListener('click', () => createExport(false));
  $('export-exact').addEventListener('click', () => createExport(true));
  $('refresh-exports').addEventListener('click', () => loadExports());
  $('refresh-events').addEventListener('click', () => loadEvents());
  $('refresh-segments').addEventListener('click', () => loadSegments());
  $('refresh-health').addEventListener('click', () => loadHealth());
  $('event-search-btn').addEventListener('click', () => resetSearchAndReload());
  $('event-search').addEventListener('input', () => {
    clearTimeout(state.searchTimer);
    state.eventsOffset = 0;
    // Invalidate responses for the previous query as soon as typing starts.
    state.eventsRequestId += 1;
    state.searchTimer = setTimeout(() => loadEvents(true), 320);
  });
  $('event-search').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      resetSearchAndReload();
    }
  });

  bindRangePrecision();
  $('transcode').addEventListener('change', () => {
    state.transcodeTouched = true;
    updateTranscodeState();
  });
  updateTranscodeState();

  $('events-prev').addEventListener('click', () => changePage('events', -1));
  $('events-next').addEventListener('click', () => changePage('events', 1));
  $('segments-prev').addEventListener('click', () => changePage('segments', -1));
  $('segments-next').addEventListener('click', () => changePage('segments', 1));
  $('exports-prev').addEventListener('click', () => changePage('exports', -1));
  $('exports-next').addEventListener('click', () => changePage('exports', 1));

  $('logout-btn').addEventListener('click', logout);
  $('create-user-form').addEventListener('submit', createUser);
  $('change-password-form').addEventListener('submit', changeOwnPassword);
  $('refresh-users').addEventListener('click', () => loadUsers());
  $('reset-password-form').addEventListener('submit', submitResetPassword);
  $('reset-password-cancel').addEventListener('click', () => $('reset-password-dialog').close());
  $('reset-password-close').addEventListener('click', () => $('reset-password-dialog').close());
  $('reset-password-dialog').addEventListener('close', resetResetPasswordForm);
  $('reset-password-dialog').addEventListener('click', (e) => {
    if (e.target === $('reset-password-dialog')) $('reset-password-dialog').close();
  });

  $('refresh-audit').addEventListener('click', () => loadAuditLogs());
  $('audit-filter-form').addEventListener('submit', applyAuditFilters);
  $('audit-action').addEventListener('change', applyAuditFilters);
  $('audit-reset').addEventListener('click', resetAuditFilters);
  $('audit-prev').addEventListener('click', () => changePage('audit', -1));
  $('audit-next').addEventListener('click', () => changePage('audit', 1));

  const dialog = $('event-dialog');
  const modalVideo = $('event-video');
  $('event-modal-close').addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', (e) => {
    if (e.target === dialog) dialog.close();
  });
  dialog.addEventListener('close', () => {
    modalVideo.pause();
    modalVideo.removeAttribute('src');
    modalVideo.load();
  });

  window.addEventListener('pagehide', () => {
    if (state.sessionId) {
      releasePlaybackSession(state.sessionId, true);
    }
  });

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) return;
    loadHealth();
    if (state.activeTab === 'events') loadEvents(true);
    if (state.activeTab === 'segments') loadSegments(true);
    if (state.activeTab === 'users') loadUsers(true);
    if (state.activeTab === 'audit') loadAuditLogs(true);
  });

  loadMe();
  loadInfo();
  loadHealth();
  startHealthPolling();
  loadExports(true);
  loadEvents(true);
  state.eventsTimer = setInterval(() => {
    if (state.activeTab === 'events' && !document.hidden) loadEvents(true);
  }, EVENTS_REFRESH_MS);
  state.segmentsTimer = setInterval(() => {
    if (state.activeTab === 'segments' && !document.hidden) loadSegments(true);
  }, SEGMENTS_REFRESH_MS);

  // The main page opens on the RTSP live preview. Muted autoplay is allowed by
  // browsers; the user can unmute or press 实时播放 to restart with sound.
  startLive(true);
}

document.addEventListener('DOMContentLoaded', init);
