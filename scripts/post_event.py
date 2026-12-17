#!/usr/bin/env python3
"""Reference client for POST /api/events.

The external detector/caption service uses this endpoint to send detection
results that already contain a caption produced by the external VLM/caption
API.  This image never calls that API itself.

Fields are only sent when supplied, so the same client can be used for partial
updates: posting the same ``--event-id`` with only ``--caption-json`` (or only
``--model`` / ``--prompt-version``) updates those fields without clearing the
others.  ``--start`` and ``--end`` are still required by the API on every
request; pass the event's current (or corrected) times.  Changing the times
increments the event revision and regenerates its clip.
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
import uuid
import urllib.error
import urllib.request
from pathlib import Path


def _parse_caption_json(raw: str):
    """Parse a JSON string, or read JSON from a file when given ``@path``."""
    text = raw
    if raw.startswith("@"):
        try:
            text = Path(raw[1:]).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"cannot read --caption-json file: {exc}") from exc
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ValueError(f"--caption-json is not valid JSON: {exc}") from exc


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Send a detection/caption event to POST /api/events (reference client).",
    )
    parser.add_argument("--server", default="http://127.0.0.1:8080")
    parser.add_argument("--token", default="")
    parser.add_argument("--camera", default="camera1")
    parser.add_argument("--event-id", default="", help="idempotency key; generated when omitted")
    parser.add_argument("--start", required=True, help="ISO-8601 or epoch ms")
    parser.add_argument("--end", required=True, help="ISO-8601 or epoch ms")
    parser.add_argument("--caption", default=None, help="caption text; omitted fields are not sent")
    parser.add_argument(
        "--caption-json",
        default=None,
        help="structured caption as a JSON string, or @PATH to read a JSON file",
    )
    parser.add_argument("--model", default=None)
    parser.add_argument("--prompt-version", default=None)
    parser.add_argument("--person-count", type=int, default=None)
    parser.add_argument("--confidence", type=float, default=None)
    parser.add_argument("--thumbnail", type=Path, default=None)
    parser.add_argument("--source", default="external-detector")
    args = parser.parse_args()

    payload: dict[str, object] = {
        "event_id": args.event_id or str(uuid.uuid4()),
        "camera_id": args.camera,
        "start": args.start,
        "end": args.end,
        "source": args.source,
    }
    # Only include supplied fields so a caption_json-only update cannot clear
    # caption/model/prompt_version (and vice versa).
    if args.caption is not None:
        payload["caption"] = args.caption
    if args.caption_json is not None:
        try:
            payload["caption_json"] = _parse_caption_json(args.caption_json)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    if args.model is not None:
        payload["model"] = args.model
    if args.prompt_version is not None:
        payload["prompt_version"] = args.prompt_version
    if args.person_count is not None:
        payload["person_count"] = args.person_count
    if args.confidence is not None:
        payload["confidence"] = args.confidence
    if args.thumbnail:
        try:
            payload["thumbnail_base64"] = base64.b64encode(args.thumbnail.read_bytes()).decode("ascii")
        except OSError as exc:
            print(f"cannot read --thumbnail file: {exc}", file=sys.stderr)
            return 2

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"
    req = urllib.request.Request(
        args.server.rstrip("/") + "/api/events",
        data=data,
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            print(response.status)
            print(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(exc.code)
        print(exc.read().decode("utf-8", errors="replace"))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
