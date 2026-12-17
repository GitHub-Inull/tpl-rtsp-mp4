FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=UTC

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY static ./static
# Role-aware health check used by the HEALTHCHECK below and by the Compose
# healthcheck overrides.  It reads APP_ROLE, so one image works for every
# deployment mode:
#   web      -> GET /api/health: HTTP 200 + ok (database, worker, indexer)
#   recorder -> $DATA_DIR/status/recorder.json: fresh heartbeat, online,
#               recording=true, live ffmpeg pid, recent recording write
#   all      -> both of the above
COPY scripts/healthcheck.py ./scripts/

EXPOSE 8080

# Role-aware default health check.  The same tuning is repeated in Compose so
# it is visible next to APP_ROLE.  --timeout must stay above the healthcheck
# script's HTTP timeout (HEALTH_HTTP_TIMEOUT_SECONDS, default 4s).
# NOTE: image build/HEALTHCHECK execution has not been verified in this
# repository revision because no Docker daemon was available; see README
# "未验证项".
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD ["python", "/app/scripts/healthcheck.py"]

STOPSIGNAL SIGTERM

CMD ["python", "-m", "app.entrypoint"]
