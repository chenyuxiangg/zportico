#!/usr/bin/env bash
# ZPortico 宿主机发布：pull → up → 健康检查；失败自动回滚到发布前镜像。
# 用法：在部署目录执行 ./update-rollback.sh
set -euo pipefail

cd "$(dirname "$0")/.."
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8787/api/v1/health}"
CONTAINER="${CONTAINER:-zportico}"
WAIT_SECONDS="${WAIT_SECONDS:-90}"
PREV_IMAGE_ID="$(docker inspect -f '{{.Image}}' "$CONTAINER" 2>/dev/null || true)"
IMAGE_REF="$(docker compose config --images | head -n 1)"

log() { printf '[zportico] %s\n' "$*"; }
healthy() { curl -fsS --max-time 3 "$HEALTH_URL" >/dev/null 2>&1; }

log "previous image: ${PREV_IMAGE_ID:-none}"
log "target image:   ${IMAGE_REF:-unknown}"
[ -n "$PREV_IMAGE_ID" ] && printf '%s\n' "$PREV_IMAGE_ID" > .last-image-id

log "pulling image"
docker compose pull
log "starting"
docker compose up -d

for _ in $(seq 1 "$WAIT_SECONDS"); do
  if healthy; then
    log "healthy"
    exit 0
  fi
  sleep 1
done

log "health check failed; rolling back"
if [ -z "$PREV_IMAGE_ID" ] || [ -z "$IMAGE_REF" ]; then
  log "no previous image; leaving container for inspection"
  exit 1
fi
docker tag "$PREV_IMAGE_ID" "$IMAGE_REF"
docker compose up -d --force-recreate
for _ in $(seq 1 "$WAIT_SECONDS"); do
  if healthy; then
    log "rolled back and healthy (${PREV_IMAGE_ID})"
    exit 1
  fi
  sleep 1
done
log "rollback also unhealthy"
exit 1
