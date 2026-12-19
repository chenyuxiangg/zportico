#!/usr/bin/env bash
# ZPortico 宿主原生发布：解产物 → 建版本目录 → 切软链 → 重启 → 健康与版本核对 → 失败自动回滚。
#
# 用法：在部署机上执行 ./scripts/update-rollback-host.sh <期望版本>（例如 0.1.103 或 v0.1.103）
#
# 版本参数必填：只做健康检查发现不了「产物还没产出、装到上一版」这种失败，
# 必须拿期望版本和 /api/v1/health 返回的 version 比对，不符就回滚并退出非零。
#
# 产物目录约定（CI 产出）：
#   $PORTICO_ROOT/artifacts/<版本>/portico-release-<版本>.tar.gz
#
# 版本目录布局（systemd 的 WorkingDirectory 指向 current 软链）：
#   $PORTICO_ROOT/releases/<版本>/{VERSION,venv,plugins,dist}
set -euo pipefail

ROOT="${PORTICO_ROOT:-/opt/zportico}"
SERVICE="${PORTICO_SERVICE:-zportico}"
HEALTH_URL="${PORTICO_HEALTH_URL:-http://127.0.0.1:8787/api/v1/health}"
PYTHON="${PORTICO_PYTHON:-$ROOT/toolchain/python-3.13.18/bin/python3}"
PIP_INDEX="${PIP_INDEX:-https://pypi.tuna.tsinghua.edu.cn/simple}"
WAIT_SECONDS="${WAIT_SECONDS:-90}"

EXPECTED_VERSION="${1:-${EXPECTED_VERSION:-}}"
EXPECTED_VERSION="${EXPECTED_VERSION#v}"

log() { printf '[zportico] %s\n' "$*"; }

if [ -z "$EXPECTED_VERSION" ]; then
  log "用法：$0 <期望版本>（例如 0.1.103 或 v0.1.103）"
  log "不指定期望版本就无法校验线上版本，脚本不会执行发布。"
  exit 2
fi

TARBALL="$ROOT/artifacts/$EXPECTED_VERSION/portico-release-$EXPECTED_VERSION.tar.gz"
if [ ! -f "$TARBALL" ]; then
  log "找不到产物：$TARBALL"
  log "先让 CI 产出该版本的发布包，再执行发布。"
  exit 2
fi

RELEASES="$ROOT/releases"
REL="$RELEASES/$EXPECTED_VERSION"
STAGE="$RELEASES/.staging-$EXPECTED_VERSION"
CURRENT="$ROOT/current"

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
  printf '%s' "$body" | sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p'
}

# 当前版本目录（回滚点）；`current` 是软链，readlink -f 拿到真实目录。
previous_release() {
  [ -L "$CURRENT" ] || return 0
  readlink -f "$CURRENT" 2>/dev/null || true
}

rollback_to() {
  local target="$1"
  log "回滚到 $target"
  ln -s "$target" "$CURRENT.rollback-tmp"
  mv -Tf "$CURRENT.rollback-tmp" "$CURRENT"
  systemctl restart "$SERVICE" || true
  for _ in $(seq 1 "$WAIT_SECONDS"); do
    if healthy; then
      log "已回滚并恢复健康（$(health_version)）"
      return 0
    fi
    sleep 1
  done
  log "回滚后仍不健康"
  return 1
}

PREV_RELEASE="$(previous_release)"
log "当前版本目录：${PREV_RELEASE:-none}"
log "目标版本：$EXPECTED_VERSION"
log "产物：$TARBALL"

# 1) 解到暂存目录（只解产物）
log "解包产物"
rm -rf "$STAGE"
mkdir -p "$STAGE"
tar -xzf "$TARBALL" -C "$STAGE"

ART_VERSION="$(tr -d '[:space:]' < "$STAGE/VERSION" 2>/dev/null || true)"
if [ "$ART_VERSION" != "$EXPECTED_VERSION" ]; then
  log "产物版本不符：产物写着 ${ART_VERSION:-空}，期望 $EXPECTED_VERSION"
  rm -rf "$STAGE"
  exit 3
fi

# 2) 落版本目录并建 venv
#    venv 必须在**最终路径**里创建：pip 写进脚本的 shebang 是 venv 自己的绝对路径，
#    在暂存目录建好再改名，shebang 会指向不存在的路径，服务起来就报 "bad interpreter"。
log "落版本目录"
rm -rf "$REL"
mkdir -p "$REL"
mv "$STAGE"/* "$REL"/
rmdir "$STAGE"

log "建 venv"
if ! "$PYTHON" -m venv "$REL/venv" \
  || ! "$REL/venv/bin/pip" install --disable-pip-version-check -q --upgrade pip -i "$PIP_INDEX" \
  || ! "$REL/venv/bin/pip" install --disable-pip-version-check -q -i "$PIP_INDEX" "$REL"/portico-*.whl; then
  log "版本目录构建失败，清理 $REL"
  rm -rf "$REL"
  exit 1
fi

# 4) 切软链 + 重启（软链用 rename 换，切换是原子的）
log "切 current 并重启 $SERVICE"
ln -s "$REL" "$CURRENT.new"
mv -Tf "$CURRENT.new" "$CURRENT"
if ! systemctl restart "$SERVICE"; then
  log "服务重启失败"
  if [ -n "$PREV_RELEASE" ]; then
    rollback_to "$PREV_RELEASE"
  fi
  exit 1
fi

# 5) 健康检查
for _ in $(seq 1 "$WAIT_SECONDS"); do
  if healthy; then
    break
  fi
  sleep 1
done

if ! healthy; then
  log "健康检查失败"
  if [ -n "$PREV_RELEASE" ]; then
    rollback_to "$PREV_RELEASE"
  fi
  exit 1
fi

ACTUAL_VERSION="$(health_version)"
log "线上版本：${ACTUAL_VERSION:-unknown}"
if [ "$ACTUAL_VERSION" != "$EXPECTED_VERSION" ]; then
  log "版本不符：期望 $EXPECTED_VERSION，实际 ${ACTUAL_VERSION:-unknown}"
  if [ -n "$PREV_RELEASE" ]; then
    rollback_to "$PREV_RELEASE"
  fi
  exit 1
fi

log "发布完成（版本 $ACTUAL_VERSION）"
