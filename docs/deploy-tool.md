# 部署工具（ops.deploy）

给 agent 一个**受控**的「部署已发布版本」能力，补齐 `git_merge → git_push_main →
git_tag` 之后的最后一步。设计目标是项目无关：riscv-sim 只是第一个 target。

## 分层

```
模型 ── deploy_release(tag) ──> ops.deploy 插件（按 session.project_id 找 target）
                                     │ sudo -n（只此一条命令）
                                     ▼
                    /opt/zportico/scripts/portico-deploy（root 所有）
                                     │ 读 /etc/portico-deploy.json 白名单
                                     ▼
                 docker pull + 重建容器 / 切 releases 软链 + restart
                                     │
                                     ▼
                          健康检查失败 → 自动回滚
```

模型和前端都**不能**决定：部署哪个项目、用哪个镜像、跑哪条命令。`tag` 是唯一入参，
而且要被 target 的 `tag_pattern` 与 root 侧脚本各校验一次。

## 配置

1. 白名单：`/etc/portico-deploy.json`（root:root 0644，模板见
   `deploy/portico-deploy.example.json`）。`project_id` 是会话所属项目的 id，
   可在 `projects` 表或项目页看到。
2. 插件：`portico.yaml`

```yaml
plugins:
  ops.deploy:
    config:
      enabled: true
      script: /opt/zportico/scripts/portico-deploy
      targets_file: /etc/portico-deploy.json
      use_sudo: true
      timeout_s: 900
```

3. sudoers：`deploy/sudoers.portico-deploy` → `/etc/sudoers.d/portico-deploy`（0440），
   `visudo -c` 校验。
4. 脚本与密钥文件都 root 所有：

```bash
install -o root -g root -m 0755 deploy/portico-deploy /opt/zportico/scripts/portico-deploy
install -o root -g root -m 0644 deploy/portico-deploy.example.json /etc/portico-deploy.json
install -o root -g root -m 0644 deploy/sudoers.portico-deploy /etc/sudoers.d/portico-deploy
chmod 0440 /etc/sudoers.d/portico-deploy
install -o root -g root -m 0600 /dev/null /opt/zportico/config/sim.env   # 令牌文件，别让 agent 读
```

> 白名单**必须** root 所有：如果 portico 账号能改它，等于把「部署哪个容器」交回给
> agent，sudo 单脚本这层就失效了。

## 工具

| 工具 | 作用 |
| --- | --- |
| `deploy_release(tag, dry_run?)` | 部署一个已发布 tag；`dry_run` 只打印计划 |
| `deploy_status` | 上一次部署的 tag / 容器状态 / 健康检查 |
| `deploy_rollback` | 回到上一版（保留的旧容器或旧 release 目录） |

三个工具都 `requires_approval=True`。注意 `agent.approval_mode: auto` 会自动放行，
要真审批就配 `manual`（或 `partition` + 白名单，别把 `deploy_*` 放进去）。

## kind

- `docker`：`pull image:tag` → 旧容器改名 `<container>-prev` → `run` 新镜像 →
  健康检查 → 失败自动把旧容器换回来。适合 riscv-sim 这类单容器服务。
- `release_dir`：把 `current` 软链切到 `releases/<version>` → `systemctl restart` →
  健康检查（可用 `expect_version` 校验 `/health` 里的版本）→ 失败切回。
  默认 `detach: true`：用 `systemd-run --on-active 2` 异步执行，避免部署 portico
  自己时把正在调用工具的进程一起重启掉；部署完用 `deploy_status` 看结果。

## 失败语义

- 白名单里没有项目 / 配了多个 target：直接拒绝，不猜。
- 同一 target 并发部署：`flock` 拿不到就报「正在进行」，不排队。
- 健康检查不过：回滚旧版本并返回失败原因；状态文件会记 `rolled_back`。
- `deploy_release` 超时：不会盲目重试，提示先用 `deploy_status` 确认（线上可能仍在执行）。

## 回滚

```bash
sudo /opt/zportico/scripts/portico-deploy status riscv_sim
sudo /opt/zportico/scripts/portico-deploy rollback riscv_sim
```

状态文件：`/opt/zportico/artifacts/deploy/<target>.json`。

## 两个容易踩的权限前提（实测踩过）

### 1) systemd 硬化会挡住 sudo

端口服务如果按仓库里的 `zportico.service` 跑，`NoNewPrivileges=true` 会让
`sudo` 直接报 "The no new privileges flag is set"。另外 **`RestrictSUIDSGID=true`
会隐式把进程的 `NoNewPrivs` 置 1**——只关 `NoNewPrivileges` 不够。用 drop-in：

```ini
# /etc/systemd/system/zportico.service.d/10-deploy-sudo.conf
[Service]
NoNewPrivileges=false
RestrictSUIDSGID=false
```

```bash
systemctl daemon-reload && systemctl restart zportico
grep NoNewPrivs /proc/$(systemctl show -p MainPID --value zportico)/status   # 应为 0
```

其余硬化（`ProtectSystem=strict` / `ProtectHome=read-only` / `PrivateTmp` /
只读根）保持不变。注意 `ProtectSystem=strict` 下 `/run/lock` 也是只读的，所以脚本
的锁文件放在 `/opt/zportico/artifacts/deploy/locks/`（`ReadWritePaths` 已覆盖）。

### 2) 工作令牌的工具白名单会过滤掉 deploy_*

会话绑定工作令牌时（`auth.worktoken`），`filter_tools` 只放行令牌
`grants.tools.allow` 里的工具。新装的 `deploy_release / deploy_status /
deploy_rollback` 默认不在旧令牌里，表现为「模型说没有部署工具」。

在令牌编辑里把三个工具加进 allow（API：`PUT /api/v1/work-tokens/{id}`，body
带完整 `grants` 和 `expected_version`），或直接给该项目的令牌补上。授权是显式的：
不要为了省事把 `deploy_*` 塞进全局 `enforced_allowlist`。

## release_dir（zportico 自己）示例

```json
"zportico": {
  "project_id": "proj_949ca41f9b884650",
  "kind": "release_dir",
  "releases": "/opt/zportico/releases",
  "current": "/opt/zportico/current",
  "service": "zportico",
  "health": "http://127.0.0.1:8787/api/v1/health",
  "expect_version": true,
  "detach": true,
  "tag_pattern": "^v[0-9]+\\.[0-9]+\\.[0-9]+$"
}
```

`detach: true` 时工具只负责 `systemd-run` 排一个 2 秒后的 oneshot；真正的切软链 +
restart 在 portico 重启后由 transient unit 完成（`_switch` 子命令），所以调用方不会
被自己重启掐断。部署完用 `deploy_status` 看 `state.status`（`deployed` / `failed`）。

## 已知边界

- `approval_mode: auto` 时 `requires_approval` 自动放行：审批是操作提示与审计，
  不是硬边界；硬边界是 root 白名单脚本 + 工作令牌授权。
- 部署超时不会自动重试：先用 `deploy_status` 确认线上状态，避免重复重建容器。
- `deploy_docker` 的「已是当前版本」会跳过重建（只做健康检查），要强制重建就换一个 tag。
