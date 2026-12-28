"""Runtime regression: pending reject works on the first click (no preview gate).

Runs the real static/app.js pending confirm/reject functions against a minimal
fake DOM and a fake ``api``/``loadYoloStatus`` so the behavior can be asserted
without a browser:

* reject/confirm do not wait for the pending reference-frame preview to load
  (no yoloLoadedPendingId/yoloPreviewVariant gate) and POST the exact
  proposal_id being shown;
* the buttons stay enabled while status/preview polling runs and only a
  running YOLO action (yoloBusy) disables them;
* the pending view is kept (and a status poll that returns the same
  proposal_id with different content is ignored) so a poll cannot silently
  swap/clear the proposal under the operator;
* a first click on a stale proposal still refreshes status, refuses to POST
  and reports the change.
"""

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "static" / "app.js"


HARNESS = r"""
'use strict';
function el(id) {
  return {
    id, textContent: '', hidden: true, disabled: false, checked: false, value: '',
    dataset: {}, classList: { add(){}, remove(){}, toggle(){} },
    style: {}, addEventListener(){}, removeEventListener(){},
    replaceChildren(){}, appendChild(){}, remove(){},
    getContext(){ return { clearRect(){}, measureText(){ return { width: 10 }; } }; },
    clientWidth: 100, clientHeight: 80,
  };
}
const elements = new Map();
function getEl(id) {
  if (!elements.has(id)) elements.set(id, el(id));
  return elements.get(id);
}
global.document = {
  hidden: false,
  getElementById: getEl,
  createElement(tag) { return el(tag); },
  addEventListener(){},
  querySelectorAll(){ return []; },
};
global.window = {
  location: { pathname: '/', replace(){} },
  addEventListener(){},
};
global.URL = Object.assign(URL, {
  createObjectURL(){ return 'blob:fake-' + Math.random().toString(16).slice(2); },
  revokeObjectURL(){},
});
global.authFetch = async () => ({ status: 200, ok: true, headers: { get(){ return ''; } }, blob: async () => ({}) });
global.redirectToLogin = () => {};
global.formatClock = () => '12:00:00';
// showToast is defined by app.js itself and writes to #toast; keep a helper
// that reads the visible toast text.
function toastText() { return getEl('toast').textContent; }
global.apiCalls = [];
global.apiImpl = async () => ({ current: {}, pending: null, auto_recalibrate: false });
global.fetch = async (path, options) => {
  const method = (options && options.method) || 'GET';
  if (method === 'POST') {
    global.apiCalls.push({ path, body: options && options.body ? JSON.parse(options.body) : null });
  }
  let data;
  if (path.startsWith('/api/yolo/status')) {
    global.statusFetches += 1;
    data = global.statusData;
  } else {
    data = await global.apiImpl(path, options);
  }
  return {
    status: 200, ok: true, text: async () => JSON.stringify(data || {}),
    headers: { get() { return ''; } },
    blob: async () => ({}),
  };
};
global.statusFetches = 0;
// Note: app.js declares its own loadYoloStatus, which calls api() -> fetch().
// The fetch() mock (below) returns the current fake status; see makeStatus.
global.statusData = { configured: true, running: true, camera_connected: true,
  lease_epoch: 'aaaaaaaaaaaaaaaa', service_instance_id: 'aaaaaaaaaaaaaaaa',
  stream_generation: 0, current_calibration: null, pending_proposal: null,
  auto_recalibrate: false };
const names = [
  'state','yoloRenderStatus','yoloUpdateControls','yoloPending','yoloProposalId',
  'yoloRejectProposal','yoloConfirmProposal','yoloAction','yoloReloadPreview',
];
const appModule = {exports: {}};
(0, eval)(src + '; globalThis.__yoloExports = {' + names.join(',') + '};');
const T = globalThis.__yoloExports;

(async () => {

function makePending(id) {
  return {
    proposal_id: id, base_version: 1, generated_at: '2026-12-28T00:00:00Z',
    bed_roi: [0.1, 0.1, 0.5, 0.5], person_roi: [0.2, 0.2, 0.4, 0.4],
    sofa_roi: null, other_person_roi: null,
  };
}
function makeStatus(pending) {
  return {
    configured: true, running: true, camera_connected: true,
    lease_epoch: 'aaaaaaaaaaaaaaaa', service_instance_id: 'aaaaaaaaaaaaaaaa',
    stream_generation: 0, current_calibration: null, pending_proposal: pending,
    auto_recalibrate: false,
  };
}
function setStatus(pending) {
  global.statusData = makeStatus(pending);
  T.yoloRenderStatus(global.statusData);
}
function reset() {
  T.state.yoloStatus = null;
  T.state.yoloPendingId = null;
  T.state.yoloLoadedPendingId = null;
  T.state.yoloPendingPreviewLoading = null;
  T.state.yoloPendingLastSnapshot = null;
  T.state.yoloPendingSeq = 0;
  T.state.yoloPreviewVariant = 'current';
  T.state.yoloBusy = false;
  T.state.yoloConfigured = true;
  T.state.yoloReachable = true;
  T.state.yoloManualLease = null;
  T.state.activeTab = 'yolo';
  global.apiCalls = [];
  global.statusFetches = 0;
  global.statusData = makeStatus(null);
  global.apiImpl = async () => ({ current: {}, pending: null, auto_recalibrate: false });
  getEl('yolo-reject').disabled = false;
  getEl('yolo-confirm').disabled = false;
  getEl('yolo-preview-pending').checked = false;
  getEl('yolo-error').textContent = '';
  getEl('toast').textContent = '';
}

// 1) First-click reject without ever loading the pending preview.
reset();
setStatus(makePending('proposal-abc'));
if (T.yoloPending().proposal_id !== 'proposal-abc') throw new Error('pending not set');
if (T.state.yoloPreviewVariant === 'pending') throw new Error('preview unexpectedly pending');
if (T.state.yoloLoadedPendingId !== null) throw new Error('loaded id unexpectedly set');
T.yoloUpdateControls();
if (getEl('yolo-reject').disabled !== false) throw new Error('reject disabled before any preview load');
if (getEl('yolo-confirm').disabled !== false) throw new Error('confirm disabled before any preview load');
// A status/preview poll must not disable the buttons either.
T.yoloUpdateControls();
if (getEl('yolo-reject').disabled !== false) throw new Error('reject disabled after poll');
await T.yoloRejectProposal();
if (global.apiCalls.length !== 1) throw new Error('reject did not POST on first click: ' + JSON.stringify(global.apiCalls));
if (global.apiCalls[0].path !== '/api/yolo/calibration/reject') throw new Error('wrong path');
if (global.apiCalls[0].body.proposal_id !== 'proposal-abc') throw new Error('wrong proposal id');
if (toastText().indexOf('已拒绝提案') === -1) throw new Error('no success toast');

// 2) Confirm also works on one click without a loaded preview, when only the
// variant is 'pending' and no loaded id was ever set.
reset();
setStatus(makePending('proposal-c1'));
T.state.yoloPreviewVariant = 'pending';
T.yoloUpdateControls();
if (getEl('yolo-confirm').disabled !== false) throw new Error('confirm disabled in pending view');
await T.yoloConfirmProposal();
if (global.apiCalls.length !== 1 || global.apiCalls[0].path !== '/api/yolo/calibration/confirm') {
  throw new Error('confirm did not POST on first click: ' + JSON.stringify(global.apiCalls));
}
if (global.apiCalls[0].body.proposal_id !== 'proposal-c1') throw new Error('wrong confirm proposal id');

// 3) A status poll that returns the same proposal_id with different content
// must not replace the proposal under review, and must not disable reject.
reset();
setStatus(makePending('proposal-same'));
const swapped = makePending('proposal-same');
swapped.bed_roi = [0.0, 0.0, 0.9, 0.9];
T.yoloRenderStatus(makeStatus(swapped));
if (JSON.stringify(T.yoloPending().bed_roi) !== JSON.stringify([0.1, 0.1, 0.5, 0.5])) {
  throw new Error('mixed status replaced the pending proposal');
}
if (getEl('yolo-reject').disabled !== false) throw new Error('reject disabled after ignored status');
await T.yoloRejectProposal();
if (global.apiCalls.length !== 1 || global.apiCalls[0].body.proposal_id !== 'proposal-same') {
  throw new Error('reject failed after ignored mixed status');
}

// 4) Stale proposal: the client POSTs the exact proposal_id it is showing; the
// backend compares it with the proposal it holds now and answers 409 when it
// changed.  The client then reloads the status, reports the change and refuses
// to apply anything.  The POST must never carry a different/new return value.
reset();
setStatus(makePending('proposal-old'));
global.apiImpl = async (path) => {
  if (path === '/api/yolo/calibration/reject') {
    const error = new Error('pending calibration proposal changed; refresh and review');
    error.status = 409;
    throw error;
  }
  return { current: {}, pending: null, auto_recalibrate: false };
};
global.statusData = makeStatus(makePending('proposal-new'));
await T.yoloRejectProposal();
if (global.apiCalls.length !== 1 || global.apiCalls[0].body.proposal_id !== 'proposal-old') {
  throw new Error('stale reject did not send the reviewed proposal id: ' + JSON.stringify(global.apiCalls));
}
if (global.statusFetches < 1) throw new Error('409 did not refresh status');
if (toastText().indexOf('已变化') === -1) {
  throw new Error('stale change was not reported: ' + toastText());
}

// 5) A running YOLO action disables reject, but a poll does not.
reset();
setStatus(makePending('proposal-busy'));
T.state.yoloBusy = true;
T.yoloUpdateControls();
if (getEl('yolo-reject').disabled !== true) throw new Error('busy did not disable reject');
if (getEl('yolo-preview-pending').disabled !== false) throw new Error('busy disabled the pending preview toggle');
T.state.yoloBusy = false;
T.yoloUpdateControls();
if (getEl('yolo-reject').disabled !== false) throw new Error('reject stayed disabled after busy');

// 6) No proposal_id -> reject refuses and refreshes status (no POST).
reset();
setStatus({ bed_roi: [0.1, 0.1, 0.5, 0.5], person_roi: [0.2, 0.2, 0.4, 0.4] });
await T.yoloRejectProposal();
if (global.apiCalls.length !== 0) throw new Error('rejected without proposal_id');
if (getEl('yolo-reject').disabled !== true) throw new Error('reject enabled without proposal_id');

console.log('OK');
})().catch((err) => { console.error(err); process.exitCode = 1; });
"""


def _run(tmp_path):
    node = "node"
    script = tmp_path / "pending_runtime_harness.cjs"
    combined = (
        "const fs = require('fs');\n"
        "const src = fs.readFileSync(" + json.dumps(str(APP_JS)) + ", 'utf8');\n"
        + HARNESS
    )
    script.write_text(combined, encoding="utf-8")
    try:
        result = subprocess.run(
            [node, str(script)],
            input=None,
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            timeout=20,
            env=None,
        )
    except FileNotFoundError:
        import pytest

        pytest.skip("node is not installed")
    return result


def test_pending_reject_first_click_and_poll_does_not_swallow(tmp_path):
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr + result.stdout
    assert "OK" in result.stdout
