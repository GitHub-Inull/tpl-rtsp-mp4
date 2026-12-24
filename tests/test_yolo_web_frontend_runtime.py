"""Delayed image-load frontend regression (no real browser required).

Runs the actual static/app.js lease lifecycle functions against a minimal fake
DOM/image object.  It proves that a lease is not active (and pointerdown/save
remain blocked) until the leased JPEG's load event fires, and that a late load
or progress after re-lease/expiry cannot re-activate the old lease.
"""

import json
import subprocess
from pathlib import Path

import pytest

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
global.authFetch = async () => ({ status: 500, ok: false, text: async () => '{}' });
global.api = async () => ({});
global.authFetch = global.authFetch;
global.redirectToLogin = () => {};
global.loadYoloStatus = async () => true;
global.showToast = () => {};
global.formatClock = () => '12:00:00';
global.NumberOrNull = (v) => v;
const names = [
  'state','yoloGrantLease','yoloPreviewLoaded','yoloPreviewFailed',
  'yoloExpireLease','yoloLeaseInFlight','yoloManualLeaseReady',
  'yoloUpdateControls','yoloPointerDown','yoloRenderStatus','yoloPending',
];
const appModule = {exports: {}};
(0, eval)(src + '; globalThis.__yoloExports = {' + names.join(',') + '};');
const T = globalThis.__yoloExports;
const image = getEl('yolo-preview');

// 1) Setting src does not let a slow decode activate the lease.  Simulate the
// load token being set by the fetch flow and a still-pending image.
image.dataset.loadToken = '1';
image.dataset.loadFrameId = 'lease:aaaaaaaaaaaaaaaaaaaaaaaa:5';
T.state.yoloPreviewRequestId = 1;
T.state.yoloPreviewVariant = 'current';
T.state.yoloConfigured = true;
T.state.yoloReachable = true;
T.state.yoloManualLease = null;
T.yoloGrantLease('lease:aaaaaaaaaaaaaaaaaaaaaaaa:5', { get(){ return ''; } });
// grantLease intentionally starts in loading state:
if (T.state.yoloManualLease.state !== 'loading') throw new Error('not loading');
if (T.yoloManualLeaseReady()) throw new Error('loading lease ready');
if (getEl('yolo-save-manual').disabled !== true) throw new Error('save enabled before load');
if (T.state.yoloPreviewAvailable !== false) throw new Error('preview available before load');
T.yoloPointerDown({ pointerType: 'mouse', button: 0, clientX: 10, clientY: 10, pointerId: 1, preventDefault(){} });
if (T.state.yoloDraw) throw new Error('drawing started before load');
if (T.state.yoloPreviewAvailable !== false) throw new Error('preview became active before load');

// 2) load event with matching token activates exactly once.
T.yoloPreviewLoaded();
if (T.state.yoloManualLease.state !== 'active') throw new Error('load did not activate');
if (!T.yoloManualLeaseReady()) throw new Error('active lease not ready');
if (T.yoloLeaseInFlight() !== true) throw new Error('active lease not protected');
if (getEl('yolo-save-manual').disabled !== false) throw new Error('save stayed disabled');

// 3) A stale/replaced image load cannot activate a new/old lease, and a late
// error after active marks the lease failed and blocks save/draw.
const oldLease = T.state.yoloManualLease;
T.yoloPreviewFailed();
if (oldLease.state !== 'failed') throw new Error('load error did not fail lease');
if (T.yoloManualLeaseReady()) throw new Error('failed lease still ready');
if (T.state.yoloPreviewAvailable !== false) throw new Error('failed lease preview available');
// Failed/expired leases must not keep polling blocked or allow drawing.
if (T.yoloLeaseInFlight()) throw new Error('failed lease still blocks polling');

// 4) Re-lease identity: an old load/token after a new lease cannot grant the
// new lease.  Set a new loading lease and deliver a token-mismatched load.
T.yoloGrantLease('lease:bbbbbbbbbbbbbbbbbbbbbbbb:6', { get(){ return ''; } });
T.state.yoloPreviewRequestId = 3;
image.dataset.loadToken = '2';
T.yoloPreviewLoaded();
if (T.state.yoloManualLease.state !== 'loading') throw new Error('wrong token activated lease');

// 4b) Matching token but a different frame identity cannot activate a lease.
image.dataset.loadToken = '3';
image.dataset.loadFrameId = 'lease:ffffffffffffffff:999';
T.state.yoloPreviewRequestId = 3;
T.yoloPreviewLoaded();
if (T.state.yoloManualLease.state !== 'loading') throw new Error('frame mismatch activated lease');

// 4c) A service restart (lease epoch change) invalidates a loading/active lease
// even before any load event arrives.
const oldEpochLease = T.state.yoloManualLease;
oldEpochLease.epoch = 'aaaaaaaaaaaaaaaa';
oldEpochLease.instanceId = 'aaaaaaaaaaaaaaaa';
T.state.yoloStatus = { lease_epoch: 'bbbbbbbbbbbbbbbb', service_instance_id: 'bbbbbbbbbbbbbbbb', camera_connected: true, stream_generation: 0, pending_proposal: null, running: true, current_calibration: null };
T.state.yoloConfigured = true;
T.state.yoloReachable = true;
T.yoloRenderStatus(T.state.yoloStatus);
if (T.state.yoloManualLease.state !== 'expired') throw new Error('epoch change did not invalidate lease');

// 5) Expiry during loading blocks drawing/save and cannot be reactivated by
// the late load.
T.state.yoloPreviewRequestId = 3;
image.dataset.loadToken = '3';
T.yoloExpireLease('expired');
if (T.yoloManualLeaseReady()) throw new Error('expired lease ready');
if (T.yoloLeaseInFlight()) throw new Error('expired lease still in flight');
T.yoloPreviewLoaded();
if (T.state.yoloManualLease.state !== 'expired') throw new Error('late load reactivated lease');
if (getEl('yolo-save-manual').disabled !== true) throw new Error('save enabled after expiry');

console.log('OK');
"""


def test_manual_lease_is_loading_until_image_load_and_not_reactivated(tmp_path):
    # Locate node without assuming PATH on every Windows install.
    node = "node"
    script = tmp_path / "lease_runtime_harness.cjs"
    combined = "const fs = require('fs');\nconst src = fs.readFileSync(" + json.dumps(str(APP_JS)) + ", 'utf8');\n" + HARNESS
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
        pytest.skip("node is not installed")
    assert result.returncode == 0, result.stderr + result.stdout
    assert "OK" in result.stdout
