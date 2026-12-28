"""Vision API wiring, JSON proposal parsing and caption prompts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from tools.camera_watch.api_client import (
    ApiConfigError,
    VisionApiClient,
    VisionApiConfig,
)
from tools.camera_watch.calibrate import (
    GridSpec,
    encode_jpeg,
    extract_json_object,
    render_grid,
)

from .config import ConfigError, ServiceSettings, vision_configured
from .rois import (
    RoiValidationError,
    ValidatedRois,
    YoloRoiLimits,
    normalize_proposal_areas,
    validate_calibration_rois,
)

CAPTION_PROMPT_VERSION = "yolo-caption-v2"
PROPOSAL_PROMPT_VERSION = "yolo-proposal-v1"
ALLOWED_PROPOSAL_FIELDS = frozenset(
    {
        "bed_roi",
        "person_roi",
        "other_person_roi",
        "sofa_roi",
        "bed",
        "person",
        "other_person",
        "sofa",
        "confidence",
        "notes",
    }
)
EVENT_CAPTION_PROMPT = (
    "你正在描述固定摄像头监控系统的一张画面。"
    "请用中文写一句简洁的话，描述人物正在做什么，以及画面中是否出现其他人。"
    "不要识别人物身份，不要猜测画面中看不到的事实。"
    "只回复纯中文文本。"
)
CLIP_CAPTION_PROMPT = (
    "你正在描述固定摄像头监控片段中的一个采样画面。"
    "请用中文写一句简洁的话，描述可见的活动和人物。"
    "不要识别人物身份，不要猜测画面中看不到的事实。"
    "只回复纯中文文本。"
)


class ProposalParseError(ValueError):
    """The vision API response was not a valid bed/sofa/person/other proposal."""


@dataclass(frozen=True)
class Proposal:
    bed_roi: list[float] | None
    person_roi: list[float]
    other_person_roi: list[float] | None
    confidence: float
    notes: str = ""
    sofa_roi: list[float] | None = None
    effective_area: str = "bed"


def build_vision_client(
    settings: ServiceSettings,
    environ: Mapping[str, str] | None = None,
) -> VisionApiClient | None:
    """Build a VisionApiClient when its API key env var is present.

    The API key is read by ``VisionApiClient`` from the environment at call
    time; it is never stored in the configuration object.
    """

    if not vision_configured(settings, environ):
        return None
    vision = settings.vision
    config = VisionApiConfig(
        url=vision.url,
        model=vision.model,
        api_key_env=vision.api_key_env,
        timeout=vision.timeout,
        max_retries=vision.max_retries,
        max_response_bytes=vision.max_response_bytes,
        max_output_tokens=vision.max_output_tokens,
        max_image_bytes=vision.max_image_bytes,
        max_in_flight_requests=vision.max_in_flight_requests,
        allow_http=vision.allow_http,
        reasoning_effort=vision.reasoning_effort,
    )
    try:
        return VisionApiClient(config)
    except ApiConfigError as exc:
        raise ConfigError("vision API configuration is invalid") from exc


def build_proposal_prompt(grid: "int | str | GridSpec" = 4) -> str:
    spec = GridSpec.from_value(grid)
    first = spec.label(0, 0)
    last = spec.label(spec.rows - 1, spec.cols - 1)
    rows = chr(ord("A") + spec.rows - 1)
    return (
        "You identify regions in a fixed camera image for a bed-occupancy "
        "monitoring system. The image has a green grid overlay. Rows are "
        f"labelled A-{rows} from top to bottom and columns 1-{spec.cols} from "
        f"left to right, so cells run from {first} to {last}.\n\n"
        "Return ONLY one JSON object (no markdown, no prose) with exactly these "
        "fields:\n"
        '{"bed_roi": <region or null>, "sofa_roi": <region or null>, '
        '"person_roi": <region>, "other_person_roi": <region or null>, '
        '"confidence": <0..1>, "notes": "<optional short note>"}\n\n'
        "A <region> is either a non-empty list of grid cell labels such as "
        '["C2", "C3"] or a normalised bounding box [x0, y0, x1, y1] with '
        "0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1. person_roi is the area where "
        "the main person lies and is required. The area holding the main person "
        "is the first priority: if the person is on the sofa, set sofa_roi to "
        "that sofa area and set bed_roi to null; if the person is on the bed, "
        "set bed_roi to that bed area and set sofa_roi to null. Do not return "
        "the other area when the person is not on it; bed is the default area "
        "only when the person is on a bed. person_roi must be at least 10% "
        "covered by the person's area. other_person_roi is the area where "
        "other people usually appear and may be null if there is no such "
        "area. There is no door region. Choose the smallest set of cells or box "
        "that covers each region and use confidence to express how certain you "
        "are. Do not include any other text."
    )


def encode_grid_frame(frame: Any, grid: "int | str | GridSpec" = 4) -> bytes:
    """Return a JPEG of the frame with the grid overlay for the vision API."""

    spec = GridSpec.from_value(grid)
    annotated = render_grid(frame, spec)
    return encode_jpeg(annotated, quality=90)


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _region_from_model(
    value: Any,
    *,
    kind: str,
    spec: GridSpec,
    required: bool,
) -> list[float] | None:
    if value is None:
        if required:
            raise ProposalParseError(f"{kind} is required")
        return None
    if not isinstance(value, list):
        raise ProposalParseError(f"{kind} must be a list of cells or a box")
    if not value:
        if required:
            raise ProposalParseError(f"{kind} must not be empty")
        return None
    if all(isinstance(item, str) for item in value):
        try:
            roi = spec.cells_to_roi(value)
        except Exception as exc:
            raise ProposalParseError(f"{kind} has invalid grid cells") from None
    elif len(value) == 4 and all(_is_number(item) for item in value):
        roi = [float(item) for item in value]
    else:
        raise ProposalParseError(f"{kind} must be cell labels or four numbers")
    if any(item != item or item in (float("inf"), float("-inf")) for item in roi):
        raise ProposalParseError(f"{kind} contains non-finite coordinates")
    return roi


def _pick_field(payload: Mapping[str, Any], canonical: str, alias: str) -> Any:
    has_canonical = canonical in payload
    has_alias = alias in payload
    if has_canonical and has_alias:
        raise ProposalParseError(f"duplicate fields for {canonical}")
    if has_canonical:
        return payload[canonical]
    if has_alias:
        return payload[alias]
    return None


def _normalized_proposal_rois(
    bed: Any, person: Any, other: Any, limits: YoloRoiLimits, sofa: Any = None
) -> ValidatedRois:
    """Pick the proposal's single area (bed or sofa), then validate it."""

    bed, person, sofa = normalize_proposal_areas(bed, person, sofa, limits)
    try:
        return validate_calibration_rois(
            bed, person, other, limits, sofa, require_coverage=True
        )
    except RoiValidationError as exc:
        raise ProposalParseError(str(exc)) from None


