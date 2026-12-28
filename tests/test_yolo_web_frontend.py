"""Static wiring guard for the YOLO Web tab and event caption controls."""
import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "app" / "templates" / "index.html"
INDEX_HTML = TEMPLATE.read_text(encoding="utf-8")
APP_JS = (ROOT / "static" / "app.js").read_text(encoding="utf-8")


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            assert attrs["id"] not in self.elements, attrs["id"]
            self.elements[attrs["id"]] = attrs


def function(name):
    match = re.search(rf"\bfunction\s+{name}\s*\(.*?^\}}", APP_JS, re.S | re.M)
    assert match, name
    code = re.sub(r"//[^\n]*", "", match.group())
    return re.sub(r"\s+", "", code).replace('"', "'")


def test_yolo_tab_ids_and_controls_exist():
    page = Page()
    page.feed(INDEX_HTML)
    page.close()
    expected = {
        "tab-yolo", "yolo-state-dot", "yolo-state-text", "yolo-model",
        "yolo-device", "yolo-camera", "yolo-caption", "yolo-posting",
        "yolo-auto-state", "yolo-auto-toggle", "yolo-preview",
        "yolo-roi-canvas", "yolo-draw-target", "yolo-load-current",
        "yolo-clear-roi", "yolo-save-manual", "yolo-propose-api",
        "yolo-current-summary", "yolo-draft-summary", "yolo-pending-box",
        "yolo-pending-summary", "yolo-pending-meta", "yolo-confirm",
        "yolo-reject", "yolo-preview-pending", "yolo-manual-error",
        "yolo-stream-id", "yolo-event-camera", "yolo-web-camera",
        "yolo-camera-warning",
    }
    assert expected <= page.elements.keys()
    assert 'data-tab="yolo"' in INDEX_HTML


def test_yolo_frontend_uses_authenticated_proxy_endpoints():
    for path in (
        "/api/yolo/status",
        "/api/yolo/preview",
        "/api/yolo/calibration/api",
        "/api/yolo/calibration/manual",
        "/api/yolo/calibration/confirm",
        "/api/yolo/calibration/reject",
        "/api/yolo/auto-recalibrate",
    ):
        assert path in APP_JS, path
    # Images are fetched with authFetch (session cookie + CSRF marker) as a
    # JPEG, then shown through a local object URL.
    assert "authFetch(" in function("refreshYoloPreview")
    assert "cache:'no-store'" in function("refreshYoloPreview")
    assert "image/jpeg" in function("refreshYoloPreview")
    assert "/api/yolo/preview?" in function("refreshYoloPreview")
    assert "params.set('variant',variant)" in function("refreshYoloPreview")
    assert "params.set('proposal_id',pendingProposalId)" in function("refreshYoloPreview")
    # The manual flow freezes a leased current frame and must not let preview
    # polling replace it while drawing.
    assert "yoloLeaseInFlight()" in function("refreshYoloPreview")
    assert "state.yoloManualLease.state==='loading'||state.yoloManualLease.state==='active'" in function("yoloLeaseInFlight")
    assert "/api/yolo/preview/lease" in function("yoloStartManualLease")
    assert "authFetch('/api/yolo/preview/lease'" in function("yoloStartManualLease")
    assert "x-yolo-frame-lease" in function("yoloStartManualLease")
    assert "x-yolo-frame-id" in function("yoloStartManualLease")
    assert "yoloStartManualLease" in function("init")
    assert "yolo-start-manual" in INDEX_HTML
    # Pending preview is the proposal's reference frame, bound to its ID, and
    # the frame header is read for manual ROI binding.
    assert "x-yolo-frame-id" in function("refreshYoloPreview")
    assert "yoloPreviewNextFrameId" in function("refreshYoloPreview")
    # Camera IDs are compared with this NAS deployment's own CAMERA_ID.
    status = function("yoloRenderStatus")
    assert "event_camera_id" in status and "web_camera_id" in status
    assert "camera_id_mismatch" in status
    assert "yoloSetCameraWarning" in status
    assert "yolo-camera-warning" in function("yoloSetCameraWarning")


def test_yolo_cancel_freeze_is_async_preview_but_sync_lease_expiry():
    cancel = function("yoloCancelManualLease")
    assert "yoloExpireLease" in cancel
    assert "refreshYoloPreview({force:true})" in cancel
    assert "yolo-cancel-lease" in function("init")
    refresh = function("refreshYoloPreview")
    assert "options={}" in refresh
    assert "state.yoloPreviewLoading&&!options.force" in refresh


