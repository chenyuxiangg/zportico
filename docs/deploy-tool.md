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
