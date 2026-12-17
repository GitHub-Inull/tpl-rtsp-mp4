'use strict';

const $ = (id) => document.getElementById(id);

const state = {
  info: null,
  activeTab: 'playback',
  hls: null,
  sessionId: null,
  bounds: null,
  exportsTimer: null,
  eventsTimer: null,
  searchTimer: null,
  toastTimer: null,
  nativeHls: false,
  hlsSupported: false,
  loadedDefaults: false,
};

function pad(value) {
  return String(value).padStart(2, '0');
}

function formatClock(ms) {
  const d = new Date(ms);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function formatDate(ms) {
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function formatFull(ms) {
  return `${formatDate(ms)} ${formatClock(ms)}`;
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

function showToast(message, error = false) {
  const el = $('toast');
  el.textContent = message;
  el.classList.toggle('error', error);
  el.classList.add('show');
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => el.classList.remove('show'), 4200);
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.body && !(options.body instanceof FormData)) {
    headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(path, { ...options, headers });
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
    throw new Error(detail);
  }
  return data;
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

function setStatus(ok, text) {
  const dot = $('status-dot');
  dot.classList.toggle('ok', ok);
  dot.classList.toggle('error', !ok);
  $('status-text').textContent = text;
}

function validateRange() {
  const start = parseLocalInput($('start').value);
  const end = parseLocalInput($('end').value);
  if (start === null || end === null) {
    throw new Error('请填写有效的开始和结束时间');
  }
  if (end <= start) {
    throw new Error('结束时间必须晚于开始时间');
  }
  return { start, end };
}

function eventWindow(event) {
  return {
    start: event.clip_start_ms ?? event.detection_start_ms,
    end: event.clip_end_ms ?? event.detection_end_ms,
  };
}

function loadInfo() {
  return api('/api/info')
    .then((info) => {
      state.info = info;
      $('camera-name').textContent = info.camera_name || info.camera_id;
      if (info.latest_end_ms) {
        setStatus(true, `录像可用至 ${formatFull(info.latest_end_ms)}`);
        $('latest-label').textContent = `最新片段 ${formatFull(info.latest_end_ms)}`;
      } else {
        setStatus(true, '暂无录像');
        $('latest-label').textContent = '暂无录像';
      }
      if (!state.loadedDefaults) {
        const end = info.latest_end_ms || Date.now();
        const start = end - 10 * 60 * 1000;
        $('start').value = toLocalInputValue(start);
        $('end').value = toLocalInputValue(end);
        state.loadedDefaults = true;
      }
    })
    .catch((err) => {
      setStatus(false, `连接失败：${err.message}`);
    });
}

function ensureExportsPolling() {
  if (state.exportsTimer) return;
  state.exportsTimer = setInterval(async () => {
    try {
      const data = await api('/api/exports?limit=50');
      renderExports(data.items || []);
      const active = (data.items || []).some(
        (item) => item.status === 'queued' || item.status === 'running'
      );
      if (!active) {
        clearInterval(state.exportsTimer);
        state.exportsTimer = null;
      }
    } catch {
      clearInterval(state.exportsTimer);
      state.exportsTimer = null;
    }
  }, 1500);
}

function loadExports(quiet = false) {
  return api('/api/exports?limit=50')
    .then((data) => {
      const items = data.items || [];
      renderExports(items);
      if (items.some((item) => item.status === 'queued' || item.status === 'running')) {
        ensureExportsPolling();
      }
    })
    .catch((err) => {
      if (!quiet) showToast(`读取导出任务失败：${err.message}`, true);
    });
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
    title.textContent = formatRangeLong(job.start_ms, job.end_ms);
    const sub = document.createElement('div');
    sub.className = 'job-sub';
    sub.textContent = `${job.exact ? '精确重编码' : '快速复制'}${job.exact && job.height ? ` · ${job.height}p` : ''}`;
    left.appendChild(title);
    left.appendChild(sub);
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
    if (job.status === 'failed' && job.error) {
      statusText.textContent = job.error;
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
    await loadExports();
    ensureExportsPolling();
  } catch (err) {
    showToast(`创建导出失败：${err.message}`, true);
  } finally {
    button.disabled = false;
  }
}

function stopPlayback(showDefaultPlaceholder = true) {
  if (state.hls) {
    try {
      state.hls.destroy();
    } catch {
      // ignore
    }
    state.hls = null;
  }
  if (state.sessionId) {
    fetch(`/api/play/${encodeURIComponent(state.sessionId)}`, {
      method: 'DELETE',
      keepalive: true,
    }).catch(() => {});
    state.sessionId = null;
  }
  const video = $('video');
  video.pause();
  video.removeAttribute('src');
  video.load();
  state.bounds = null;
  $('player-info').textContent = '';
  if (showDefaultPlaceholder) {
    setPlaceholder('选择 A–B 时间后在此播放');
  }
}

function markPlayerError(message) {
  if (state.hls) {
    try {
      state.hls.destroy();
    } catch {
      // ignore
    }
    state.hls = null;
  }
  if (state.sessionId) {
    fetch(`/api/play/${encodeURIComponent(state.sessionId)}`, {
      method: 'DELETE',
      keepalive: true,
    }).catch(() => {});
    state.sessionId = null;
  }
  const video = $('video');
  video.pause();
  video.removeAttribute('src');
  video.load();
  state.bounds = null;
  setPlaceholder('无法播放该区间', message);
  showToast(message, true);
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

async function playRange() {
  let range;
  try {
    range = validateRange();
  } catch (err) {
    showToast(err.message, true);
    return;
  }

  const transcode = $('transcode').checked;
  const button = $('play-btn');
  button.disabled = true;
  button.textContent = '准备播放…';
  stopPlayback(false);
  setPlaceholder('正在生成 HLS 播放会话…', transcode ? '兼容转码模式，J3455 上可能需要较久' : '流复制模式');
  $('player-info').textContent = '';

  try {
    const response = await api('/api/play', {
      method: 'POST',
      body: JSON.stringify({
        camera_id: state.info ? state.info.camera_id : undefined,
        start: new Date(range.start).toISOString(),
        end: new Date(range.end).toISOString(),
        transcode,
      }),
    });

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
        hidePlaceholder();
        if (Number.isFinite(bounds.start)) {
          video.currentTime = bounds.start;
        }
        video.play().catch(() => {});
      });
      hls.on(window.Hls.Events.ERROR, (_, data) => {
        if (!data || !data.fatal) return;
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
        hidePlaceholder();
        video.currentTime = bounds.start;
        video.play().catch(() => {});
      };
      video.onerror = () => {
        markPlayerError('浏览器无法播放该 HLS（可能是 HEVC 编码）。');
      };
    } else {
      throw new Error('当前浏览器不支持 HLS 播放');
    }

    $('player-info').textContent =
      `请求 ${formatRangeLong(range.start, range.end)} · 媒体起点 ${formatFull(response.media_start_ms)} · ${response.transcode ? 'H.264 转码' : '原码流复制'}`;
  } catch (err) {
    setPlaceholder('无法播放该区间', err.message);
    showToast(`播放失败：${err.message}`, true);
  } finally {
    button.disabled = false;
    button.textContent = '播放区间';
  }
}

async function loadEvents(quiet = false) {
  const q = $('event-search').value.trim();
  try {
    const data = await api(`/api/events?limit=200&q=${encodeURIComponent(q)}`);
    const items = data.items || [];
    renderEvents(items);
    $('events-count').textContent = `共 ${items.length} 条`;
  } catch (err) {
    if (!quiet) showToast(`读取事件失败：${err.message}`, true);
  }
}

function renderEvents(items) {
  const grid = $('event-grid');
  const empty = $('events-empty');
  grid.innerHTML = '';
  if (!items.length) {
    empty.hidden = false;
    return;
  }
  empty.hidden = true;

  for (const event of items) {
    grid.appendChild(buildEventCard(event));
  }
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
  } else if (event.has_clip) {
    meta.appendChild(pill('片段可用', 'ok'));
  }

  if (event.thumbnail_status === 'pending') {
    meta.appendChild(pill('缩略图待生成'));
  }
  if (!event.caption) {
    meta.appendChild(pill('等待转述'));
  }
  body.appendChild(meta);

  const actions = document.createElement('div');
  actions.className = 'event-actions';

  if (event.has_clip && event.clip_url) {
    const play = document.createElement('button');
    play.textContent = '播放片段';
    play.addEventListener('click', () => openEventDialog(event));
    actions.appendChild(play);
  }

  const jump = document.createElement('button');
  jump.textContent = '在回放中打开';
  jump.addEventListener('click', () => {
    $('start').value = toLocalInputValue(range.start);
    $('end').value = toLocalInputValue(range.end);
    switchTab('playback');
    window.scrollTo({ top: 0, behavior: 'smooth' });
    showToast('已填入事件时间，点击“播放区间”开始播放');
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
  $('event-modal-time').textContent = formatRangeLong(range.start, range.end);
  $('event-modal-caption').textContent = event.caption || '';
  video.src = `${event.clip_url}?v=${event.updated_at_ms || ''}`;
  video.load();
  dialog.showModal();
  video.play().catch(() => {});
}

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
  }
}

