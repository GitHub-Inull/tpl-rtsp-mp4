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
const YOLO_STATUS_POLL_MS = 10000;
const YOLO_PREVIEW_POLL_MS = 5000;
const YOLO_FRAME_LEASE_SECONDS = 30;
const LIVE_RETRY_MAX_MS = 30000;
const USERNAME_PATTERN = /^[A-Za-z0-9_.-]{3,32}$/;
const CAPTION_MAX_CHARS = 4000;
const EVENT_TYPE_LABELS = {
  bed_motion: '床上活动',
  other_person: '其他人进入',
  main_person_leave_area: '主人物离开区域',
};

const state = {
  info: null,
  activeTab: 'playback',
  initialTabApplied: false,
  hls: null,
  sessionId: null,
  allowGapsSessionId: null,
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
  yoloStatusTimer: null,
  yoloPreviewTimer: null,
  yoloStatusRequestId: 0,
  yoloPreviewRequestId: 0,
  yoloConfigured: null,
  yoloReachable: false,
  yoloBusy: false,
  yoloStatus: null,
  yoloDraft: null,
  yoloDraftDirty: false,
  yoloPreviewVariant: 'current',
  yoloPreviewUrl: null,
  yoloPreviewLoading: false,
  yoloPreviewAvailable: false,
  yoloPreviewFrameId: null,
  yoloPreviewNextFrameId: null,
  yoloPreviewNextStale: false,
  yoloPreviewSignature: null,
  yoloPreviewNextSignature: null,
  yoloPendingId: null,
  yoloLoadedPendingId: null,
  yoloPendingPreviewLoading: null,
  yoloPendingLastSnapshot: null,
  yoloPendingSeq: 0,
  yoloManualLease: null,
  yoloManualLeaseTimer: null,
  yoloDraw: null,
  captionEvent: null,
  captionBusy: false,
  recaptionBusy: false,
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

function setAllowGapsState(allowGaps, missingIntervals = []) {
  const checkbox = $('allow-gaps');
  if (checkbox) checkbox.checked = allowGaps === true;
  const notice = $('allow-gaps-notice');
  if (!notice) return;
  if (allowGaps !== true) {
    notice.hidden = true;
    notice.textContent = '';
    return;
  }
  const intervals = Array.isArray(missingIntervals)
    ? missingIntervals.filter((item) => Array.isArray(item) && item.length >= 2)
    : [];
  if (intervals.length) {
    const text = intervals
      .map(([start, end]) => formatRangePrecise(start, end))
      .join('；');
    notice.textContent = `本次回放跳过缺失区间：${text}`;
  } else {
    notice.textContent = '本次回放已允许跳过缺口（未发现缺失区间）。';
  }
  notice.hidden = false;
}

function clearAllowGapsState() {
  state.allowGapsSessionId = null;
  setAllowGapsState(false);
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
  // allow_gaps is deliberately playback-only; exports keep strict gap rejection.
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
  }
  if (state.allowGapsSessionId && state.allowGapsSessionId !== state.sessionId) {
    releasePlaybackSession(state.allowGapsSessionId, true);
  }
  state.sessionId = null;
  state.allowGapsSessionId = null;
  setAllowGapsState(false);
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
  const allowGaps = $('allow-gaps').checked === true;
  const button = $('play-btn');
  button.disabled = true;
  button.textContent = '准备播放…';
  stopPlayback(false);
  state.liveRetryCount = 0;
  const token = state.playbackToken;
  state.playerMode = 'archive';
  $('video').muted = false;
  setAllowGapsState(false);
  setPlaceholder(
    '正在生成 HLS 播放会话…',
    transcode
      ? '兼容转码模式，J3455 上可能需要较久'
      : allowGaps
        ? '流复制模式（已允许跳过缺口）'
        : '流复制模式'
  );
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
        // This opt-in applies only to this archive playback request.
        allow_gaps: allowGaps,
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
    if (response.allow_gaps === true) {
      state.allowGapsSessionId = response.session_id;
      setAllowGapsState(true, response.missing_intervals);
    } else {
      state.allowGapsSessionId = null;
      setAllowGapsState(false);
    }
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
      `请求 ${formatRangePrecise(range.start, range.end)} · 媒体起点 ${mediaStart !== null ? formatFullMs(mediaStart) : '未知'} · ${response.transcode ? 'H.264 转码' : '原码流复制'}` +
      (response.allow_gaps === true ? ' · 已允许跳过缺口' : '');
  } catch (err) {
    if (token !== state.playbackToken || state.playerMode !== 'archive') return;
    setAllowGapsState(false);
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

  if (Array.isArray(event.event_types)) {
    for (const type of event.event_types) {
      const label = EVENT_TYPE_LABELS[type];
      if (label) meta.appendChild(pill(label));
    }
  }
  if (event.caption_source === 'manual') {
    meta.appendChild(pill('人工描述'));
  } else if (event.caption_source === 'recaption') {
    meta.appendChild(pill('重新转述'));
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

  const edit = document.createElement('button');
  edit.type = 'button';
  edit.textContent = '编辑描述';
  edit.title = '编辑当前描述；片段就绪后可重新转述';
  edit.addEventListener('click', () => openCaptionDialog(event));
  actions.appendChild(edit);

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

// ---- YOLO monitor -------------------------------------------------------

function yoloSetError(message) {
  const el = $('yolo-error');
  if (!el) return;
  el.textContent = message || '';
  el.hidden = !message;
}

function yoloSetManualError(message) {
  const el = $('yolo-manual-error');
  if (!el) return;
  el.textContent = message || '';
  el.hidden = !message;
}

function yoloRoiCopy(value) {
  if (!Array.isArray(value) || value.length !== 4) return null;
  const numbers = value.map(Number);
  if (!numbers.every((item) => Number.isFinite(item))) return null;
  return numbers;
}

function yoloRoiText(value) {
  const roi = yoloRoiCopy(value);
  if (!roi) return '';
  return `[${roi.map((item) => item.toFixed(3)).join(', ')}]`;
}

function yoloCalibration(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  return value;
}

function yoloCurrent() {
  return yoloCalibration(state.yoloStatus && state.yoloStatus.current_calibration);
}

function yoloPending() {
  return yoloCalibration(state.yoloStatus && state.yoloStatus.pending_proposal);
}

function yoloProposalId(proposal) {
  const value = proposal && proposal.proposal_id;
  return typeof value === 'string' && value.trim() !== '' ? value : null;
}

function yoloPendingSignature(proposal) {
  if (!proposal || typeof proposal !== 'object') return null;
  const parts = [];
  for (const key of ['proposal_id', 'base_version', 'generated_at', 'created_at']) {
    if (proposal[key] !== undefined && proposal[key] !== null) parts.push(`${key}=${String(proposal[key])}`);
  }
  for (const key of ['bed_roi', 'person_roi', 'sofa_roi', 'other_person_roi']) {
    if (proposal[key] !== undefined) parts.push(`${key}=${JSON.stringify(proposal[key])}`);
  }
  return parts.length ? parts.join('|') : null;
}

// Decide whether an incoming status payload may replace the pending proposal
// shown to the operator.  If the same proposal_id comes back with a
// different signature (a transient/mixed status response), skip it; the
// backend never reuses a proposal_id, so a genuine replacement always has a
// new ID.
function yoloAcceptPending(pending) {
  const next = {
    id: yoloProposalId(pending),
    signature: yoloPendingSignature(pending),
  };
  const last = state.yoloPendingLastSnapshot;
  if (
    next.id &&
    last &&
    last.id === next.id &&
    last.signature !== next.signature
  ) {
    return false;
  }
  state.yoloPendingLastSnapshot = next;
  return true;
}

async function yoloEnsurePendingProposal(proposalId) {
  if (yoloProposalId(yoloPending()) !== proposalId) {
    await loadYoloStatus(true);
  }
  return yoloProposalId(yoloPending()) === proposalId;
}

function yoloPendingSeqValue() {
  return state.yoloPendingSeq;
}

function yoloDraftFrom(calibration) {
  const source = calibration || {};
  return {
    bed_roi: yoloRoiCopy(source.bed_roi),
    person_roi: yoloRoiCopy(source.person_roi),
    sofa_roi: yoloRoiCopy(source.sofa_roi),
    other_person_roi: yoloRoiCopy(source.other_person_roi),
  };
}

function yoloSyncDraft(force = false) {
  if (force || !state.yoloDraftDirty || state.yoloDraft === null) {
    state.yoloDraft = yoloDraftFrom(yoloCurrent());
    state.yoloDraftDirty = false;
  }
}

function yoloCalibrationMeta(calibration) {
  if (!calibration) return [];
  const parts = [];
  const version = numberOrNull(calibration.version);
  if (version !== null) parts.push(`v${Math.trunc(version)}`);
  if (calibration.source) parts.push(`来源 ${calibration.source}`);
  const confidence = numberOrNull(calibration.confidence);
  if (confidence !== null) parts.push(`置信度 ${confidence.toFixed(2)}`);
  if (calibration.confirmed_by) parts.push(`确认人 ${calibration.confirmed_by}`);
  if (calibration.last_operator) parts.push(`操作者 ${calibration.last_operator}`);
  return parts.length ? [parts.join(' · ')] : [];
}

function yoloFillRoiSummary(target, calibration, emptyText, metaLines) {
  if (!target) return;
  target.replaceChildren();
  if (!calibration) {
    const empty = document.createElement('p');
    empty.className = 'section-note muted';
    empty.textContent = emptyText;
    target.appendChild(empty);
    return;
  }
  const rows = [
    ['bed_roi', '床区'],
    ['person_roi', '主人物'],
    ['sofa_roi', '沙发'],
    ['other_person_roi', '其他人'],
  ];
  for (const [key, label] of rows) {
    const row = document.createElement('div');
    row.className = 'yolo-roi-row';
    const tag = document.createElement('span');
    tag.className = 'yolo-roi-tag';
    tag.textContent = label;
    const value = document.createElement('span');
    value.textContent = yoloRoiText(calibration[key]) || '未设置';
    row.appendChild(tag);
    row.appendChild(value);
    target.appendChild(row);
  }
  for (const line of metaLines || []) {
    const note = document.createElement('p');
    note.className = 'section-note muted';
    note.textContent = line;
    target.appendChild(note);
  }
}

function yoloSetTile(id, value, tone = '', sub = '') {
  const el = $(id);
  if (!el) return;
  el.textContent = value;
  el.classList.remove('ok', 'warn', 'error');
  if (tone) el.classList.add(tone);
  const subEl = $(`${id}-sub`);
  if (subEl) {
    subEl.textContent = sub || '';
    subEl.hidden = !sub;
  }
}

function yoloTimeMs(value) {
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
    return value > 1e11 ? value : value * 1000;
  }
  if (typeof value === 'string' && value.trim()) {
    const parsed = new Date(value);
    if (!Number.isNaN(parsed.getTime())) return parsed.getTime();
  }
  return null;
}

function yoloSetState(kind, text) {
  const dot = $('yolo-state-dot');
  dot.classList.remove('ok', 'warn', 'error');
  if (kind) dot.classList.add(kind);
  $('yolo-state-text').textContent = text;
}

function yoloSetCameraWarning(message) {
  const el = $('yolo-camera-warning');
  if (!el) return;
  el.textContent = message || '';
  el.hidden = !message;
}

function yoloRenderDraft() {
  yoloFillRoiSummary(
    $('yolo-draft-summary'),
    state.yoloDraft,
    '尚未绘制手动草稿；可直接在预览上拖动。',
    []
  );
}

function yoloFrameIdValid(value) {
  return (
    typeof value === 'string' &&
    /^lease:[0-9a-f]{24}:(?:[1-9][0-9]{0,8}|frame:[1-9][0-9]{0,11})$/.test(value.trim())
  );
}

function yoloLeaseFrameIdOnly(value) {
  return (
    typeof value === 'string' &&
    /^lease:[0-9a-f]{24}:[1-9][0-9]{0,8}$/.test(value.trim())
  );
}

function yoloManualLeaseReady() {
  return (
    state.yoloManualLease !== null &&
    state.yoloManualLease.state === 'active' &&
    yoloLeaseFrameIdOnly(state.yoloManualLease.frameId)
  );
}

function yoloUpdateControls() {
  const configured = state.yoloConfigured === true && state.yoloReachable === true;
  const enabled = configured && !state.yoloBusy;
  const pending = yoloPending();
  const hasPending = !!pending;
  const proposalId = yoloProposalId(pending);
  const leaseLive = yoloManualLeaseReady();
  const manualReady = enabled && leaseLive;
  for (const id of ['yolo-save-manual']) {
    const el = $(id);
    if (el) el.disabled = !manualReady;
  }
  for (const id of ['yolo-load-current', 'yolo-clear-roi', 'yolo-draw-target']) {
    const el = $(id);
    if (el) el.disabled = !enabled || !leaseLive;
  }
  const propose = $('yolo-propose-api');
  if (propose) propose.disabled = !enabled || hasPending;
  const auto = $('yolo-auto-toggle');
  if (auto) auto.disabled = !enabled;
  const pendingToggle = $('yolo-preview-pending');
  if (pendingToggle) {
    // Viewing the pending reference frame is optional; it must stay usable
    // while a confirm/reject/auto action is in flight (yoloBusy) so its
    // state can never be silently stuck off.
    pendingToggle.disabled = !hasPending || !proposalId || !configured;
  }
  // Confirm/reject act on the exact proposal_id held in state; the backend
  // compares it with the proposal it holds now and answers 409 on any change
  // (stale ID, new proposal, new service epoch), which reloads the status and
  // preview.  They must not require the reference-frame preview to be loaded
  // first: a 5 s preview poll or a slow decode used to keep them disabled and
  // swallow clicks, and the operator had to click twice.
  for (const id of ['yolo-confirm', 'yolo-reject']) {
    const el = $(id);
    if (el) el.disabled = !hasPending || !proposalId || !configured || state.yoloBusy;
  }
  const leaseToggle = $('yolo-preview-pending');
  if (leaseToggle && leaseLive && leaseToggle.checked) {
    // A manual drawing lease is a current preview; pending view is not the
    // leased frame and would invalidate the frozen drawing.
    leaseToggle.disabled = true;
  }
}

function yoloRenderStatus(data) {
  const previousPendingId = state.yoloPendingId;
  const previousVariant = state.yoloPreviewVariant;
  if (!yoloAcceptPending(data.pending_proposal)) {
    // Same proposal_id with different content: do not replace the pending
    // proposal the operator is reviewing (and possibly about to reject).
    yoloUpdateControls();
    return;
  }
  const acceptedPendingId = yoloProposalId(data.pending_proposal);
  if (acceptedPendingId !== state.yoloPendingId) state.yoloPendingSeq += 1;
  state.yoloStatus = data;
  state.yoloConfigured = data.configured !== false;
  state.yoloReachable = state.yoloConfigured;
  const pendingToggle = $('yolo-preview-pending');
  if (!state.yoloConfigured) {
    yoloSetState('', 'YOLO 服务未配置');
    for (const id of [
      'yolo-model', 'yolo-device', 'yolo-camera', 'yolo-last-frame',
      'yolo-stream-id', 'yolo-event-camera', 'yolo-web-camera',
      'yolo-caption', 'yolo-posting', 'yolo-auto-state',
    ]) {
      yoloSetTile(id, '—');
    }
    yoloSetCameraWarning('');
    yoloSetError('');
    yoloFillRoiSummary($('yolo-current-summary'), null, 'YOLO 服务尚未配置。', []);
    $('yolo-current-version').textContent = '';
    $('yolo-pending-box').hidden = true;
    const pendingSummary = $('yolo-pending-summary');
    if (pendingSummary) pendingSummary.replaceChildren();
    $('yolo-pending-meta').textContent = '';
    if (pendingToggle) pendingToggle.checked = false;
    state.yoloPendingId = null;
    state.yoloPreviewVariant = 'current';
    $('yolo-auto-toggle').checked = false;
    yoloSyncDraft(false);
    yoloRenderDraft();
    yoloUpdateControls();
    yoloShowPreviewMessage('YOLO 服务未配置，未请求摄像头预览。');
    yoloRenderOverlay();
    return;
  }

  if (data.running === false) {
    yoloSetState('error', 'YOLO 进程未运行');
  } else if (data.camera_connected === false) {
    yoloSetState('warn', 'YOLO 运行中，但相机未连接');
  } else {
    yoloSetState('ok', 'YOLO 运行中');
  }
  yoloSetError(data.last_error ? `YOLO 最近错误：${data.last_error}` : '');

  const model = data.model ? String(data.model) : '—';
  yoloSetTile(
    'yolo-model',
    model,
    data.device_degraded ? 'warn' : '',
    data.pose_model ? `pose: ${data.pose_model}` : ''
  );
  const deviceNote = [
    data.device_degraded ? '已降级' : '',
    data.device_note ? String(data.device_note) : '',
  ].filter(Boolean).join(' · ');
  yoloSetTile(
    'yolo-device',
    data.device ? String(data.device) : '—',
    data.device_degraded ? 'warn' : '',
    deviceNote
  );
  yoloSetTile(
    'yolo-camera',
    statusCameraText(data.camera_connected),
    data.camera_connected === true ? 'ok' : 'error',
    data.camera_shifted ? '检测到相机位移' : ''
  );
  const frameMs = yoloTimeMs(data.last_frame_at);
  const frameAge = numberOrNull(data.last_frame_age_seconds);
  const latestFrameId = typeof data.latest_frame_id === 'string' ? data.latest_frame_id : null;
  const frameSubParts = [];
  if (frameMs !== null) frameSubParts.push(formatFull(frameMs));
  if (latestFrameId) frameSubParts.push(`frame ${latestFrameId}`);
  if (frameAge !== null) frameSubParts.push(`${frameAge.toFixed(1)} 秒前`);
  yoloSetTile(
    'yolo-last-frame',
    frameMs === null ? '—' : formatRelative(frameMs),
    '',
    frameSubParts.join(' · ')
  );
  const streamId = data.stream_id ? String(data.stream_id) : '';
  yoloSetTile('yolo-stream-id', streamId || '—');
  const eventCameraId = data.event_camera_id ? String(data.event_camera_id) : '';
  const webCameraId = data.web_camera_id ? String(data.web_camera_id) : '';
  const cameraMismatch =
    data.camera_id_mismatch === true ||
    (eventCameraId !== '' && webCameraId !== '' && eventCameraId !== webCameraId);
  yoloSetTile(
    'yolo-event-camera',
    eventCameraId || '—',
    cameraMismatch ? 'error' : eventCameraId ? 'ok' : ''
  );
  yoloSetTile('yolo-web-camera', webCameraId || '—');
  yoloSetCameraWarning(
    cameraMismatch
      ? `事件摄像头 ID 不一致：YOLO event_camera_id=${eventCameraId}，本 NAS CAMERA_ID=${webCameraId}。请在部署时对齐（不要重命名既有录像目录）；本页面不会静默映射或改写事件 camera_id。`
      : ''
  );
  yoloSetTile(
    'yolo-caption',
    statusBoolText(data.caption_configured, '已配置', '未配置'),
    data.caption_configured === true ? 'ok' : 'warn',
    ''
  );
  yoloSetTile(
    'yolo-posting',
    statusBoolText(data.nas_event_posting, '开启', '关闭'),
    data.nas_event_posting === true ? 'ok' : 'warn',
    ''
  );
  yoloSetTile(
    'yolo-auto-state',
    statusBoolText(data.auto_recalibrate, '已开启', '已关闭'),
    data.auto_recalibrate === true ? 'ok' : '',
    ''
  );

  const current = yoloCurrent();
  const pending = yoloPending();
  const proposalId = yoloProposalId(pending);
  $('yolo-current-version').textContent = current && numberOrNull(current.version) !== null
    ? `v${Math.trunc(Number(current.version))}`
    : '';
  yoloFillRoiSummary(
    $('yolo-current-summary'),
    current,
    '尚无当前标定。请使用 API 建议或手动标定。',
    yoloCalibrationMeta(current)
  );
  const pendingBox = $('yolo-pending-box');
  pendingBox.hidden = !pending;
  if (pending) {
    yoloFillRoiSummary(
      $('yolo-pending-summary'),
      pending,
      '',
      yoloCalibrationMeta(pending)
    );
    $('yolo-pending-meta').textContent = proposalId
      ? `提案 ID ${proposalId} · 可直接确认或拒绝。勾选“查看 pending 提案”会加载该提案参考帧供对照（确认/拒绝不再要求先加载参考帧；提案已变化时服务端会拒绝并返回 409）。`
      : '服务未提供 proposal_id，无法确认或预览该提案；请刷新后重新查看。';
  } else {
    $('yolo-pending-summary').replaceChildren();
    $('yolo-pending-meta').textContent = '';
    if (pendingToggle) pendingToggle.checked = false;
    state.yoloPreviewVariant = 'current';
  }
  if (pending && !proposalId) {
    if (pendingToggle) pendingToggle.checked = false;
    state.yoloPreviewVariant = 'current';
  }
  if (pendingToggle && !pending) pendingToggle.checked = false;

  $('yolo-auto-toggle').checked = data.auto_recalibrate === true;
  if (data.camera_connected === false) {
    yoloExpireLease('相机断流，已冻结的标定帧过期，请重新抓取。');
  }
  yoloSyncDraft(false);
  yoloRenderDraft();
  yoloUpdateControls();
  yoloRenderOverlay();
  const pendingChanged = proposalId !== previousPendingId;
  state.yoloPendingId = proposalId;
  if (
    state.yoloLoadedPendingId !== null &&
    state.yoloLoadedPendingId !== proposalId
  ) {
    // The loaded reference image belongs to an earlier proposal; it must not
    // authorize confirming the new one.
    state.yoloLoadedPendingId = null;
    yoloUpdateControls();
  }
  if (
    state.yoloManualLease !== null &&
    state.yoloManualLease.state === 'active' &&
    state.yoloPreviewVariant === 'current'
  ) {
    if (state.yoloPreviewFrameId !== state.yoloManualLease.frameId) {
      state.yoloPreviewFrameId = state.yoloManualLease.frameId;
    }
  }
  if (
    state.yoloManualLease !== null &&
    (state.yoloManualLease.state === 'active' ||
      state.yoloManualLease.state === 'loading') &&
    data.camera_connected === false
  ) {
    yoloExpireLease('相机断流，已冻结的标定帧已不可用；请重新抓取。');
  }
  if (
    state.yoloManualLease !== null &&
    (state.yoloManualLease.state === 'active' ||
      state.yoloManualLease.state === 'loading')
  ) {
    const leaseEpoch = state.yoloManualLease.epoch;
    const statusEpoch = data.lease_epoch != null ? String(data.lease_epoch) : null;
    const leaseInstance = state.yoloManualLease.instanceId;
    const statusInstance = data.service_instance_id != null
      ? String(data.service_instance_id)
      : null;
    if (
      (leaseEpoch !== null && statusEpoch !== null && leaseEpoch !== statusEpoch) ||
      (leaseInstance !== null && statusInstance !== null && leaseInstance !== statusInstance)
    ) {
      // YOLO service restarted with a new random epoch: all old lease IDs are
      // invalid even if their sequence number looks familiar.
      yoloExpireLease('YOLO 服务实例已重启/换代，旧标定帧租约失效；请重新抓取。');
      yoloSetManualError('YOLO 服务实例已重启/换代，请重新抓取标定帧。');
    }
  }
  if (
    state.yoloManualLease !== null &&
    state.yoloManualLease.state === 'active' &&
    data.stream_generation != null &&
    state.yoloManualLease.streamGeneration != null &&
    Number(data.stream_generation) !== Number(state.yoloManualLease.streamGeneration)
  ) {
    yoloExpireLease('相机断流/重连已推进采集世代，标定帧过期；请重新抓取。');
  }
  if (
    state.yoloManualLease !== null &&
    state.yoloManualLease.state === 'loading' &&
    data.stream_generation != null &&
    state.yoloManualLease.streamGeneration != null &&
    Number(data.stream_generation) !== Number(state.yoloManualLease.streamGeneration)
  ) {
    yoloExpireLease('相机断流/重连已推进采集世代，标定帧过期；请重新抓取。');
  }
  // The YOLO service owns lease IDs and freshness; its capture frame-ID
  // counter (or ordinary preview ID) advancing is expected while drawing and
  // does not expire a valid per-process-epoch lease.  A stale/rejected lease
  // is reported by 409/410 on save and then requires a fresh grab.
  const forcedCurrent = pending && !proposalId && previousVariant === 'pending';
  const removedPendingPreview = !pending && previousVariant === 'pending';
  const changedPendingPreview = previousVariant === 'pending' && previousPendingId !== proposalId;
  if (
    state.activeTab === 'yolo' &&
    state.yoloConfigured &&
    (removedPendingPreview || forcedCurrent || changedPendingPreview)
  ) {
    // Only the proposal's own reference frame may back a pending view; a new
    // proposal ID (or an auto/current change that removed it) must not be
    // silently confirmed against the old picture.
    yoloReloadPreview(
      removedPendingPreview || forcedCurrent
        ? '载入当前预览…'
        : '载入提案参考帧…'
    );
  }
}

function statusCameraText(value) {
  if (value === true) return '已连接';
  if (value === false) return '未连接';
  return '—';
}

function statusBoolText(value, yes, no) {
  if (value === true) return yes;
  if (value === false) return no;
  return '—';
}

function yoloClearLeaseTimer() {
  if (state.yoloManualLeaseTimer !== null) {
    clearTimeout(state.yoloManualLeaseTimer);
    state.yoloManualLeaseTimer = null;
  }
}

function yoloUpdateLeaseStatus(lease) {
  const note = $('yolo-lease-status');
  if (!note) return;
  if (!lease) {
    note.textContent = '尚未抓取标定帧。点击“抓取当前帧”后在冻结画面上画框并保存。';
    return;
  }
  if (lease.state === 'loading') {
    note.textContent = `正在加载标定帧 #${lease.frameId}，画面成功解码前不能画框；请稍候。`;
  } else if (lease.state === 'active') {
    note.textContent = `已冻结画框帧 #${lease.frameId}，预览轮询已暂停；租约有效至 ${formatClock(lease.expiresAt)}（剩余 ${Math.max(0, Math.round((lease.expiresAt - Date.now()) / 1000))} 秒），过期后需重新抓取。`;
  } else if (lease.state === 'used') {
    note.textContent = `标定帧 #${lease.frameId} 已用于保存并应用。`;
  } else if (lease.state === 'failed') {
    note.textContent = `标定帧 #${lease.frameId} 图像解码/加载失败：请点击“重新抓取”后再画框/保存。`;
  } else {
    note.textContent = `标定帧 #${lease.frameId} 已过期或不可用：请点击“重新抓取”后再画框/保存，不会使用更新的帧。`;
  }
}

function yoloExpireLease(message) {
  if (!state.yoloManualLease) return;
  if (state.yoloManualLease.state === 'active' || state.yoloManualLease.state === 'loading') {
    state.yoloManualLease.state = 'expired';
  }
  yoloClearLeaseTimer();
  state.yoloDraw = null;
  state.yoloPreviewAvailable = false;
  yoloUpdateLeaseStatus(state.yoloManualLease);
  yoloUpdateControls();
  if (message) yoloSetManualError(message);
}

function yoloCancelManualLease() {
  // Cancelling must complete synchronously in the UI.  Preview restoration is
  // deliberately started as a separate, pre-empting request: the button used
  // to appear frozen when an older JPEG request was still in flight and the
  // 5 s poll silently returned on yoloPreviewLoading.
  if (state.yoloManualLease) {
    yoloExpireLease('已取消当前标定帧租约；请重新抓取。');
  }
  if (state.yoloPreviewVariant === 'pending') {
    yoloReloadPreview('载入当前预览…');
  } else if (state.activeTab === 'yolo') {
    refreshYoloPreview({ force: true });
  }
}

function yoloLeaseTimer(lease) {
  yoloClearLeaseTimer();
  const delay = Math.max(0, lease.expiresAt - Date.now());
  state.yoloManualLeaseTimer = setTimeout(() => {
    if (
      state.yoloManualLease === lease &&
      (lease.state === 'active' || lease.state === 'loading')
    ) {
      yoloExpireLease('标定帧租约已过期；请点击“重新抓取”后再画框，不会使用更新的帧。');
    }
  }, delay + 50);
}

function yoloGrantLease(frameId, responseHeaders) {
  yoloClearLeaseTimer();
  const ttlHeader = (responseHeaders.get('x-yolo-frame-lease-ttl') || '').trim();
  const ttlSeconds = Number(ttlHeader);
  let ttl = Number.isFinite(ttlSeconds) && ttlSeconds > 0
    ? Math.min(3600, ttlSeconds)
    : YOLO_FRAME_LEASE_SECONDS;
  const lease = {
    frameId: String(frameId),
    // Do not allow drawing until the img element has actually loaded the
    // leased JPEG.  Images can decode slowly, leaving the previous picture on
    // screen while the DOM/state already claims the new frame.
    state: 'loading',
    startedAt: Date.now(),
    expiresAt: Date.now() + ttl * 1000,
    epoch: state.yoloStatus && state.yoloStatus.lease_epoch != null
      ? String(state.yoloStatus.lease_epoch)
      : null,
    instanceId: state.yoloStatus && state.yoloStatus.service_instance_id != null
      ? String(state.yoloStatus.service_instance_id)
      : null,
    streamGeneration: state.yoloStatus && state.yoloStatus.stream_generation != null
      ? Number(state.yoloStatus.stream_generation)
      : null,
  };
  state.yoloManualLease = lease;
  state.yoloPreviewFrameId = lease.frameId;
  state.yoloPreviewNextFrameId = null;
  state.yoloPreviewAvailable = false;
  state.yoloDraft = yoloDraftFrom(yoloCurrent());
  state.yoloDraftDirty = false;
  state.yoloPreviewVariant = 'current';
  const pendingToggle = $('yolo-preview-pending');
  if (pendingToggle) pendingToggle.checked = false;
  const empty = $('yolo-preview-empty');
  if (empty) {
    empty.textContent = '正在加载冻结帧…';
    empty.hidden = false;
  }
  yoloSetManualError('');
  yoloUpdateLeaseStatus(lease);
  yoloLeaseTimer(lease);
  yoloRenderDraft();
  yoloRenderOverlay();
  yoloUpdateControls();
}

async function yoloStartManualLease() {
  if (!state.yoloConfigured || !state.yoloReachable) return;
  if (state.yoloBusy) {
    // Never swallow a click silently: say why nothing happened.
    yoloSetManualError('上一项 YOLO 操作仍在处理，请稍候再抓取当前帧。');
    return;
  }
  state.yoloBusy = true;
  state.yoloPreviewVariant = 'current';
  const pendingToggle = $('yolo-preview-pending');
  if (pendingToggle) pendingToggle.checked = false;
  yoloUpdateControls();
  yoloSetManualError('');
  yoloSetError('');
  state.yoloPreviewRequestId += 1;
  state.yoloPreviewLoading = false;
  try {
    const response = await authFetch('/api/yolo/preview/lease', {
      method: 'POST',
      cache: 'no-store',
    });
    if (response.status === 401) {
      redirectToLogin();
      throw new Error('登录已失效，请重新登录');
    }
    if (response.status !== 200) {
      const detail = await yoloReadErrorResponse(response);
      throw new Error(detail);
    }
    const type = (response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
    if (type !== 'image/jpeg') throw new Error('抓取帧返回了非 JPEG 内容');
    if (response.headers.get('x-yolo-frame-lease') !== '1') {
      throw new Error('YOLO 服务未创建帧租约');
    }
    const frameHeader = (response.headers.get('x-yolo-frame-id') || '').trim();
    if (!yoloLeaseFrameIdOnly(frameHeader)) {
      throw new Error('抓取帧缺少有效的 X-Yolo-Frame-Id');
    }
    state.yoloPreviewNextFrameId = null;
    state.yoloPreviewNextStale = false;
    const previewRequestId = state.yoloPreviewRequestId;
    const blob = await response.blob();
    if (previewRequestId !== state.yoloPreviewRequestId) return;
    const nextUrl = URL.createObjectURL(blob);
    const previousUrl = state.yoloPreviewUrl;
    state.yoloPreviewUrl = nextUrl;
    const image = $('yolo-preview');
    image.dataset.loadToken = String(previewRequestId);
    image.dataset.loadFrameId = frameHeader;
    // Create a loading lease before src; only the img 'load' event (matched
    // by request token + frame identity) may activate drawing.
    yoloGrantLease(frameHeader, response.headers);
    image.src = nextUrl;
    if (previousUrl) URL.revokeObjectURL(previousUrl);
  } catch (err) {
    yoloExpireLease('');
    state.yoloPreviewAvailable = false;
    yoloRenderOverlay();
    yoloSetManualError(`抓取标定帧失败：${err.message}`);
    yoloUpdateLeaseStatus(state.yoloManualLease);
    yoloShowPreviewMessage('尚未抓取可用于画框的标定帧');
  } finally {
    state.yoloBusy = false;
    yoloUpdateControls();
  }
}

function yoloShowPreviewMessage(message) {
  state.yoloPreviewAvailable = false;
  state.yoloPreviewFrameId = null;
  state.yoloPreviewNextFrameId = null;
  const el = $('yolo-preview-empty');
  if (el) {
    el.textContent = message;
    el.hidden = false;
  }
  yoloRenderOverlay();
  yoloUpdateControls();
}

function yoloReloadPreview(message = '正在载入预览…') {
  if (!state.yoloConfigured || !state.yoloReachable) return;
  // Invalidate any in-flight image and clear the displayed-frame binding
  // until the new variant/proposal frame has fully loaded.
  state.yoloPreviewAvailable = false;
  state.yoloPreviewFrameId = null;
  state.yoloPreviewNextFrameId = null;
  state.yoloLoadedPendingId = null;
  state.yoloPendingPreviewLoading = null;
  state.yoloPreviewRequestId += 1;
  state.yoloPreviewLoading = false;
  const empty = $('yolo-preview-empty');
  if (empty) {
    empty.textContent = message;
    empty.hidden = false;
  }
  yoloRenderOverlay();
  yoloUpdateControls();
  refreshYoloPreview();
}

function yoloSyncCanvas() {
  const canvas = $('yolo-roi-canvas');
  if (!canvas) return null;
  const image = $('yolo-preview');
  // Match the rendered image, not the wrapper's min-height box, so normalized
  // ROI coordinates stay aligned even on very narrow screens.
  const width = Math.max(1, Math.round((image && image.clientWidth) || canvas.clientWidth));
  const height = Math.max(1, Math.round((image && image.clientHeight) || canvas.clientHeight));
  canvas.style.width = `${width}px`;
  canvas.style.height = `${height}px`;
  canvas.style.left = '0px';
  canvas.style.top = '0px';
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  return canvas;
}

function yoloDrawBox(ctx, roiValue, color, label, dashed, width, height) {
  const roi = yoloRoiCopy(roiValue);
  if (!roi) return;
  const x = roi[0] * width;
  const y = roi[1] * height;
  const boxWidth = (roi[2] - roi[0]) * width;
  const boxHeight = (roi[3] - roi[1]) * height;
  ctx.save();
  ctx.strokeStyle = color;
  ctx.lineWidth = 2;
  ctx.setLineDash(dashed ? [7, 5] : []);
  ctx.strokeRect(x, y, boxWidth, boxHeight);
  ctx.setLineDash([]);
  ctx.font = '11px "Segoe UI", "PingFang SC", system-ui, sans-serif';
  const textWidth = ctx.measureText(label).width;
  ctx.fillStyle = 'rgba(6, 12, 18, 0.82)';
  ctx.fillRect(x, Math.max(0, y - 17), textWidth + 8, 16);
  ctx.fillStyle = color;
  ctx.fillText(label, x + 4, Math.max(12, y - 5));
  ctx.restore();
}

function yoloRenderOverlay() {
  const canvas = yoloSyncCanvas();
  if (!canvas) return;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  if (!state.yoloPreviewAvailable) return;
  const width = canvas.width;
  const height = canvas.height;
  const pending = yoloPending();
  const current = yoloCurrent();
  if (state.yoloPreviewVariant === 'pending') {
    // The preview image overlays the pending ROI; show current for comparison.
    yoloDrawBox(ctx, current && current.bed_roi, '#51d6c1', '当前·床区', true, width, height);
    yoloDrawBox(ctx, current && current.person_roi, '#51d6c1', '当前·主人物', true, width, height);
    if (current && current.sofa_roi) {
      yoloDrawBox(ctx, current.sofa_roi, '#51d6c1', '当前·沙发', true, width, height);
    }
    if (current && current.other_person_roi) {
      yoloDrawBox(ctx, current.other_person_roi, '#51d6c1', '当前·其他人', true, width, height);
    }
  } else if (pending) {
    yoloDrawBox(ctx, pending.bed_roi, '#f0b35b', 'pending·床区', true, width, height);
    yoloDrawBox(ctx, pending.person_roi, '#f0b35b', 'pending·主人物', true, width, height);
    if (pending.sofa_roi) {
      yoloDrawBox(ctx, pending.sofa_roi, '#f0b35b', 'pending·沙发', true, width, height);
    }
    if (pending.other_person_roi) {
      yoloDrawBox(ctx, pending.other_person_roi, '#f0b35b', 'pending·其他人', true, width, height);
    }
  }
  const draft = state.yoloDraft || {};
  yoloDrawBox(ctx, draft.bed_roi, '#9fe870', '草稿·床区', false, width, height);
  yoloDrawBox(ctx, draft.person_roi, '#9fe870', '草稿·主人物', false, width, height);
  yoloDrawBox(ctx, draft.sofa_roi, '#9fe870', '草稿·沙发', false, width, height);
  yoloDrawBox(ctx, draft.other_person_roi, '#9fe870', '草稿·其他人', false, width, height);
  if (state.yoloDraw) {
    const rect = yoloBoxFromPoints(state.yoloDraw.anchor, state.yoloDraw.current);
    const labels = {
      bed_roi: '绘制床区',
      person_roi: '绘制主人物',
      sofa_roi: '绘制沙发',
      other_person_roi: '绘制其他人',
    };
    yoloDrawBox(ctx, rect, '#d7ffb0', labels[state.yoloDraw.target] || '绘制', false, width, height);
  }
}

function yoloPointerPoint(event) {
  const canvas = $('yolo-roi-canvas');
  if (!canvas) return null;
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return null;
  return {
    x: Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width)),
    y: Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height)),
  };
}

