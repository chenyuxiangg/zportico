# 灰度试用实例（HLCC）运行手册

> 用途：在**不合并 main、不动线上 8787** 的前提下，用本分支（`feat/compaction-hot-layer`）跑一批真实会话，
> 验证热度分层压缩、摘要热前缀、压缩事务事件与 `recall` 在真实模型上的表现。
> 宿主与线上同一台机器，但根目录、数据、工作区、端口、systemd 服务全部独立。

## 1. 它是什么

| 项 | 线上（prod） | 试用（trial） |
|---|---|---|
| 服务 | `zportico.service` | `zportico-trial.service` |
| 端口 | `0.0.0.0:8787` | `127.0.0.1:8788`（只回环） |
| 代码 | `/opt/zportico/releases/<版本>`（发布产物） | `/opt/zportico-trial/src`（分支源码 checkout） |
| 数据 | `/opt/zportico/data` | `/opt/zportico-trial/data`（独立 SQLite，互不可见） |
| 工作区 | `/workspaces` | `/opt/zportico-trial/workspaces`（`zportico` 本地克隆） |
| 依赖 / 前端 | 发布包自带 | 复用线上 venv `/opt/zportico/current/venv` 与前端 `/opt/zportico/current/dist` |
| 模型与密钥 | `/opt/zportico/config/models.yaml`、`data/secrets.yaml` | 只读复用（试用实例不写这两处） |

代码为什么能跑：`ExecStart` 用线上 venv 的 `portico`，但 `Environment=PYTHONPATH=/opt/zportico-trial/current/src`
让 `import portico` 命中分支源码（`/opt/zportico-trial/current` 软链到 `src`）。所以**没有构建产物、没有新 venv**，
改分支后同步文件并 `systemctl restart zportico-trial` 即可。

## 2. 怎么访问

```bash
ssh -N -L 8788:127.0.0.1:8788 ali_hy
# 浏览器打开 http://127.0.0.1:8788
```

- 登录密码与线上相同（`/opt/zportico/.env` 的 `PORTICO_AUTH_PASSWORD`，经 `/opt/zportico-trial/config/trial.env` 注入）。
- 端口只监听回环：阿里云安全组就算放开 8788 也连不上，必须走隧道（这是有意的）。
- 若想直连公网：把安全组开 8788，再把 `/opt/zportico-trial/config/portico.yaml` 的 `server.host` 改回 `0.0.0.0` 并重启。

## 3. 验证清单（按顺序看）

1. **正常一轮**：新建会话 → 选工作区 `zportico`（试用副本）→ 发一句话，确认能正常流式返回。
2. **压缩事务**：任意多轮会话到压缩触发后，查事件流：
   ```bash
   curl -s -b <cookie> "http://127.0.0.1:8788/api/v1/sessions/<sid>/events" \
     | python3 -c 'import json,sys; print([e["type"] for e in json.load(sys.stdin)["items"]])'
   ```
   应看到成对的 `context.compaction.start` / `.end`（`status=ok`），以及 `context.compacted`；
   **没压成的检查不留事件**（skipped 直接丢弃，避免 342 回合 684 条噪声）。
3. **分层留痕**：`turn.context` 的 `compactions[].layers` 里应有
   `pins` / `pin_tokens` / `handles` / `dedup` / `summary_replay` / `ledger_chars`。
   `summary_replay=true` 表示摘要请求走了热前缀；`ledger_chars>0` 表示决策账本注入了 checkpoint。
4. **句柄 + recall**：会话里出现过工具调用后，被淘汰的结果会在 checkpoint 里留下
   `- <path> Lx-y · crc … · 原调用 call_xxx（recall(call_id=…) 可原样取回）`；
   让模型 `recall` 一次，应拿回当时的原文（不是当前文件内容）。
5. **成本**：`/opt/zportico-trial/data/portico.db` 的 `usage_events` 看 `cached_tokens` 占比；
   线上同模型对比时看窗口期内的中位数，而不是单轮。

