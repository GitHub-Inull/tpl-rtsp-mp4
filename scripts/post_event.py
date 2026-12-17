#!/usr/bin/env python3
"""Reference client for POST /api/events.

The external detector/caption service uses this endpoint to send detection
results that already contain a caption produced by the VLM API.
"""
from __future__ import annotations

import argparse
import base64
import json
import uuid
import urllib.error
import urllib.request
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", default="http://127.0.0.1:8080")
    parser.add_argument("--token", default="")
    parser.add_argument("--camera", default="camera1")
    parser.add_argument("--event-id", default="")
    parser.add_argument("--start", required=True, help="ISO-8601 or epoch ms")
    parser.add_argument("--end", required=True, help="ISO-8601 or epoch ms")
    parser.add_argument("--caption", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--person-count", type=int, default=None)
    parser.add_argument("--confidence", type=float, default=None)
    parser.add_argument("--thumbnail", type=Path, default=None)
    parser.add_argument("--source", default="external-detector")
    args = parser.parse_args()

    payload = {
        "event_id": args.event_id or str(uuid.uuid4()),
        "camera_id": args.camera,
        "start": args.start,
        "end": args.end,
        "caption": args.caption,
        "model": args.model or None,
        "person_count": args.person_count,
        "confidence": args.confidence,
        "source": args.source,
    }
    if args.thumbnail:
        payload["thumbnail_base64"] = base64.b64encode(args.thumbnail.read_bytes()).decode("ascii")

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