function yoloBoxFromPoints(start, end) {
  return [
    Math.min(start.x, end.x),
    Math.min(start.y, end.y),
    Math.max(start.x, end.x),
    Math.max(start.y, end.y),
  ];
}

function yoloPointerDown(event) {
  if (!state.yoloConfigured || !state.yoloReachable || !state.yoloPreviewAvailable) return;
  const lease = state.yoloManualLease;
  if (!lease || lease.state !== 'active' || state.yoloPreviewVariant !== 'current') {
    yoloSetManualError('请先点击“抓取当前帧”，等冻结画面加载完成后再画框；只能在实际抓取的当前帧上画框，pending 参考帧不能用于手动标定。');
    return;
  }
  if (state.yoloBusy) return;
  if (event.pointerType === 'mouse' && event.button !== 0) return;
  const point = yoloPointerPoint(event);
  if (!point) return;
  if (!state.yoloDraft) state.yoloDraft = yoloDraftFrom(yoloCurrent());
  state.yoloDraw = {
    pointerId: event.pointerId,
    target: $('yolo-draw-target').value,
    anchor: point,
    current: point,
  };
  try {
    $('yolo-roi-canvas').setPointerCapture(event.pointerId);
  } catch {
    // Pointer capture is best-effort; dragging still works while over the canvas.
  }
  event.preventDefault();
  yoloRenderOverlay();
}