def normalize_proposal_payload(
    payload: Mapping[str, Any],
    limits: YoloRoiLimits | None = None,
) -> dict[str, Any]:
    """Normalise an already-parsed proposal object to the single-area form.

    Only bed/person/other_person/sofa/confidence/notes are kept.  Exactly one
    of ``bed_roi``/``sofa_roi`` stays non-null: the area the main person lies
    in (bed on a tie).  Invalid geometry raises ``ProposalParseError``.
    """

    limits = limits or YoloRoiLimits()
    unknown = set(payload) - ALLOWED_PROPOSAL_FIELDS
    if unknown:
        raise ProposalParseError("vision API response contains unknown fields")
    bed = _pick_field(payload, "bed_roi", "bed")
    person = _pick_field(payload, "person_roi", "person")
    other = _pick_field(payload, "other_person_roi", "other_person")
    sofa = _pick_field(payload, "sofa_roi", "sofa")
    if not isinstance(person, list) or not person:
        raise ProposalParseError("person_roi is required")
    rois = _normalized_proposal_rois(bed, person, other, limits, sofa)
    confidence = payload.get("confidence", 0.5)
    if not _is_number(confidence) or not (0.0 <= float(confidence) <= 1.0):
        raise ProposalParseError("confidence must be a number within [0, 1]")
    notes = payload.get("notes", "")
    if notes is None:
        notes = ""
    if not isinstance(notes, str):
        raise ProposalParseError("notes must be a string")
    return {
        "bed_roi": rois.bed_roi,
        "sofa_roi": rois.sofa_roi,
        "person_roi": rois.person_roi,
        "other_person_roi": rois.other_person_roi,
        "confidence": float(confidence),
        "notes": notes[:500],
        "effective_area": rois.effective_area,
    }


