'use strict';

const AUTH_STATUS_URL = '/api/auth/status';
const SETUP_URL = '/api/setup';
const LOGIN_URL = '/api/login';
const HOME_URL = '/';
const USERNAME_PATTERN = /^[A-Za-z0-9_.-]{3,32}$/;

const $ = (id) => document.getElementById(id);

function setError(message) {
  const el = $('auth-error');
  if (!el) return;
  const text = message ? String(message) : '';
  el.textContent = text;
  el.hidden = !text;
}

function showPanel(kind) {
  $('auth-loading').hidden = kind !== 'loading';
  $('auth-retry').hidden = kind !== 'retry';
  $('login-form').hidden = kind !== 'login';
  $('setup-form').hidden = kind !== 'setup';
}

function detailText(detail) {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => (item && typeof item.msg === 'string' ? item.msg : ''))
      .filter(Boolean)
      .join('；');
  }
  if (detail && typeof detail === 'object' && typeof detail.msg === 'string') return detail.msg;
  return '';
}

// Every request from this page carries the CSRF marker plus a JSON content
// type, as required by the auth contract. The HTTP status is attached to
// errors so the forms can show specific, non-enumerating messages.
async function authRequest(path, options = {}) {
  const headers = {
    'X-Requested-With': 'XMLHttpRequest',
    'Content-Type': 'application/json',
    ...(options.headers || {}),
  };
  let response;
  try {
    response = await fetch(path, { ...options, headers, credentials: 'same-origin' });
  } catch {
    const error = new Error('网络错误，请检查连接后重试');
    error.network = true;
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
    const detail = detailText(data && data.detail);
    const error = new Error(detail || `请求失败（HTTP ${response.status}）`);
    error.status = response.status;
    throw error;
  }
  return data;
}

function loginErrorMessage(error) {
  if (!error) return '登录失败，请稍后重试';
  if (error.network) return error.message;
  if (error.status === 401) return '用户名或密码错误';
  if (error.status === 429) return '尝试次数过多，请稍后再试';
  if (error.status === 403) return '请求被拒绝，请刷新页面后重试';
  if (error.status === 400 || error.status === 422) return '用户名或密码格式不正确';
  return error.message || '登录失败，请稍后重试';
}

function setupErrorMessage(error) {
  if (!error) return '创建管理员失败，请稍后重试';
  if (error.network) return error.message;
  if (error.status === 409) return '已存在用户，请直接登录';
  if (error.status === 400 || error.status === 422) return error.message || '用户名或密码不符合要求';
  return error.message || '创建管理员失败，请稍后重试';
}

function setFormBusy(kind, busy) {
  const isLogin = kind === 'login';
  const button = $(isLogin ? 'login-submit' : 'setup-submit');
  if (!button) return;
  button.disabled = busy;
  if (isLogin) button.textContent = busy ? '登录中…' : '登录';
  else button.textContent = busy ? '创建中…' : '创建管理员';
}

async function submitLogin(event) {
  event.preventDefault();
  const button = $('login-submit');
  if (button.disabled) return;
  const username = $('login-username').value.trim();
  const password = $('login-password').value;
  setError('');
  if (!username || !password) {
    setError('请输入用户名和密码');
    return;
  }
  setFormBusy('login', true);
  try {
    await authRequest(LOGIN_URL, {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    });
    // Keep the button disabled while the browser navigates to the SPA.
    window.location.replace(HOME_URL);
  } catch (error) {
    setError(loginErrorMessage(error));
    setFormBusy('login', false);
  }
}

async function submitSetup(event) {
  event.preventDefault();
  const button = $('setup-submit');
  if (button.disabled) return;
  const username = $('setup-username').value.trim();
  const password = $('setup-password').value;
  const confirm = $('setup-confirm').value;
  setError('');
  if (!username) {
    setError('请输入用户名');
    return;
  }
  if (!USERNAME_PATTERN.test(username)) {
    setError('用户名需为 3–32 位字母、数字、下划线、点或短横线');
    return;
  }
  if (password.length < 8) {
    setError('密码至少 8 位');
    return;
  }
  if (password.length > 200) {
    setError('密码不能超过 200 位');
    return;
  }
  if (password !== confirm) {
    setError('两次输入的密码不一致');
    return;
  }
  setFormBusy('setup', true);
  try {
    await authRequest(SETUP_URL, {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    });
    window.location.replace(HOME_URL);
  } catch (error) {
    if (error && error.status === 409) {
      setFormBusy('setup', false);
      showPanel('login');
      setError('已存在用户，请直接登录');
      $('login-username').focus();
      return;
    }
    setError(setupErrorMessage(error));
    setFormBusy('setup', false);
  }
}

async function loadAuthStatus() {
  showPanel('loading');
  setError('');
  try {
    const status = await authRequest(AUTH_STATUS_URL, { method: 'GET', cache: 'no-store' });
    if (status && status.authenticated === true) {
      window.location.replace(HOME_URL);
      return;
    }
    if (status && status.setup_required === true) {
      showPanel('setup');
      $('auth-subtitle').textContent = '首次使用，请创建管理员账号';
      $('setup-username').focus();
      return;
    }
    showPanel('login');
    $('auth-subtitle').textContent = '请登录以继续';
    $('login-username').focus();
  } catch (error) {
    showPanel('retry');
    setError(`无法连接服务：${error.message}`);
  }
}

function initAuthPage() {
  $('login-form').addEventListener('submit', submitLogin);
  $('setup-form').addEventListener('submit', submitSetup);
  $('auth-retry').addEventListener('click', () => {
    loadAuthStatus();
  });
  loadAuthStatus();
}

document.addEventListener('DOMContentLoaded', initAuthPage);
