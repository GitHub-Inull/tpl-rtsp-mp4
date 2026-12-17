#!/usr/bin/env sh
# Pull the latest GHCR image built from Git main and recreate the containers.
#
# Run this from a NAS cron job, for example:
#   0 4 * * * cd /mnt/pool/apps/tpl-rtsp-mp4 && /bin/sh scripts/auto-update.sh
#
# It intentionally updates the Docker images, not a Git checkout on the NAS:
# GitHub Actions builds and pushes ghcr.io/<owner>/tpl-rtsp-mp4:latest on every
# push to main. Set IMAGE_TAG in .env to a commit SHA for a controlled rollback.
set -eu

cd "$(dirname "$0")/.."

# Avoid overlapping cron runs when available. If flock is missing on the
# host, continue without a lock; a daily update has no realistic overlap.
if command -v flock >/dev/null 2>&1; then
  LOCK_FILE="${TMPDIR:-/tmp}/tpl-rtsp-mp4-update.lock"
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) another update is already running; skipping"
    exit 0
  fi
fi

echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) pulling GHCR images"
docker compose pull

echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) recreating containers"
docker compose up -d

# The previous :latest image becomes dangling after a pull. Remove only
# dangling images; tagged images such as a pinned SHA remain available.
docker image prune -f >/dev/null 2>&1 || true

echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) update complete"
