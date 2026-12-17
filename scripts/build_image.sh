#!/usr/bin/env sh
set -eu

IMAGE_REPO="${IMAGE_REPO:-ghcr.io/github-inull/tpl-rtsp-mp4}"
IMAGE_TAG="${IMAGE_TAG:-latest}"
docker build --platform linux/amd64 -t "${IMAGE_REPO}:${IMAGE_TAG}" .
printf 'Built %s:%s\n' "$IMAGE_REPO" "$IMAGE_TAG"