def parse_proposal_response(
    text: Any,
    grid: "int | str | GridSpec" = 4,
    *,
    limits: YoloRoiLimits | None = None,
) -> Proposal:
    """Parse and validate the model's JSON bed/sofa/person/other proposal."""

    spec = GridSpec.from_value(grid)
    limits = limits or YoloRoiLimits()
    try:
        payload = extract_json_object(text)
    except Exception:
        raise ProposalParseError("vision API response did not contain valid JSON") from None
    if not isinstance(payload, dict):
        raise ProposalParseError("vision API response must be a JSON object")
    unknown = set(payload) - ALLOWED_PROPOSAL_FIELDS
    if unknown:
        raise ProposalParseError("vision API response contains unknown fields")
    bed = _region_from_model(
        _pick_field(payload, "bed_roi", "bed"),
        kind="bed_roi",
        spec=spec,
        required=False,
    )
    person = _region_from_model(
        _pick_field(payload, "person_roi", "person"),
        kind="person_roi",
        spec=spec,
        required=True,
    )
    other = _region_from_model(
        _pick_field(payload, "other_person_roi", "other_person"),
        kind="other_person_roi",
        spec=spec,
        required=False,
    )
    sofa = _region_from_model(
        _pick_field(payload, "sofa_roi", "sofa"),
        kind="sofa_roi",
        spec=spec,
        required=False,
    )
    if bed is None and sofa is None:
        raise ProposalParseError("bed_roi or sofa_roi is required")
    rois = _normalized_proposal_rois(bed, person, other, limits, sofa)
    confidence = payload.get("confidence", 0.5)
    if not _is_number(confidence) or not (0.0 <= float(confidence) <= 1.0):
        raise ProposalParseError("confidence must be a number within [0, 1]")
    notes = payload.get("notes", "")
    if notes is None:
        notes = ""
    if not isinstance(notes, str):
        raise ProposalParseError("notes must be a string")
    return Proposal(
        bed_roi=rois.bed_roi,
        person_roi=rois.person_roi,
        other_person_roi=rois.other_person_roi,
        confidence=float(confidence),
        notes=notes[:500],
        sofa_roi=rois.sofa_roi,
        effective_area=rois.effective_area,
    )


def event_caption_prompt(
    event_types: list[str],
    *,
    start: str | None = None,
    end: str | None = None,
    duration_seconds: float | None = None,
    person_count: int | None = None,
) -> str:
    safe_types = [item for item in event_types if item in {"bed_motion", "other_person", "main_person_leave_area"}]
    types_text = ", ".join(safe_types) if safe_types else "activity"
    prompt = (
        EVENT_CAPTION_PROMPT
        + f" 本地监控检测到的活动类型：{types_text}。"
    )
    if person_count is not None:
        prompt += f" 画面中检测到的人数峰值：{int(person_count)}。"
    if start and end:
        prompt += (
            f" 本事件窗口：{start} 至 {end}；"
            + (
                f"持续约 {float(duration_seconds):.1f} 秒。"
                if duration_seconds is not None
                else "。"
            )
        )
        prompt += (
            " 请概括这个时间窗口内可见的活动过程；"
            "不要猜测采样时间之外的具体动作或人物身份。"
        )
    return prompt


def clip_caption_prompt(
    start_ms: int | None = None,
    end_ms: int | None = None,
    *,
    timezone_label: str = "Asia/Shanghai",
) -> str:
    """Prompt for a clip re-caption, including the full clip interval."""

    prompt = CLIP_CAPTION_PROMPT
    if start_ms is not None or end_ms is not None:
        prompt += (
            f" 片段范围（毫秒）：start_ms={start_ms}, end_ms={end_ms}；"
            f"显示时区={timezone_label}。"
            " 仅根据提供的采样帧描述可见活动，不要猜测未采样时间的动作。"
        )
    return prompt


__all__ = [
    "CAPTION_PROMPT_VERSION",
    "CLIP_CAPTION_PROMPT",
    "EVENT_CAPTION_PROMPT",
    "PROPOSAL_PROMPT_VERSION",
    "Proposal",
    "ProposalParseError",
    "build_proposal_prompt",
    "build_vision_client",
    "encode_grid_frame",
    "event_caption_prompt",
    "normalize_proposal_payload",
    "parse_proposal_response",
]