function yoloPointerMove(event) {
  if (!state.yoloDraw || state.yoloDraw.pointerId !== event.pointerId) return;
  const point = yoloPointerPoint(event);
  if (!point) return;
  state.yoloDraw.current = point;
  event.preventDefault();
  yoloRenderOverlay();
}

function yoloPointerUp(event) {
  if (!state.yoloDraw || state.yoloDraw.pointerId !== event.pointerId) return;
  const draw = state.yoloDraw;
  state.yoloDraw = null;
  const point = yoloPointerPoint(event) || draw.current;
  const rect = yoloBoxFromPoints(draw.anchor, point);
  if (rect[2] - rect[0] < 0.01 || rect[3] - rect[1] < 0.01) {
    yoloSetManualError('框太小，请重新拖动绘制。');
    yoloRenderOverlay();
    return;
  }
  if (!state.yoloDraft) state.yoloDraft = yoloDraftFrom(yoloCurrent());
  state.yoloDraft[draw.target] = rect;
  state.yoloDraftDirty = true;
  yoloSetManualError('');
  yoloRenderDraft();
  yoloRenderOverlay();
}

function yoloPointerCancel(event) {
  if (!state.yoloDraw || state.yoloDraw.pointerId !== event.pointerId) return;
  state.yoloDraw = null;
  yoloRenderOverlay();
}

