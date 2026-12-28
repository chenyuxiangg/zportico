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
       docker pull + 重建容器 /（缺版本目录时从 CI 产物构建）+ 切 releases 软链 + restart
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

## release_dir（zportico 自己）

CI 在推 tag 后把发布包落在部署机（runner 就是这台机器）：

```
/opt/zportico/artifacts/<版本>/portico-release-<版本>.tar.gz   # CI 产出，root 所有
/opt/zportico/releases/<版本>/{VERSION,venv,plugins,dist}      # 部署脚本按需构建
/opt/zportico/current -> releases/<版本>                        # 原子切换
```

```json
"zportico": {
  "project_id": "proj_949ca41f9b884650",
  "kind": "release_dir",
  "releases": "/opt/zportico/releases",
  "current": "/opt/zportico/current",
  "service": "zportico",
  "artifacts": "/opt/zportico/artifacts",
  "python": "/opt/zportico/toolchain/python-3.13.18/bin/python3",
  "pip_index": "https://pypi.tuna.tsinghua.edu.cn/simple",
  "health": "http://127.0.0.1:8787/api/v1/health",
  "health_timeout_s": 240,
  "detach": true,
  "delay_s": 8,
  "self_deploy": true,
  "tag_pattern": "^v[0-9]+\\.[0-9]+\\.[0-9]+$"
}
```

`artifacts` / `python` / `pip_index` 都有与部署机一致的默认值，一般只写
`project_id / kind / releases / current / service / health / detach` 即可。

> `health_timeout_s` 建议给到 240：`systemctl restart` 是优雅停服，浏览器还开着
> 会话 SSE 时旧进程会等到 systemd 的 `TimeoutStopSec`（默认 90s）才被收掉，加上
> 新进程启动，实测一次自部署约 100s。用默认 120s 会在边缘上误判失败。

部署 `v0.1.138` 时脚本做三件事：

1. **准备版本目录**（`releases/<版本>` 不存在或不完整时）：解包 CI 产物到
   `releases/.staging-<版本>` → 核对 `VERSION` → 改名为最终目录 → 在最终路径创建
   venv 并装 wheel。venv 必须在最终路径创建，否则 pip 的 shebang 会指向不存在的
   staging 路径（`update-rollback-host.sh` 踩过）。产物还没出来会直接报错并提示等
   CI；构建失败会清掉半成品，不会留下「看起来已就绪」的目录。
2. **排异步切换**：`systemd-run --on-active delay_s` 跑 `_switch`（切软链 →
   `systemctl restart zportico` → 健康检查，版本必须等于 tag）。调用方不会被自己
   的重启掐断。
3. **失败落状态**：健康检查不过就切回旧版本，并把 `status=rolled_back` / `failed`
   与错误写进状态文件；`deploy_status` 能看到（异步失败不会只留在 journal 里）。

`self_deploy: true` 时工具输出会提示「本次会重启 zportico 自身，当前回合可能中断」；
`delay_s` 默认 8 秒，给调用方留出把工具结果写回会话的时间。部署完用 `deploy_status`
看 `state.status`（`scheduled` / `deployed` / `rolled_back` / `failed`）。

手动预建版本目录（只解包 + 建 venv，不切版本，用来提前验证产物）：

```bash
sudo /opt/zportico/scripts/portico-deploy prepare zportico v0.1.138
```

## 已知边界

- `approval_mode: auto` 时 `requires_approval` 自动放行：审批是操作提示与审计，
  不是硬边界；硬边界是 root 白名单脚本 + 工作令牌授权。
- 部署超时不会自动重试：先用 `deploy_status` 确认线上状态，避免重复重建容器。
- `deploy_docker` 的「已是当前版本」会跳过重建（只做健康检查），要强制重建就换一个 tag。
- 自部署会重启 zportico：`deploy_release` 返回后 `delay_s` 秒服务重启，当前 agent
  回合可能被截断。0.1.138 起 `server.shutdown_timeout_s` 默认 10s，有浏览器 SSE
  也会在 10s 内停服并正常收口；0.1.137 及更早没有这个上限，会等
  `TimeoutStopSec`（默认 90s）后 SIGKILL，所以跨版本第一次部署仍建议
  `health_timeout_s: 240`。重启后用 `deploy_status` 确认 `status`，不要盲目重试。
- `release_dir` 首次部署在部署机上建 venv 并 `pip install`（走 `pip_index`，约 1–2
  分钟），版本目录约 400 MB；旧版本目录不会自动清理，与 `update-rollback-host.sh`
  的行为保持一致（保留最近几版方便回滚）。