def test_yolo_manual_ui_has_no_door_roi_and_applies_pending():
    assert "door_roi" not in INDEX_HTML
    assert "door_roi" not in APP_JS
    manual = function("yoloSaveManual")
    assert "bed_roi" in manual and "person_roi" in manual
    assert "other_person_roi" in manual
    assert "'/api/yolo/calibration/manual'" in manual
    assert "frame_id:String(lease.frameId)" in manual
    assert "Number(lease.frameId)" not in manual
    assert "yoloLeaseFrameIdOnly" in function("yoloStartManualLease")
    assert "lease_epoch" in APP_JS
    assert "service_instance_id" in APP_JS
    assert "state.yoloManualLease" in manual
    assert "lease.state!=='active'" in manual
    assert "state:'loading'" in function("yoloGrantLease")
    assert "manualLease.state==='loading'" in function("yoloPreviewLoaded")
    assert "load" in function("yoloPreviewLoaded")
    assert "yoloPreviewFailed" in APP_JS
    assert "state:'loading'" in function("yoloGrantLease")
    assert "state.yoloPreviewNextStale" in function("refreshYoloPreview")
    # Pending proposals only change current after an explicit confirm/reject
    # carrying the exact proposal ID (not "whatever is current").  The UI no
    # longer gates these buttons on the reference-frame preview having loaded
    # (that gate swallowed the first click and required clicking twice).
    assert "yolo-confirm" in function("init")
    assert "'/api/yolo/calibration/confirm'" in function("yoloConfirmProposal")
    assert "'/api/yolo/calibration/reject'" in function("yoloRejectProposal")
    assert "proposal_id:proposalId" in function("yoloConfirmProposal")
    assert "proposal_id:proposalId" in function("yoloRejectProposal")
    confirm = function("yoloConfirmProposal")
    reject = function("yoloRejectProposal")
    for code in (confirm, reject):
        assert "yoloLoadedPendingId!==proposalId" not in code
        assert "yoloPendingPreviewLoading" not in code
        assert "yoloPreviewVariant!=='pending'" not in code
        assert "yoloEnsurePendingProposal(proposalId)" in code
    assert "state.yoloLoadedPendingId===proposalId" not in function("yoloUpdateControls")
    assert "state.yoloLoadedPendingId===proposalId" not in APP_JS
    controls = function("yoloUpdateControls")
    # Confirm/reject stay clickable while a status/preview poll runs (only a
    # running YOLO action disables them), and never depend on a loaded preview.
    assert "el.disabled=!hasPending||!proposalId||!configured||state.yoloBusy" in controls
    assert "pendingLoaded" not in controls
    assert "err.status===409||err.status===410" in function("yoloAction")
    assert "loadYoloStatus(true)" in function("yoloAction")


def test_yolo_polling_is_gated_and_stops_on_pagehide():
    start = function("startYoloPolling")
    assert "state.activeTab==='yolo'&&!document.hidden" in start
    assert "YOLO_STATUS_POLL_MS" in start and "YOLO_PREVIEW_POLL_MS" in start
    assert "stopYoloPolling()" in function("init")
    assert "clearInterval(state.yoloStatusTimer)" in function("stopYoloPolling")
    assert "clearInterval(state.yoloPreviewTimer)" in function("stopYoloPolling")
    switch = function("switchTab")
    assert "loadYoloStatus()" in switch
    # Canvas drawing is pointer/touch capable rather than mouse-only.
    init = function("init")
    assert "yoloCanvas.addEventListener('pointerdown',yoloPointerDown)" in init
    assert "yoloCanvas.addEventListener('pointermove',yoloPointerMove)" in init
    assert "yoloCanvas.addEventListener('pointerup',yoloPointerUp)" in init


def test_event_caption_ui_wires_edit_and_recaption_endpoints():
    for path in (
        "/api/events/${encodeURIComponent(current.id)}/caption",
        "/api/events/${encodeURIComponent(current.id)}/recaption",
    ):
        assert path in APP_JS, path
    card = function("buildEventCard")
    assert "openCaptionDialog(event)" in card
    # Combined event types remain visible even without a caption; caption
    # ownership (manual/re-caption) is also exposed.
    assert "event.event_types" in card
    assert "EVENT_TYPE_LABELS" in card
    assert "caption_source" in card
    dialog = function("openCaptionDialog")
    assert "caption-input" in dialog
    assert "recaption-btn" in function("updateCaptionDialogControls")
    save = function("saveCaption")
    assert "event.caption" not in save  # audit action is server-side only
    assert "loadEvents(true)" in save
    recaption = function("recaptionEvent")
    assert "start_ms" in recaption and "end_ms" in recaption
    assert "loadEvents(true)" in recaption
    # The dialog exposes the required IDs.
    for element_id in (
        "caption-dialog", "caption-input", "caption-save", "recaption-btn",
        "recaption-start", "recaption-end",
    ):
        assert f'id="{element_id}"' in INDEX_HTML
    for action in (
        "event.caption",
        "event.recaption",
        "yolo.calibration.api",
        "yolo.calibration.manual",
        "yolo.calibration.confirm",
        "yolo.calibration.reject",
        "yolo.auto_recalibrate",
    ):
        assert f'<option value="{action}">' in INDEX_HTML


def test_yolo_and_caption_ui_do_not_use_innerHTML_or_service_secrets():
    for name in (
        "yoloFillRoiSummary",
        "yoloRenderStatus",
        "yoloRenderOverlay",
        "openCaptionDialog",
        "saveCaption",
        "recaptionEvent",
    ):
        assert "innerHTML" not in function(name), name
    # The browser receives only the NAS session; internal YOLO settings stay on
    # the server.  Do not reference the token configuration in the SPA assets.
    assert "YOLO_SERVICE_TOKEN" not in INDEX_HTML
    assert "YOLO_SERVICE_TOKEN" not in APP_JS