function yoloLoadCurrentDraft() {
  state.yoloDraft = yoloDraftFrom(yoloCurrent());
  state.yoloDraftDirty = false;
  yoloSetManualError('');
  yoloRenderDraft();
  yoloRenderOverlay();
}

function yoloClearSelectedRoi() {
  const target = $('yolo-draw-target').value;
  if (!['bed_roi', 'person_roi', 'sofa_roi', 'other_person_roi'].includes(target)) return;
  if (!state.yoloDraft) state.yoloDraft = yoloDraftFrom(yoloCurrent());
  state.yoloDraft[target] = null;
  state.yoloDraftDirty = true;
  yoloSetManualError('');
  yoloRenderDraft();
  yoloRenderOverlay();
}

function yoloPreviewLoaded() {
  const image = $('yolo-preview');
  if (Number(image.dataset.loadToken || 0) !== state.yoloPreviewRequestId) return;
  state.yoloPreviewAvailable = true;
  const manualLease = state.yoloManualLease;
  if (manualLease && state.yoloPreviewVariant === 'current') {
    if (
      manualLease.state === 'loading' &&
      image.dataset.loadFrameId === manualLease.frameId
    ) {
      manualLease.state = 'active';
      state.yoloPreviewFrameId = manualLease.frameId;
      yoloUpdateLeaseStatus(manualLease);
      const empty = $('yolo-preview-empty');
      if (empty) empty.hidden = true;
      showToast(`标定帧 #${manualLease.frameId} 已加载，可以开始画框`);
    } else if (manualLease.state === 'active') {
      state.yoloPreviewFrameId = manualLease.frameId;
    }
    state.yoloPreviewNextFrameId = null;
  } else {
    state.yoloPreviewFrameId = state.yoloPreviewNextFrameId;
    state.yoloPreviewNextFrameId = null;
  }
  if (state.yoloPreviewVariant === 'pending' && state.yoloPendingPreviewLoading) {
    if (state.yoloPendingPreviewLoading === yoloProposalId(yoloPending())) {
      state.yoloLoadedPendingId = state.yoloPendingPreviewLoading;
    }
    state.yoloPendingPreviewLoading = null;
  } else if (state.yoloPreviewVariant !== 'pending') {
    state.yoloLoadedPendingId = null;
    state.yoloPendingPreviewLoading = null;
  }
  if (state.yoloPreviewNextStale && state.yoloPreviewVariant === 'current') {
    yoloExpireLease('相机帧已陈旧或断流；该预览不能用于手动标定，请重新抓取。');
    yoloSetManualError('相机帧已陈旧或断流；请等待新帧后重新抓取。');
  }
  // If the lease was invalidated while the JPEG was still decoding, do not
  // let the late load event re-enable drawing on an expired frame.
  if (manualLease && (manualLease.state === 'failed' || manualLease.state === 'expired')) {
    state.yoloPreviewAvailable = false;
  }
  const empty = $('yolo-preview-empty');
  if (empty) empty.hidden = true;
  yoloRenderOverlay();
  yoloUpdateControls();
}

