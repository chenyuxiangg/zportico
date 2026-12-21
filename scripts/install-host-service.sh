#!/usr/bin/env bash
# 宿主原生实例的安装/修复脚本（容器退役后的形态）。
#
# 一次性把「服务账号 / git 身份 / 工作区属主 / systemd 单元 / 审批模式」对齐，
# 幂等可重复执行。之所以写成脚本而不是留成文档步骤：这三个坑（漏配 git 身份、
# .git 里混进别的属主的文件、审批模式被改回 auto）都曾在线上真实发生过，
# 而文档步骤正是它们当初漏掉的地方。
#
# 用法（在这台部署机上、以 root 执行）：
#   bash scripts/install-host-service.sh \
#     --config /opt/zportico/config/portico.yaml \
#     --workspaces /workspaces \
#     --unit /etc/systemd/system/zportico.service
set -euo pipefail

CONFIG="/opt/zportico/config/portico.yaml"
WORKSPACES="/workspaces"
UNIT="/etc/systemd/system/zportico.service"
SERVICE_USER="portico"
GIT_NAME="ZPortico Agent"
GIT_EMAIL="zportico-agent@localhost"

log() { printf '[install] %s\n' "$*"; }
die() { printf '[install] 错误：%s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --config) CONFIG="${2:?--config 需要值}"; shift 2 ;;
    --workspaces) WORKSPACES="${2:?--workspaces 需要值}"; shift 2 ;;
    --unit) UNIT="${2:?--unit 需要值}"; shift 2 ;;
    --service-user) SERVICE_USER="${2:?--service-user 需要值}"; shift 2 ;;
    *) die "未知参数：$1" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || die "需要 root（要写 systemd 单元与系统级 git 配置）"
[ -f "$CONFIG" ] || die "配置文件不存在：$CONFIG"
[ -d "$WORKSPACES" ] || die "工作区目录不存在：$WORKSPACES"

# ---------- 1) 服务账号 ----------
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
  log "创建服务账号 $SERVICE_USER"
  useradd --create-home --shell /bin/bash "$SERVICE_USER"
else
  log "服务账号 $SERVICE_USER 已存在"
fi

# ---------- 2) 系统级 git 身份 ----------
# 容器镜像里是 `git config --system user.name/email`（见 Dockerfile）；宿主原生
# 少了这一步，git 就报 `Author identity unknown`，agent 提交不了。
log "写入系统级 git 身份：$GIT_NAME <$GIT_EMAIL>"
git config --system user.name "$GIT_NAME"
git config --system user.email "$GIT_EMAIL"

# safe.directory：服务账号自己拥有仓库时用不到；这条是给「用别的账号（如 root）
# 操作这些仓库」的人用的。git 2.35.3 之前不认通配符（只当字面量路径），
# 所以通配符与逐条路径都登记：老版本靠逐条，新版本靠通配符覆盖新建的 worktree。
# 重复执行不追加重复项。
ensure_safe_directory() {
  if ! git config --system --get-all safe.directory | grep -Fxq "$1"; then
    git config --system --add safe.directory "$1"
  fi
}
log "登记 safe.directory"
ensure_safe_directory '*'
for repo in "$WORKSPACES"/*/; do
  [ -d "$repo" ] || continue
  [ -e "$repo/.git" ] || continue
  ensure_safe_directory "${repo%/}"
  for wt in "$repo".ade/worktrees/*/; do
    [ -d "$wt" ] || continue
    ensure_safe_directory "${wt%/}"
  done
done

# ---------- 3) 工作区属主 ----------
# 容器时代 git 以 root 跑，.git 里会留下 root 属主的对象目录；宿主上服务账号
# 就写不动它们，git add 直接报 "insufficient permission for adding an object"。
log "把工作区属主对齐到 $SERVICE_USER"
chown -R "$SERVICE_USER":"$SERVICE_USER" "$WORKSPACES"

# ---------- 4) systemd 单元 ----------
if [ -f "deploy/zportico.service" ]; then
  log "安装 systemd 单元 $UNIT"
  install -m 0644 deploy/zportico.service "$UNIT"
elif [ -f "$UNIT" ]; then
  log "仓库里没有 deploy/zportico.service，保留现有单元 $UNIT"
else
  die "既没有 deploy/zportico.service，也没有 $UNIT"
fi
systemctl daemon-reload

# ---------- 5) 审批模式 ----------
# auto = 所有工具不经人工确认直接执行；宿主原生下等于「直接在真实机器上动手」。
# 这项曾经被改回 auto 又忘了改回来，所以这里检查并纠正。
mode="$(sed -n 's/^[[:space:]]*approval_mode:[[:space:]]*\([^[:space:]#]*\).*/\1/p' "$CONFIG" | head -1 | tr -d '"'"'"'')"
if [ "$mode" != "manual" ]; then
  log "审批模式是 ${mode:-（未配置）}，改成 manual"
  cp -p "$CONFIG" "$CONFIG.bak-install"
  sed -i.bak 's/^\([[:space:]]*approval_mode:[[:space:]]*\)[^[:space:]#]*\(.*\)$/\1manual\2/' "$CONFIG"
  rm -f "$CONFIG.bak"
else
  log "审批模式已是 manual"
fi

# ---------- 6) 重启与健康检查 ----------
log "重启服务 zportico"
systemctl restart zportico
# 启动要十几秒（插件发现 + 目录刷新），固定 sleep 会误报成没起来，这里轮询等它。
port="$(sed -n 's/^[[:space:]]*port:[[:space:]]*\([0-9]*\).*/\1/p' "$CONFIG" | head -1)"
port="${port:-8787}"
health=""
if command -v curl >/dev/null 2>&1; then
  waited=0
  while [ "$waited" -lt 60 ]; do
    health="$(curl -s -m 3 "http://127.0.0.1:${port}/api/v1/health" || true)"
    [ -n "$health" ] && break
    sleep 2
    waited=$((waited + 2))
  done
  if [ -n "$health" ]; then
    log "健康检查通过：${health}"
  else
    log "健康检查超时（${port} 端口 60 秒内无响应），请看 journalctl -u zportico"
  fi
fi
log "完成。git 身份：$(git config --system user.name) <$(git config --system user.email)>"
