#!/usr/bin/env sh
set -eu

IMAGE_TAG="${IMAGE_TAG:-tpl-rtsp-mp4:latest}"
docker build --platform linux/amd64 -t "$IMAGE_TAG" .
printf 'Built %s\n' "$IMAGE_TAG"