function yoloPreviewFailed() {
  const image = $('yolo-preview');
  if (Number(image.dataset.loadToken || 0) !== state.yoloPreviewRequestId) return;
  const manualLease = state.yoloManualLease;
  if (
    manualLease &&
    (manualLease.state === 'loading' || manualLease.state === 'active') &&
    state.yoloPreviewVariant === 'current'
  ) {
    manualLease.state = 'failed';
    yoloClearLeaseTimer();
    state.yoloDraw = null;
    state.yoloPreviewAvailable = false;
    yoloUpdateLeaseStatus(manualLease);
    yoloUpdateControls();
    yoloShowPreviewMessage('标定帧图像加载失败，请重新抓取。');
    yoloSetManualError('标定帧图像解码/加载失败；请点击“重新抓取”后再画框/保存。');
    return;
  }
  yoloShowPreviewMessage('预览加载失败，请检查 YOLO 服务与 camera2 状态。');
}

async function yoloReadErrorResponse(response) {
  let text = '';
  try {
    text = await response.text();
  } catch {
    text = '';
  }
  if (text) {
    try {
      const data = JSON.parse(text);
      if (data && data.detail) {
        return typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
      }
    } catch {
      // Non-JSON error body: fall back to the status line below.
    }
  }
  return `HTTP ${response.status}`;
}

