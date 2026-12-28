#!/usr/bin/env bash
# 临时热修：等线上没有在跑的回合，重启 zportico 让 api_v1 的同步流修复生效，
# 然后量一次 CPU，确认不再空转。修复内容与仓库提交 608d6be 完全一致。
set -u
LOG=/opt/zportico/hotfix-20261227-sync-busy-loop/restart.log
DB=/opt/zportico/data/api_v1.db
log() { echo "[$(date -u +%FT%TZ)] $*" | tee -a "$LOG"; }

idle_seconds() {
python3 - "$DB" <<'PY' 2>/dev/null || echo -1
import sqlite3, sys, datetime
con = sqlite3.connect("file:%s?mode=ro" % sys.argv[1], uri=True, timeout=5)
row = con.execute("SELECT MAX(created_at) FROM session_events").fetchone()
if not row or not row[0]:
    print(999999); raise SystemExit
last = datetime.datetime.fromisoformat(row[0])
now = datetime.datetime.now(datetime.timezone.utc)
print(int((now - last).total_seconds()))
PY
}

log "开始等待线上空闲（要求最近 90 秒没有新事件，最多等 30 分钟；绝不打断在跑的回合）"
idle_ok=0
for i in $(seq 1 90); do
  idle=$(idle_seconds)
  if [ "$idle" = "-1" ]; then log "读库失败，稍后重试"; sleep 20; continue; fi
  if [ "$idle" -ge 90 ]; then
    log "已空闲 ${idle}s，开始重启"
    idle_ok=1
    break
  fi
  [ $((i % 5)) -eq 0 ] && log "仍在跑（空闲 ${idle}s），继续等"
  sleep 20
done
if [ "$idle_ok" != 1 ]; then
  log "等满 30 分钟仍不空闲，放弃本次重启（不打在跑的回合）；稍后手动执行本脚本即可"
  log "DONE-SKIPPED"
  exit 0
fi

before=$(systemctl show -p MainPID --value zportico)
log "重启前 MainPID=${before}，CPU 时间=$(awk '{print $14+$15}' /proc/$before/stat 2>/dev/null) clock ticks"
systemctl restart zportico || { log "重启命令失败"; exit 1; }

for i in $(seq 1 60); do
  if curl -fsS --max-time 2 localhost:8787/api/v1/health >/dev/null 2>&1; then
    log "健康检查通过（第 ${i} 秒）：$(curl -fsS localhost:8787/api/v1/health)"
    break
  fi
  sleep 1
done
grep -q '"status":"ok"' <(curl -fsS --max-time 3 localhost:8787/api/v1/health) || { log "健康检查失败"; exit 1; }

new=$(systemctl show -p MainPID --value zportico)
sleep 2
t1=$(awk '{print $14+$15}' /proc/$new/stat)
sleep 20
t2=$(awk '{print $14+$15}' /proc/$new/stat)
hz=$(getconf CLK_TCK)
log "重启后 MainPID=${new}，20 秒内 CPU 时间增量=$((t2-t1)) ticks（约 $(( (t2-t1)*100/hz/20 ))% 单核）"
log "进程总 CPU 时间：$(ps -o time= -p $new)"
log "DONE"