function init() {
  state.hlsSupported = !!(window.Hls && window.Hls.isSupported());
  state.nativeHls = !!$('video').canPlayType('application/vnd.apple.mpegurl');

  document.querySelectorAll('.tab').forEach((tab) => {
    tab.addEventListener('click', () => switchTab(tab.dataset.tab));
  });

  $('play-btn').addEventListener('click', playRange);
  $('export-fast').addEventListener('click', () => createExport(false));
  $('export-exact').addEventListener('click', () => createExport(true));
  $('refresh-exports').addEventListener('click', () => loadExports());
  $('refresh-events').addEventListener('click', () => loadEvents());
  $('event-search-btn').addEventListener('click', () => loadEvents());
  $('event-search').addEventListener('input', () => {
    clearTimeout(state.searchTimer);
    state.searchTimer = setTimeout(() => loadEvents(true), 320);
  });
  $('event-search').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      loadEvents();
    }
  });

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
      fetch(`/api/play/${encodeURIComponent(state.sessionId)}`, {
        method: 'DELETE',
        keepalive: true,
      }).catch(() => {});
    }
  });

  loadInfo();
  loadExports(true);
  loadEvents(true);
  state.eventsTimer = setInterval(() => {
    if (state.activeTab === 'events') loadEvents(true);
  }, 15000);
}

document.addEventListener('DOMContentLoaded', init);