function yoloLeaseInFlight() {
  return (
    state.yoloManualLease !== null &&
    (state.yoloManualLease.state === 'loading' ||
      state.yoloManualLease.state === 'active')
  );
}

async function refreshYoloPreview(options = {}) {
  if (!state.yoloConfigured || !state.yoloReachable) return;
  if (yoloLeaseInFlight()) {
    // Polling must never replace a frozen frame while it is loading or while
    // the operator is drawing on it.
    return;
  }
  if (state.yoloPreviewLoading && !options.force) return;
  state.yoloPreviewLoading = true;
  const requestId = ++state.yoloPreviewRequestId;
  const loadingMessage = options.force ? '正在恢复实时预览…' : null;
  if (loadingMessage) yoloShowPreviewMessage(loadingMessage);
  const variant = state.yoloPreviewVariant;
  const pendingProposalId = variant === 'pending' ? yoloProposalId(yoloPending()) : null;
  const pendingSeq = variant === 'pending' ? yoloPendingSeqValue() : null;
  if (variant === 'pending') state.yoloPendingPreviewLoading = pendingProposalId;
  const params = new URLSearchParams();
  params.set('variant', variant);
  if (pendingProposalId) params.set('proposal_id', pendingProposalId);
  params.set('t', String(Date.now()));
  try {
    const response = await authFetch(`/api/yolo/preview?${params.toString()}`, {
      cache: 'no-store',
    });
    if (requestId !== state.yoloPreviewRequestId) return;
    if (yoloLeaseInFlight()) return;
    if (!response.ok || response.status !== 200) {
      const detail = await yoloReadErrorResponse(response);
      if (response.status === 409) {
        // The proposal changed, disappeared, or its reference frame is stale:
        // refresh the pending list instead of letting the user confirm an old
        // picture.
        if (variant === 'pending') {
          state.yoloLoadedPendingId = null;
          yoloUpdateControls();
        }
        loadYoloStatus(true);
      }
      throw new Error(detail);
    }
    const type = (response.headers.get('content-type') || '').split(';')[0].trim().toLowerCase();
    if (type !== 'image/jpeg') throw new Error('预览返回了非 JPEG 内容');
    const frameHeader = (response.headers.get('x-yolo-frame-id') || '').trim();
    state.yoloPreviewNextSignature = [
      variant,
      frameHeader,
      response.headers.get('x-yolo-calibration-version') || '',
      response.headers.get('x-yolo-frame-stale') || '',
      response.headers.get('x-yolo-preview-variant') || '',
      response.headers.get('etag') || '',
    ].join('|');
    state.yoloPreviewNextFrameId =
      variant === 'current' && yoloFrameIdValid(frameHeader) ? frameHeader : null;
    state.yoloPreviewNextStale =
      variant === 'current' && response.headers.get('x-yolo-frame-stale') === '1';
    // Keep the last decoded image for ordinary current previews when only a
    // timer tick changed.  The id/cache headers make the decision stable and
    // avoid downloading + decoding the identical JPEG every five seconds.
    if (
      variant === 'current' &&
      !state.yoloPreviewNextStale &&
      state.yoloPreviewSignature &&
      state.yoloPreviewSignature === state.yoloPreviewNextSignature &&
      state.yoloPreviewUrl
    ) {
      state.yoloPreviewLoading = false;
      return;
    }
    const blob = await response.blob();
    if (requestId !== state.yoloPreviewRequestId) return;
    if (yoloLeaseInFlight()) return;
    if (variant === 'pending') {
      // A pending preview belongs to the proposal that was current when the
      // request started; drop it if the proposal changed while the JPEG was
      // downloading (avoids a wrong "loaded" binding and stale picture).
      if (state.yoloPreviewVariant !== 'pending') return;
      if (pendingSeq !== yoloPendingSeqValue()) {
        state.yoloPendingPreviewLoading = null;
        return;
      }
    }
    const nextUrl = URL.createObjectURL(blob);
    const previousUrl = state.yoloPreviewUrl;
    state.yoloPreviewUrl = nextUrl;
    if (variant === 'current') {
      state.yoloPreviewSignature = state.yoloPreviewNextSignature;
    } else {
      state.yoloPreviewSignature = null;
    }
    const image = $('yolo-preview');
    image.dataset.loadToken = String(requestId);
    image.src = nextUrl;
    if (previousUrl) URL.revokeObjectURL(previousUrl);
  } catch (err) {
    if (requestId !== state.yoloPreviewRequestId) return;
    yoloShowPreviewMessage(`预览不可用：${err.message}`);
  } finally {
    if (requestId === state.yoloPreviewRequestId) state.yoloPreviewLoading = false;
  }
}

async function loadYoloStatus(quiet = false) {
  const requestId = ++state.yoloStatusRequestId;
  try {
    const data = await api('/api/yolo/status');
    if (requestId !== state.yoloStatusRequestId) return false;
    if (!data || typeof data !== 'object') throw new Error('YOLO 状态响应无效');
    yoloRenderStatus(data);
    return true;
  } catch (err) {
    if (requestId !== state.yoloStatusRequestId) return false;
    state.yoloReachable = false;
    yoloSetState('error', 'YOLO 服务不可达');
    const message = `YOLO 状态读取失败：${err.message}`;
    yoloSetError(message);
    yoloShowPreviewMessage('YOLO 预览不可用');
    yoloUpdateControls();
    if (!quiet) showToast(message, true);
    return false;
  }
}

function startYoloPolling() {
  if (state.yoloStatusTimer) return;
  state.yoloStatusTimer = setInterval(() => {
    if (state.activeTab === 'yolo' && !document.hidden) loadYoloStatus(true);
  }, YOLO_STATUS_POLL_MS);
  state.yoloPreviewTimer = setInterval(() => {
    if (state.activeTab === 'yolo' && !document.hidden) refreshYoloPreview();
  }, YOLO_PREVIEW_POLL_MS);
}

function stopYoloPolling() {
  clearInterval(state.yoloStatusTimer);
  clearInterval(state.yoloPreviewTimer);
  yoloClearLeaseTimer();
  state.yoloStatusTimer = null;
  state.yoloPreviewTimer = null;
  state.yoloStatusRequestId += 1;
  state.yoloPreviewRequestId += 1;
  state.yoloPreviewLoading = false;
  state.yoloPreviewFrameId = null;
  state.yoloPreviewNextFrameId = null;
  state.yoloPreviewNextStale = false;
  state.yoloLoadedPendingId = null;
  state.yoloPendingPreviewLoading = null;
  if (state.yoloPreviewUrl) {
    URL.revokeObjectURL(state.yoloPreviewUrl);
    state.yoloPreviewUrl = null;
  }
}

async function yoloAction(path, payload, errorPrefix, successMessage, afterSuccess, handleEvent) {
  state.yoloBusy = true;
  yoloUpdateControls();
  yoloSetManualError('');
  yoloSetError('');
  try {
    if (handleEvent) await handleEvent();
    const result = await api(path, {
      method: 'POST',
      body: JSON.stringify(payload || {}),
    });
    if (afterSuccess) afterSuccess(result);
    await loadYoloStatus(true);
    if (state.activeTab === 'yolo' && !yoloLeaseInFlight()) refreshYoloPreview();
    showToast(successMessage);
    return result;
  } catch (err) {
    let message = `${errorPrefix}：${err.message}`;
    if (err.status === 409 || err.status === 410) {
      // The proposal ID changed, disappeared, or the service generation moved:
      // reload before the operator retries instead of confirming a stale view.
      await loadYoloStatus(true);
      if (state.activeTab === 'yolo' && !yoloLeaseInFlight()) {
        yoloReloadPreview(
          state.yoloPreviewVariant === 'pending'
            ? '重新载入提案参考帧…'
            : '载入最新预览…'
        );
      }
      message = `${errorPrefix}：请求的状态已变化，请重新查看后再操作（${err.message}）`;
    }
    yoloSetError(message);
    showToast(message, true);
    return null;
  } finally {
    state.yoloBusy = false;
    yoloUpdateControls();
  }
}