## 4. 常用命令

```bash
systemctl status zportico-trial --no-pager
systemctl restart zportico-trial          # 改完分支源码 / 配置后
journalctl -u zportico-trial -n 80 --no-pager | grep -E "压缩|摘要|compaction"

# 健康检查（版本 + 插件数；试用应比线上多一个 tools.recall）
curl -s http://127.0.0.1:8788/api/v1/health
curl -s http://127.0.0.1:8787/api/v1/health

# 数据位置
ls /opt/zportico-trial/data          # api_v1.db / portico.db / agent_state.db …
ls /opt/zportico-trial/workspaces    # 试用工作区（自带 zportico 克隆）

# 重置试用数据（保留备份，便于事后查事件）
systemctl stop zportico-trial
mv /opt/zportico-trial/data /opt/zportico-trial/data-backup-$(date +%Y%m%d)
install -d -o portico -g portico /opt/zportico-trial/data
# 关键：secrets.yaml 在 data 目录里，重置后必须重新放回去，否则所有厂商都会被跳过
install -m 600 -o portico -g portico /opt/zportico/data/secrets.yaml /opt/zportico-trial/data/secrets.yaml
systemctl start zportico-trial
```

## 5. 临时放大压缩频率（只用于验证）

想在不制造十万 token 会话的情况下验证压缩链路，可临时把窗口压小（**验证完必须恢复**）：

```bash
cp /opt/zportico-trial/config/portico.yaml /tmp/trial-portico.yaml.bak
python3 - <<'PY'
import yaml, pathlib
p = pathlib.Path('/opt/zportico-trial/config/portico.yaml')
cfg = yaml.safe_load(p.read_text())
cfg.setdefault('plugins', {})['context.compaction'] = {
    'config': {'context_windows': {'minimax/MiniMax-M4': 9000}}
}
p.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True))
PY
systemctl restart zportico-trial
# 连发 3~4 条长消息 → 事件流里应出现 context.compaction.ok
cp /tmp/trial-portico.yaml.bak /opt/zportico-trial/config/portico.yaml
systemctl restart zportico-trial
```

窗口键是 `<provider>/<model>`（从 `turn.context` 的 `deployment` 看实际路由，例如 `minimax/MiniMax-M4`）。

## 6. 回滚与收尾

```bash
# 停用但保留数据，便于复查
systemctl stop zportico-trial
systemctl disable zportico-trial

# 彻底收掉（确认不再需要试用数据）
systemctl disable --now zportico-trial
rm /etc/systemd/system/zportico-trial.service && systemctl daemon-reload
rm -rf /opt/zportico-trial
```

线上不受影响：试用实例没有任何指向 `/opt/zportico/data`、`/workspaces` 的写路径，
`ReadWritePaths` 只放开了 `/opt/zportico-trial/{data,config,workspaces}`。

## 7. 灰度通过之后

1. 合并分支（`git merge --no-ff`，按仓库纪律走）；
2. `python3 scripts/bump-version.py` 升版本（唯一来源 `src/portico/version.py`）；
3. 走正常发布（CI 构建镜像 / 宿主产物），**试用实例不参与发布**；
4. 发布后停用或删除试用实例，避免两个实例抢同一份模型的额度。

## 8. 已知差异与限制

- 试用实例现在用自己的前端产物（`/opt/zportico-trial/dist`，随分支构建）：轨迹页的每个轮次底部多一行「压缩」，
  可展开看每次压缩的 trigger / before→after / 裁留数 / 窗口与来源 / 摘要字数 / HLCC 的 layers（pins、handles、dedup、热前缀）；
- 试用工作区是本机克隆，不是线上 `/workspaces/zportico`，不会产生会话 worktree 冲突；
- 试用实例的 `approval_mode` 与线上一致（`auto`），工具调用不弹确认；
- 重启会丢内存里的 compaction start 缓冲（只影响未落库的“检查过、没压”记录，符合预期）。
