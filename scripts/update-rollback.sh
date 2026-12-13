#!/usr/bin/env bash
# ZPortico 宿主机发布：pull → up → 健康检查 → 版本校验；失败或版本不符自动回滚。
# 用法：在部署目录执行 ./scripts/update-rollback.sh <期望版本>（例如 0.1.62 或 v0.1.62）
#
# 版本参数是必填的：只做健康检查发现不了「CI 还没推完，pull 到上一版」这种失败，
# 必须拿期望版本和 /api/v1/health 返回的 version 对比，不符就回滚并退出非零。
set -euo pipefail

cd "$(dirname "$0")/.."
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8787/api/v1/health}"
CONTAINER="${CONTAINER:-zportico}"
WAIT_SECONDS="${WAIT_SECONDS:-90}"
EXPECTED_VERSION="${1:-${EXPECTED_VERSION:-}}"
EXPECTED_VERSION="${EXPECTED_VERSION#v}"

log() { printf '[zportico] %s\n' "$*"; }

if [ -z "$EXPECTED_VERSION" ]; then
  log "用法：$0 <期望版本>（例如 0.1.62 或 v0.1.62）"
  log "不指定期望版本就无法校验线上版本，脚本不会执行发布。"
  exit 2
fi

health_body() { curl -fsS --max-time 3 "$HEALTH_URL" 2>/dev/null || true; }
healthy() { [ -n "$(health_body)" ]; }

health_version() {
  local body
  body="$(health_body)"
  [ -n "$body" ] || return 0
  if command -v python3 >/dev/null 2>&1; then
    if printf '%s' "$body" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("version",""))' 2>/dev/null; then
      return 0
    fi
  fi
  # 没有 python3（或 JSON 解析失败）时退化为文本匹配
  printf '%s' "$body" | sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p'
}

PREV_IMAGE_ID="$(docker inspect -f '{{.Image}}' "$CONTAINER" 2>/dev/null || true)"
IMAGE_REF="$(docker compose config --images | head -n 1)"

log "previous image: ${PREV_IMAGE_ID:-none}"
log "target image:   ${IMAGE_REF:-unknown}"
log "expected version: ${EXPECTED_VERSION}"
[ -n "$PREV_IMAGE_ID" ] && printf '%s\n' "$PREV_IMAGE_ID" > .last-image-id

rollback() {
  if [ -z "$PREV_IMAGE_ID" ] || [ -z "$IMAGE_REF" ]; then
    log "no previous image; leaving container for inspection"
    exit 1
  fi
  log "rolling back to previous image ${PREV_IMAGE_ID}"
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
}

log "pulling image"
docker compose pull
log "starting"
docker compose up -d

for _ in $(seq 1 "$WAIT_SECONDS"); do
  if healthy; then
    break
  fi
  sleep 1
done

if ! healthy; then
  log "health check failed; rolling back"
  rollback
fi

ACTUAL_VERSION="$(health_version)"
log "deployed app version: ${ACTUAL_VERSION:-unknown}"
if [ "$ACTUAL_VERSION" != "$EXPECTED_VERSION" ]; then
  log "version mismatch: expected ${EXPECTED_VERSION}, got ${ACTUAL_VERSION:-unknown}; rolling back"
  rollback
fi

log "healthy (app version ${ACTUAL_VERSION})"
