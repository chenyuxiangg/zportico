# CI：tag 触发 self-hosted runner，构建并推送 ACR

仓库使用 GitHub Actions，但 **runner 运行在 `ali_hy`**（cn-heyuan），构建与推送都走同地域
**VPC 端点**，不再从 GitHub 美国机房跨境上传镜像。

```
git push tag
  → GitHub Actions（只负责调度）
  → ali_hy self-hosted runner
      → git fetch tag（GITHUB_TOKEN）
      → docker build --provenance=false
      → docker login / docker push → VPC ACR
```

## Runner

- 主机：`ali_hy`（Ubuntu 22.04，Docker 29，root）
- 安装目录：`/opt/actions-runner`
- 标签：`self-hosted,linux,x64,zportico`
- systemd：`/etc/systemd/system/actions-runner-zportico.service`
  （直接执行 `run.sh`；当前 runner 包没有自带 `svc.sh`）
- 注册名：`zportico-runner-2`

常用命令：

```bash
systemctl status actions-runner-zportico.service
systemctl restart actions-runner-zportico.service
journalctl -u actions-runner-zportico.service -n 50 --no-pager
```

新增/重新注册 runner 需要仓库一次性的 registration token
（Settings → Actions → Runners → New self-hosted runner → Linux x64）。

## Workflow

`release-image.yml` 故意**不使用任何 `actions/*` 官方 action**：这台机器从 GitHub
下载 action 很慢，之前 `actions/checkout` 会卡在 `Set up job`。现在全部用 shell：

1. `git init` + `git fetch --depth 1 origin "$GITHUB_REF"`（带 `GITHUB_TOKEN`）
2. 校验 `GITHUB_REF_NAME` 与 `src/portico/version.py` 的 `__version__` 一致，不一致直接失败
   （避免「tag 说 v0.1.82、代码说 0.1.81」的镜像被推到线上）
3. `docker login` 到 VPC ACR（Secrets：`ALIYUN_ACR_USERNAME` / `ALIYUN_ACR_PASSWORD`）
4. 构建 `dev` 镜像并跑 pytest/tsc/vitest；失败则整条 CI 失败
5. `docker build --provenance=false` 构建 runtime（tag = Git tag + `latest`）
6. 推送 `:dev`、`:TAG`、`:latest`，并 `docker manifest inspect` 回读

`dev` 镜像在构建/测试阶段使用只存在于 runner 本地的
`zportico-ci-dev:<run_id>` 标签，全部测试通过后才在推送步骤绑定到线上的 `:dev`。
不能直接构建 `:dev`：构建完成到推送之间有两三分钟的测试窗口，此时人工 `update.sh`
的 `docker compose pull` 会把 runner 本地 `:dev` 重定向到 registry 里的旧镜像，
随后 CI 再把旧 `:dev` 推回去，线上会静默停在上一版本（v0.1.61 发布时踩过）。

镜像 tag 规则：

- 每个 Git tag 对应同名镜像 tag（含 `/` 的 tag 会替换成 `-`）
- `latest` 每次 tag 更新

## 镜像与缓存

- 镜像仓库：`crpi-d990qy21vgojj2m7-vpc.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico`
- 公网等价地址（给 VPC 外使用）：
  `crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico`
- Dockerfile 把依赖层（只依赖 `pyproject.toml`）和源码层分开；改业务代码只重建小层
- 构建缓存使用 runner 本机本地 Docker 缓存，不走 GHA 跨境缓存
- `dev` 镜像较大（约 1.4GB），只用于自开发/质量门；线上自开发部署使用 `:dev`

## 发布

```bash
git tag v0.1.9
git push origin v0.1.9
```

必须等 Actions 的 job **完成且镜像已推送**（不是 tag push 成功）再到 `ali_hy`。发布时把期望版本传给脚本，脚本会在健康检查后再校验 `/api/v1/health` 的 `version`，不符就回滚并退出非零：

```bash
cd /opt/zportico && ./update.sh 0.1.62
```

`update.sh` 只是 `scripts/update-rollback.sh` 的转发入口；不带版本参数会直接报用法错误，避免再出现「pull 到上一版但健康检查通过」的静默失败。

## 已知问题

- 旧 runner `zportico-runner` 仍有一个卡住的 v0.1.8 历史 job；等它超时后在
  GitHub → Settings → Actions → Runners 删除旧 runner 即可，不影响新 runner。
- 如果仓库是 **public**，self-hosted runner 有被不可信 PR 执行代码的风险；
  建议仓库私有，或至少只允许自己合并 PR。
- 私有仓库的 checkout 依赖 `GITHUB_TOKEN` 的 `contents:read`；需要额外私有依赖时再配凭据。

## 发布与回滚（宿主机）

```bash
cd /opt/zportico
./scripts/update-rollback.sh 0.1.62
```

脚本会记录发布前镜像 ID、`docker compose pull/up`，等待健康检查并校验线上
`version` 与期望版本一致；健康检查失败或版本不符时把旧镜像重新 tag 为 compose 使用的
镜像并重建容器。自部署仍要求人工执行/确认，agent 不持有 Docker socket，避免自开发代码
直接上线。

## CI 增量构建（2026-12-12）

- `Dockerfile` 新增稳定 `toolchain` 阶段：apt/pip 依赖与源码、dist、版本层分离。
- 版本号不再通过 `--build-arg APP_VERSION` 传入：`src/portico/version.py` 是唯一来源，
  镜像里由源码自带（详见 AGENTS.md「版本号」）。
  换 tag 或改源码不会让 Chromium/Node/node_modules 大层失效。
- runner `ali_hy` 上维护 `/opt/zportico-ci-mirror.git`，systemd timer 每 30s fetch。
- workflow checkout 优先从本地 mirror 浅取 tag（最多等 45s），miss 才回退 GitHub。
- 测试阶段 pytest 与 tsc/vitest/E2E 并行；仍保留全量质量门。

实测：

| 版本 | CI 总耗时 | checkout | dev 构建+测试 |
| --- | --- | --- | --- |
| v0.1.38 | 14m00s | 1m49s | 11m48s |
| v0.1.39 | 6m13s | 1m44s | 4m02s |
| v0.1.40 | 3m40s | 1s | 3m13s |

注意：`docker system prune` 会清掉 layer cache；mirror timer 未同步的新 tag 会回退一次慢 checkout。

## dev 镜像的 COPY 清单是收窄的（2026-12-20）

CI 的 pytest 跑在 `--target dev` 镜像里，而 dev 阶段的 COPY 清单刻意收窄：只复制运行时
与测试需要的路径。**仓库根上任何被测试读到的文件一旦没进这份清单，pytest 就以
FileNotFoundError 失败** —— 本地全绿、只有 CI 红，定位一轮要等十几分钟 CI。已经踩过两次：

| 版本 | 漏掉的文件 | 谁要读它 |
| --- | --- | --- |
| v0.1.81 | `.github/workflows/release-image.yml` | `tests/kernel/test_version.py` |
| v0.1.103 | `docker-compose.yml` | `tests/kernel/test_workspace_path_invariant.py` |

判据：`tests/kernel/test_dev_image_test_inputs.py`。它扫出全部测试文件里「以仓库根为
基准」的字面量路径读（按 dev ← toolchain 的阶段继承链解析 COPY 清单，只认直接指向
仓库根的基准变量），逐条核对镜像是否带上，缺一个就在本地先红。新增测试要读仓库根下的
文件时，**要么把文件加进 Dockerfile 的 dev 阶段，要么这条用例会在 CI 里炸**。