async function yoloProposeApi() {
  const result = await yoloAction(
    '/api/yolo/calibration/api',
    {},
    'API 生成建议失败',
    'API 建议已生成待确认提案'
  );
  const pending = yoloPending();
  const proposalId = yoloProposalId(pending);
  if (result && pending && proposalId) {
    const toggle = $('yolo-preview-pending');
    if (toggle) toggle.checked = true;
    state.yoloPreviewVariant = 'pending';
    yoloReloadPreview('载入提案参考帧…');
  }
}

async function yoloSaveManual() {
  const lease = state.yoloManualLease;
  if (!lease || lease.state !== 'active') {
    yoloSetManualError('没有已加载且有效的标定帧租约；请点击“重新抓取”，等冻结画面加载完成后再画框/保存，不会使用更新后的帧。');
    return;
  }
  if (state.yoloPreviewVariant !== 'current') {
    yoloSetManualError('手动标定必须使用冻结的 current 预览帧；请取消 pending 预览后抓取当前帧。');
    return;
  }
  const draft = state.yoloDraft || yoloDraftFrom(yoloCurrent());
  const bed = yoloRoiCopy(draft.bed_roi);
  const person = yoloRoiCopy(draft.person_roi);
  const sofa = yoloRoiCopy(draft.sofa_roi);
  const other = yoloRoiCopy(draft.other_person_roi);
  if ((!bed && !sofa) || !person) {
    yoloSetManualError('请先绘制主人物，并至少绘制床区或沙发区之一；主人物区域至少有 10% 被床区/沙发区覆盖。');
    return;
  }
  const payload = {
    bed_roi: bed || null,
    person_roi: person,
    sofa_roi: sofa || null,
    other_person_roi: other || null,
    frame_id: String(lease.frameId),
  };
  const result = await yoloAction(
    '/api/yolo/calibration/manual',
    payload,
    '保存手动标定失败',
    '手动标定已保存并应用',
    (result) => {
      state.yoloDraftDirty = false;
      if (result && result.current) {
        state.yoloDraft = yoloDraftFrom(result.current);
      }
    }
  );
  if (result) {
    if (state.yoloManualLease === lease) {
      lease.state = 'used';
      yoloClearLeaseTimer();
      yoloUpdateLeaseStatus(lease);
      state.yoloPreviewAvailable = true;
      yoloUpdateControls();
    }
  }
}

async function yoloConfirmProposal() {
  const pending = yoloPending();
  const proposalId = yoloProposalId(pending);
  if (!pending || !proposalId) {
    yoloSetError('没有可确认的提案（缺少 proposal_id）；请刷新后重新查看。');
    loadYoloStatus(true);
    return;
  }
  if (state.yoloBusy) {
    yoloSetError('上一项 YOLO 操作仍在处理，请稍候再确认提案。');
    return;
  }
  await yoloAction(
    '/api/yolo/calibration/confirm',
    { proposal_id: proposalId },
    '确认提案失败',
    '已确认并应用提案',
    () => {
      state.yoloDraftDirty = false;
      state.yoloLoadedPendingId = null;
    },
    async () => {
      if (!(await yoloEnsurePendingProposal(proposalId))) {
        const error = new Error('pending 提案已变化，请重新查看后再确认');
        error.status = 409;
        throw error;
      }
    }
  );
}

async function yoloRejectProposal() {
  const pending = yoloPending();
  const proposalId = yoloProposalId(pending);
  if (!pending || !proposalId) {
    yoloSetError('没有可拒绝的提案（缺少 proposal_id）；请刷新后重新查看。');
    loadYoloStatus(true);
    return;
  }
  if (state.yoloBusy) {
    yoloSetError('上一项 YOLO 操作仍在处理，请稍候再拒绝提案。');
    return;
  }
  // Rejecting does not apply any calibration, so it does not wait for the
  // reference-frame preview to load (or for the operator to open the preview
  // at all).  It still targets the exact proposal_id being shown and the
  // backend answers 409 when the pending proposal changed.
  await yoloAction(
    '/api/yolo/calibration/reject',
    { proposal_id: proposalId },
    '拒绝提案失败',
    '已拒绝提案',
    () => {
      state.yoloLoadedPendingId = null;
    },
    async () => {
      if (!(await yoloEnsurePendingProposal(proposalId))) {
        const error = new Error('pending 提案已变化，请重新查看后再拒绝');
        error.status = 409;
        throw error;
      }
    }
  );
}

async function yoloToggleAuto() {
  const toggle = $('yolo-auto-toggle');
  const desired = toggle.checked === true;
  if (state.yoloBusy) {
    // Another YOLO action is in flight; restore the checkbox so it does not
    // show an unsent state, and tell the operator why.
    toggle.checked = !desired;
    yoloSetError('上一项 YOLO 操作仍在处理，请稍候再切换自动重标定。');
    return;
  }
  state.yoloBusy = true;
  yoloUpdateControls();
  yoloSetError('');
  try {
    await api('/api/yolo/auto-recalibrate', {
      method: 'POST',
      body: JSON.stringify({ enabled: desired }),
    });
    await loadYoloStatus(true);
    showToast(desired ? '已开启自动重标定（仅生成待确认提案）' : '已关闭自动重标定');
  } catch (err) {
    toggle.checked = !desired;
    if (err.status === 409) await loadYoloStatus(true);
    const message = `切换自动重标定失败：${err.message}`;
    yoloSetError(message);
    showToast(message, true);
  } finally {
    state.yoloBusy = false;
    yoloUpdateControls();
  }
}

// ---- event caption editor / recaption -----------------------------------

function showCaptionError(message) {
  const el = $('caption-error');
  if (!el) return;
  el.textContent = message || '';
  el.hidden = !message;
}

function showRecaptionError(message) {
  const el = $('recaption-error');
  if (!el) return;
  el.textContent = message || '';
  el.hidden = !message;
}

function updateCaptionDialogControls() {
  const event = state.captionEvent;
  const ready = !!(event && event.has_clip && event.clip_url && event.clip_status === 'ready');
  const busy = state.captionBusy || state.recaptionBusy;
  const save = $('caption-save');
  if (save) save.disabled = busy;
  const input = $('caption-input');
  if (input) input.disabled = state.captionBusy || state.recaptionBusy;
  for (const id of ['recaption-btn', 'recaption-start', 'recaption-end']) {
    const el = $(id);
    if (el) el.disabled = !ready || busy;
  }
}

function openCaptionDialog(event) {
  state.captionEvent = event;
  state.captionBusy = false;
  state.recaptionBusy = false;
  const range = eventWindow(event);
  $('caption-modal-time').textContent = formatRangePrecise(range.start, range.end);
  $('caption-input').value = event.caption || '';
  $('recaption-start').value = '';
  $('recaption-end').value = '';
  showCaptionError('');
  showRecaptionError('');
  $('recaption-note').hidden = true;
  $('recaption-note').textContent = '';
  const ready = !!(event.has_clip && event.clip_url && event.clip_status === 'ready');
  const duration = numberOrNull(event.clip_end_ms) !== null && numberOrNull(event.clip_start_ms) !== null
    ? Math.max(0, Number(event.clip_end_ms) - Number(event.clip_start_ms))
    : null;
  if (ready) {
    $('recaption-hint').textContent = duration
      ? `片段已就绪（约 ${formatDuration(duration)}）。可留空使用整个片段，或填写片段内起止秒数。`
      : '片段已就绪。可留空使用整个片段，或填写片段内起止秒数。';
  } else {
    $('recaption-hint').textContent = '事件片段尚未就绪；仍可手动编辑描述，片段就绪后才能重新转述。';
  }
  updateCaptionDialogControls();
  $('caption-dialog').showModal();
  $('caption-input').focus();
}

async function saveCaption(event) {
  event.preventDefault();
  const current = state.captionEvent;
  if (!current || state.captionBusy || state.recaptionBusy) return;
  const caption = $('caption-input').value;
  if (caption.length > CAPTION_MAX_CHARS) {
    showCaptionError(`事件描述不能超过 ${CAPTION_MAX_CHARS} 个字符。`);
    return;
  }
  showCaptionError('');
  state.captionBusy = true;
  updateCaptionDialogControls();
  try {
    const data = await api(`/api/events/${encodeURIComponent(current.id)}/caption`, {
      method: 'POST',
      body: JSON.stringify({ caption }),
    });
    const updated = data && data.event ? data.event : null;
    if (
      updated &&
      state.captionEvent &&
      state.captionEvent.id === current.id
    ) {
      state.captionEvent = updated;
      $('caption-input').value = updated.caption || '';
    }
    showToast('事件描述已保存');
    loadEvents(true);
  } catch (err) {
    const message = `保存事件描述失败：${err.message}`;
    if (state.captionEvent && state.captionEvent.id === current.id) {
      showCaptionError(message);
    } else {
      showToast(message, true);
    }
  } finally {
    state.captionBusy = false;
    updateCaptionDialogControls();
  }
}

async function recaptionEvent() {
  const current = state.captionEvent;
  if (!current || state.recaptionBusy || state.captionBusy) return;
  if (!(current.has_clip && current.clip_url && current.clip_status === 'ready')) {
    showRecaptionError('事件片段尚未就绪，无法重新转述。');
    return;
  }
  const startRaw = $('recaption-start').value.trim();
  const endRaw = $('recaption-end').value.trim();
  const payload = {};
  let startSeconds = null;
  let endSeconds = null;
  if (startRaw !== '') {
    startSeconds = Number(startRaw);
    if (!Number.isFinite(startSeconds) || startSeconds < 0) {
      showRecaptionError('开始秒数必须是非负数字。');
      return;
    }
    payload.start_ms = Math.round(startSeconds * 1000);
  }
  if (endRaw !== '') {
    endSeconds = Number(endRaw);
    if (!Number.isFinite(endSeconds) || endSeconds <= 0) {
      showRecaptionError('结束秒数必须是大于 0 的数字。');
      return;
    }
    payload.end_ms = Math.round(endSeconds * 1000);
  }
  if (startSeconds !== null && endSeconds !== null && endSeconds <= startSeconds) {
    showRecaptionError('结束秒数必须晚于开始秒数。');
    return;
  }
  showRecaptionError('');
  $('recaption-note').hidden = true;
  state.recaptionBusy = true;
  updateCaptionDialogControls();
  try {
    const data = await api(`/api/events/${encodeURIComponent(current.id)}/recaption`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
    const updated = data && data.event ? data.event : null;
    const sameEvent = !!(state.captionEvent && state.captionEvent.id === current.id);
    if (updated && sameEvent) {
      state.captionEvent = updated;
      $('caption-input').value = updated.caption || '';
    }
    const frames = numberOrNull(data && data.frames);
    if (sameEvent) {
      $('recaption-note').hidden = false;
      $('recaption-note').textContent = frames
        ? `重新转述完成（${Math.trunc(frames)} 帧），事件描述已更新。`
        : '重新转述完成，事件描述已更新。';
    }
    showToast('重新转述完成');
    loadEvents(true);
  } catch (err) {
    const message = `重新转述失败：${err.message}`;
    if (state.captionEvent && state.captionEvent.id === current.id) {
      showRecaptionError(message);
    } else {
      showToast(message, true);
    }
  } finally {
    state.recaptionBusy = false;
    updateCaptionDialogControls();
  }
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
  const target = name || 'playback';
  if (
    state.activeTab === 'yolo' &&
    target !== 'yolo' &&
    state.yoloManualLease &&
    (state.yoloManualLease.state === 'active' || state.yoloManualLease.state === 'loading')
  ) {
    yoloExpireLease('已离开 YOLO 页签，标定帧冻结已取消；返回后请重新抓取。');
  }
  state.activeTab = target;
  document.querySelectorAll('.tab').forEach((tab) => {
    tab.classList.toggle('active', tab.dataset.tab === target);
  });
  document.querySelectorAll('.tab-panel').forEach((panel) => {
    panel.hidden = panel.id !== `tab-${target}`;
  });
  if (target === 'events') {
    loadEvents();
  } else if (target === 'segments') {
    loadSegments();
  } else if (target === 'yolo') {
    loadYoloStatus().then((ok) => {
      if (ok && state.yoloConfigured) refreshYoloPreview();
    });
  } else if (target === 'users') {
    loadUsers();
  } else if (target === 'audit') {
    loadAuditLogs();
  }
  return target;
}

// Honour the server-rendered visible panel (and a #hash tab link) on first
// load so the initial `activeTab` never disagrees with the DOM: otherwise tab
// gating (e.g. YOLO status/preview refresh) silently skips the visible tab.
function applyInitialTab() {
  if (state.initialTabApplied) return;
  state.initialTabApplied = true;
  let initial = '';
  const hash = (window.location && window.location.hash) || '';
  if (hash.startsWith('#') && hash.length > 1) {
    initial = hash.slice(1);
  }
  if (!initial) {
    document.querySelectorAll('.tab-panel').forEach((panel) => {
      if (panel.hidden === false) initial = String(panel.id || '').replace(/^tab-/, '');
    });
  }
  const tab = document.querySelector(`.tab[data-tab="${initial}"]`);
  if (tab && initial && initial !== state.activeTab) switchTab(initial);
}

function resetSearchAndReload() {
  clearTimeout(state.searchTimer);
  state.eventsOffset = 0;
  loadEvents();
}

function init() {
  state.hlsSupported = !!(window.Hls && window.Hls.isSupported());
  state.nativeHls = !!$('video').canPlayType('application/vnd.apple.mpegurl');
  applyInitialTab();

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

  $('refresh-yolo').addEventListener('click', () => {
    loadYoloStatus().then((ok) => {
      if (ok && state.yoloConfigured) refreshYoloPreview();
    });
  });
  $('yolo-propose-api').addEventListener('click', yoloProposeApi);
  $('yolo-start-manual').addEventListener('click', yoloStartManualLease);
  $('yolo-save-manual').addEventListener('click', yoloSaveManual);
  $('yolo-confirm').addEventListener('click', yoloConfirmProposal);
  $('yolo-reject').addEventListener('click', yoloRejectProposal);
  $('yolo-load-current').addEventListener('click', yoloLoadCurrentDraft);
  $('yolo-clear-roi').addEventListener('click', yoloClearSelectedRoi);
  $('yolo-cancel-lease').addEventListener('click', yoloCancelManualLease);
  $('yolo-auto-toggle').addEventListener('change', yoloToggleAuto);
  $('yolo-preview-pending').addEventListener('change', () => {
    if (yoloLeaseInFlight()) {
      $('yolo-preview-pending').checked = false;
      yoloSetError('当前有正在加载或绘制的手动标定帧；请先保存或点击“取消冻结”，再查看 pending 参考帧。');
      return;
    }
    const nextVariant = $('yolo-preview-pending').checked ? 'pending' : 'current';
    if (nextVariant === 'pending' && !yoloProposalId(yoloPending())) {
      $('yolo-preview-pending').checked = false;
      yoloSetError('当前 pending 缺少 proposal_id，无法预览；请刷新后重新查看。');
      return;
    }
    state.yoloPreviewVariant = nextVariant;
    yoloReloadPreview(
      nextVariant === 'pending' ? '载入提案参考帧…' : '载入当前预览…'
    );
  });
  const yoloCanvas = $('yolo-roi-canvas');
  yoloCanvas.addEventListener('pointerdown', yoloPointerDown);
  yoloCanvas.addEventListener('pointermove', yoloPointerMove);
  yoloCanvas.addEventListener('pointerup', yoloPointerUp);
  yoloCanvas.addEventListener('pointercancel', yoloPointerCancel);
  $('yolo-preview').addEventListener('load', yoloPreviewLoaded);
  $('yolo-preview').addEventListener('error', yoloPreviewFailed);
  window.addEventListener('resize', () => {
    if (state.activeTab === 'yolo') yoloRenderOverlay();
  });

  $('caption-form').addEventListener('submit', saveCaption);
  $('recaption-btn').addEventListener('click', recaptionEvent);
  const captionDialog = $('caption-dialog');
  $('caption-modal-close').addEventListener('click', () => captionDialog.close());
  $('caption-cancel').addEventListener('click', () => captionDialog.close());
  captionDialog.addEventListener('click', (e) => {
    if (e.target === captionDialog) captionDialog.close();
  });
  captionDialog.addEventListener('close', () => {
    state.captionEvent = null;
    state.captionBusy = false;
    state.recaptionBusy = false;
  });
  updateCaptionDialogControls();
  yoloUpdateControls();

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
    stopYoloPolling();
    if (state.sessionId) {
      releasePlaybackSession(state.sessionId, true);
    }
    if (state.allowGapsSessionId && state.allowGapsSessionId !== state.sessionId) {
      releasePlaybackSession(state.allowGapsSessionId, true);
    }
    state.sessionId = null;
    state.allowGapsSessionId = null;
    setAllowGapsState(false);
  });
  window.addEventListener('pageshow', (event) => {
    if (!event.persisted) return;
    startYoloPolling();
    if (state.activeTab === 'yolo') {
      loadYoloStatus(true).then((ok) => {
        if (ok && state.yoloConfigured) refreshYoloPreview();
      });
    }
  });

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      yoloExpireLease('页面已隐藏，标定帧冻结已取消；返回后请重新抓取。');
      return;
    }
    loadHealth();
    if (state.activeTab === 'events') loadEvents(true);
    if (state.activeTab === 'segments') loadSegments(true);
    if (state.activeTab === 'users') loadUsers(true);
    if (state.activeTab === 'audit') loadAuditLogs(true);
    if (state.activeTab === 'yolo') {
      loadYoloStatus(true);
      refreshYoloPreview();
    }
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
  // Polling is tab-gated and visibility-gated; pagehide stops it entirely.
  startYoloPolling();

  // The main page opens on the RTSP live preview. Muted autoplay is allowed by
  // browsers; the user can unmute or press 实时播放 to restart with sound.
  startLive(true);
}

document.addEventListener('DOMContentLoaded', init);
