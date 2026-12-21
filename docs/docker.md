# Docker 部署与 Linux 沙箱

ZPortico 提供两种 Linux 运行方式：

- **宿主机原生**：`apt install bubblewrap` 后用 `.venv/bin/portico serve`；
- **Docker**：镜像自带 bubblewrap，一条 `docker compose up -d --build`。

macOS 继续走随包的 `zgraph-tool-exec`（Seatbelt），Linux 的 bash 由 bubblewrap 沙箱执行：
只读根文件系统、只有工作区可写、独立 PID/IPC 命名空间、环境变量收敛；网络由
`agent.sandbox_network` 控制（默认放开，对齐 DSH：沙箱只管文件效果）。
找不到 `bwrap` 时 **fail-closed**：不注册 bash 工具，而不是偷偷降级成无沙箱。

## 快速开始（Docker）

```bash
mkdir -p config data workspaces
docker compose up -d --build
docker compose logs -f zportico
```

打开 <http://127.0.0.1:8787>。首次启动会把镜像里的默认配置种到 `./config/portico.yaml`，
之后在设置页保存的修改直接写这个文件；`./data` 放 SQLite、密钥（0600）与运行数据；
`./workspaces` 是 agent 可操作的工作区根目录。

构建加速：`docker-compose.yml` 默认通过 build args 使用清华 APT/PyPI 与 npmmirror
（国内网络更稳）；海外部署可删掉 `build.args` 三行，或用
`docker build --build-arg APT_MIRROR= --build-arg PIP_INDEX_URL= --build-arg NPM_REGISTRY= .` 走官方源。

升级：

```bash
git pull
docker compose up -d --build
```

数据卷不受影响；重建前可先备份 `config/` 与 `data/`。

### 远程访问

设置/密钥写入端点只接受**回环 Host**（`127.0.0.1` / `localhost`，防止 CSRF 与误暴露）。
从别的机器访问请用 SSH 隧道，不要直接把端口暴露到公网：

```bash
ssh -L 8787:127.0.0.1:8787 user@host
```

### 目录与配置

| 路径 | 用途 |
| --- | --- |
| `./config/portico.yaml` | 内核配置（厂商、agent 边界、插件开关） |
| `./data/` | SQLite、`secrets.yaml`（0600）、文件与向量数据 |
| `./workspaces/` | agent 允许操作的工作区根 |

默认 `agent.bash_sandbox: auto`。可在设置页「沙箱与 agent」里改：

- `auto`：Linux 自动用 bwrap，macOS 走 zgraph/Seatbelt；
- `bwrap`：强制 bwrap，缺失时 bash 直接报 `sandbox_unavailable`；
- `none`：不套 OS 沙箱（只保留审批 + cwd + env），不建议。

## 沙箱在容器里为什么要特权

bubblewrap 要创建 user namespace，并在里面挂载 `/tmp`、绑定工作区。Docker 默认
seccomp 会拦 `unshare`，默认 AppArmor 会拦 mount 传播，所以 `docker-compose.yml` 里带了：

```yaml
security_opt:
  - seccomp=unconfined
  - apparmor=unconfined
cap_add:
  - SYS_ADMIN
```

这确实放宽了**容器自身**的隔离。真正保护宿主机的是两层叠加：容器只挂了
`config/data/workspaces` 三个目录；容器内的 bash 又只能写工作区，网络由
`agent.sandbox_network` 决定（默认放开，见下节）。
容器里的沙箱有一处与宿主机原生不同：嵌套 user namespace 通常**不允许重新挂载 `/proc`**，
所以检测到容器（`/.dockerenv`）时 bwrap 不再传 `--proc /proc`，`/proc` 是容器的视图；
只读根、工作区可写这两点不变（已实测）。

如果不想给容器 `SYS_ADMIN`：

1. 把 `agent.bash_sandbox` 设为 `none`，只依赖容器边界（bash 将有容器网络）；或
2. 不用 Docker，在宿主机原生运行（bubblewrap 以普通用户身份工作，无需特权）。

Docker Desktop（macOS/Windows）跑的是 Linux 虚拟机，嵌套 user namespace 常被禁；
容器起不来 bash 时优先改用宿主机原生部署，或临时把沙箱设为 `none`。

## 沙箱网络与开发工具安装

DSH 的 `SandboxMode` 只描述文件效果（`read-only` / `workspace-write` /
`danger-full-access`），网络不在沙箱策略里。ZPortico 从 0.1.x 起对齐这个边界：

```yaml
agent:
  bash_sandbox: auto
  sandbox_network: true   # 默认；false 时沙箱内 bash 没有外网
```

- 默认 `true`：agent 可以在会话工作区里跑 `pip install` / `npm install` / `cargo fetch`，
  也可以自己 `curl` 文档；`git push` 仍然建议走宿主侧 `git_push`（PAT 不进沙箱）。
- 设为 `false`：恢复旧的严格边界（只读根 + 工作区可写 + 无网络），适合只读审计、
  或工作区里有不可信代码的部署。

注意只读根没有变：`apt install`、`npm -g` 这类写系统目录的安装仍会失败；依赖要装在
工作区里（`.venv`、`node_modules`、`pip install --target`、`cargo` 的 target 目录）。

> 安全提示：沙箱放开网络后，prompt injection 可能把工作区内容编码进 URL 外发；
> 同时沙箱能访问容器内的 `127.0.0.1:8787`，设置/密钥写入端点只校验回环 Host，
> 无法区分「宿主」与「沙箱」。生产部署建议保持 `approval_mode: manual`（默认），
> 并在暴露端口或存放敏感数据时开启 `PORTICO_AUTH_PASSWORD`（见 [auth.md](auth.md)）。

macOS 的 Seatbelt 由 `zgraph-tool-exec` 执行；当前随包二进制仍把 `allow_network`
固定为 false，需要重建 helper 才会跟随 `sandbox_network`。Linux/Docker 已生效。

### 按项目收紧沙箱

`agent` 段是全局的。项目之间差别大时（有的仓库要装依赖、有的必须离线），
可以在**项目级**再收一层，入口是会话栏项目行上的盾牌按钮，接口是
`GET/PUT /projects/{id}/agent`：

```json
{"agent": {"bash_sandbox": "bwrap", "sandbox_network": false, "approval_mode": "always"}}
```

能覆盖的只有这七个字段：`bash_sandbox`、`sandbox_network`、`approval_mode`、
`auto_approve`、`secret_masks`、`extra_read_roots`、`extra_write_roots`。
`allowed_roots` / `default_workspace` / 预算 / worktree 根这些是部署级边界，
项目不能直接改（`allowed_roots` 只能作为下面额外目录的**上限**）。

**默认只能更严**：项目可以把沙箱改成 `bwrap`、把网络关掉、把审批改成 `always`、
把放行白名单收窄、把遮蔽清单加长；反过来会被 400 拒绝。要让某个项目真正放宽
（例如全局 `bwrap`、这个项目要 `none`），部署方得显式开门：

```yaml
agent:
  allow_project_relax: true    # 默认 false
```

没设的字段一律继承全局，读取时现算——所以之后收紧全局会立刻对所有项目生效，
库里那些「已经比全局更松」的旧覆盖会自动退化成继承，而不是继续放宽。

子 Agent（`tools.subagent`）与 workflow 用的是派生会话 id（`<会话>/subagent/<id>`），
解析时沿 `/` 回溯到真实会话，因此派生上下文不会绕开项目边界——受限项目里派出去的
子 Agent 一样离线、一样套沙箱。

#### 按项目授权可访问目录

会话默认只能碰自己的工作区。有些项目需要读一份共享规范、或往固定的缓存目录写产物，
可以按项目额外授权（同样在盾牌弹窗里，或者直接调接口）：

```json
{
  "agent": {
    "extra_read_roots": ["/srv/shared-docs"],
    "extra_write_roots": ["/srv/project-cache"]
  }
}
```

- **只读 / 可写分开**：`extra_read_roots` 只能读（`read`/`grep`/`glob` 与 bash 里都不
  可写），`extra_write_roots` 隐含可读。默认只应该有“读”的需求，写要单独声明。
- **`allowed_roots` 是硬上限**：这两项里的路径必须落在部署方 `agent.allowed_roots`
  之内，且必须是**真实存在的目录**，否则 PUT 直接 400。越界的路径即使打开了
  `allow_project_relax` 也不放过——被管对象不能把围栏开到部署方没划的范围。
- **授权额外目录属于放宽**，因此同样受 `agent.allow_project_relax` 控制；没开门时
  保存会被拒。清空这两项即回到“只碰工作区”。
- **围栏规则一条不少**：`..` 仍然被词法拒绝，敏感文件（`.env`、`.git`、`id_rsa` 等）
  在额外目录里**一样拒绝**，符号链接按 realpath 判定（指到未授权处即拒绝），
  写入仍然不许穿过符号链接。
- **bash 同步生效**：Linux 下额外**只读**目录靠 `--ro-bind / /` 天然可读，额外**可写**
  目录会显式 `--bind` 进去；落在 `secret_masks` 里的路径不会被这里重新打开（遮蔽优先）。
  后台任务（`job_start`）用的是同一套挂载。
- **降级方向永远是收紧**：部署方事后收紧 `allowed_roots`，库里指向旧范围的额外目录
  会自动失效退化成“只碰工作区”，而不是继续放行；解析出错时同样按“没有额外授权”处理。

### 联网搜索与抓取

Web 能力是**宿主侧工具**（`tools.web` 插件），不依赖沙箱里的 `curl`：

- `web_fetch`：抓取一个 HTTP(S) 页面并转文本；默认拒绝 loopback/私网地址、二进制、
  跨源重定向，响应有字节与字符上限。
- `web_search`：按 `queries` 搜索并合并去重。后端 `auto` 依次选
  SearXNG（配了 `searxng_url`）→ Tavily → Brave → Serper → DuckDuckGo HTML 兜底。

密钥放 `data/secrets.yaml`（或环境变量），名字固定：
`tavily_api_key` / `TAVILY_API_KEY`、`brave_api_key` / `BRAVE_API_KEY`、
`serper_api_key` / `SERPER_API_KEY`。可选配置：

```yaml
plugins:
  tools.web:
    config:
      search_provider: auto       # auto/duckduckgo/tavily/brave/serper/searxng
      searxng_url: ""             # 例如 http://searxng:8080
      max_results: 8
      max_fetch_bytes: 2000000
      allow_private_hosts: false  # 需要抓内网/本机时才打开
```

## 从阿里云 ACR 拉取（含 VPC 端点）

CI 发布到：

- 公网：`crpi-d990qy21vgojj2m7.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico`
- VPC（同地域 ECS 用，不计公网流量）：
  `crpi-d990qy21vgojj2m7-vpc.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico`

```bash
docker pull crpi-d990qy21vgojj2m7-vpc.cn-heyuan.personal.cr.aliyuncs.com/zyzs/zportico:latest
```

`latest` 每次打 tag 时更新；需要固定版本就用 `v0.1.4` 这样的 tag。
VPC 端点只解析到内网地址（本环境为 `registry-vpc.cn-heyuan.aliyuncs.com`），
必须在同地域 VPC 内使用；公网机器请用公网端点。

部署参考（`ali_hy` 当前即此布局，**服务已跑在宿主原生实例上**，容器只作为回滚保险停着）：

```
/opt/zportico
├── current -> releases/0.1.103   # 软链，systemd 单元指向它
├── releases/0.1.103/             # 版本目录：venv / plugins / dist / VERSION
├── artifacts/0.1.103/            # CI 产出的发布包（wheel + 插件源码 + 前端产物）
├── config/portico.yaml           # 宿主实例的配置（root 指向 current）
├── config-container/              # 容器时代的配置，回滚到容器时用
├── data/                         # SQLite / secrets.yaml（宿主与容器共用同一份）
├── docker-compose.yml            # 回滚保险：image 指向 ACR + 挂载
├── update.sh                     # 转发 scripts/update-rollback-host.sh，需带期望版本
├── .env                          # PORTICO_GIT_TOKEN / PORTICO_AUTH_PASSWORD / PORTICO_WORKSPACES
├── scripts/
│   ├── update-rollback-host.sh   # 解产物 → 建 venv → 切软链 → 重启 → 版本核对 → 失败回滚
│   └── build-release-artifact.sh # 打发布包（CI 在 dev 镜像里跑）
└── toolchain/python-3.13.18/     # 独立 CPython（宿主系统 python 是 3.10，够不着）

/workspaces                       # agent 工作区：宿主路径 == 容器路径
├── zportico/                     # 项目仓库（含 .ade/worktrees/）
├── zos/  rsim/
└── sessions/sess_xxx/            # 普通对话工作区
```

### 回滚到容器（兜底）

宿主实例起不来时的退路：容器镜像仍在 ACR，compose 挂载也还在。

```bash
systemctl stop zportico
cd /opt/zportico && docker compose up -d    # 必须是 up -d，不是 start
```

`up -d` 会按当前 compose 重建容器（挂载已改成 `config-container`）；用 `start` 的话
旧容器还挂着改之前的挂载，会读到宿主实例的配置而启动失败。容器接管后是 0.1.102，
宿主实例修好后按上面的发布脚本切回来。

> 别顺手 `docker compose up -d`：容器和宿主实例抢同一个 8787。

### 工作区路径必须与宿主一致

会话与项目在库里存的是**绝对**工作区路径（`/workspaces/...`），worktree 的 gitdir
登记也是绝对路径。宿主侧的工作区目录因此必须与容器里的挂载点同名：

```bash
# .env
PORTICO_WORKSPACES=/workspaces
```

compose 里写成 `${PORTICO_WORKSPACES:-./workspaces}:/workspaces` —— 冒号后面永远是
容器内的 `/workspaces`，冒号前面由 `PORTICO_WORKSPACES` 指向宿主的同名绝对路径
（默认值 `./workspaces` 只适合本地开发）。

对不上时的症状：宿主 `git worktree list` 把每个 worktree 判成 `prunable`；agent
在对话里报的路径在宿主上 `cd` 不进去；worktree 修复只能在容器内做（登记的是容器路径）。

### 宿主原生发布链路（容器退役后的形态）

CI 每次打 tag 时多产出一份**发布产物**（wheel + 插件源码 + 前端静态产物），
落在这台部署机上：

```
/opt/zportico/artifacts/<版本>/portico-release-<版本>.tar.gz
├── VERSION            # 版本号，部署端据此核对
├── portico-<版本>-py3-none-any.whl
├── plugins/           # 插件源码（内核按 root/plugins 路径加载）
└── dist/              # 前端静态产物
```

产物由 `scripts/build-release-artifact.sh` 打包（CI 在 dev 镜像里执行，
前端产物来自镜像的 web 构建阶段），布局契约由 `tests/kernel/test_release_artifact.py` 守住。

发布：

```bash
./scripts/update-rollback-host.sh <期望版本>     # 例如 0.1.103
```

脚本做的事：解产物 → 核对产物里的 VERSION → 建版本目录的 venv → 落版本目录 →
原子切 `current` 软链 → `systemctl restart` → 健康检查 + 版本核对 →
**版本不符或服务起不来就切回上一版本目录并退出非零**。

```
/opt/zportico
├── current -> releases/0.1.103        # 软链，systemd 指向它
├── releases/
│   ├── 0.1.103/{VERSION,venv,plugins,dist}
│   └── 0.1.102/                        # 上一版 = 回滚点
├── artifacts/<版本>/portico-release-<版本>.tar.gz
└── config/portico.yaml                # root 指向 /opt/zportico/current
```

回滚点是**上一版本目录**，切换只改软链 + restart，秒级完成，也不依赖 ACR 可用性；
镜像仍留在 ACR 作为「整台机器都坏了」的兜底。

环境变量可覆盖部署位置与服务名（并行实例与自测用）：

```bash
PORTICO_ROOT=/opt/zportico \
PORTICO_SERVICE=zportico-trial \
PORTICO_HEALTH_URL=http://127.0.0.1:8788/api/v1/health \
  ./scripts/update-rollback-host.sh 0.1.103
```
核对方法：

```bash
# 宿主上不应出现 prunable
git -C /workspaces/zportico worktree list
# 容器内外应是同一串路径
docker exec zportico ls /workspaces
```

## 迁移已有配置

新部署不会自动继承开发机的 `~/.portico`，需要手动导入：

```bash
# 只合并 vendors 段，保留容器里的 root/data/server/agent/storage
python3 - <<'PY'
import yaml, pathlib
local = yaml.safe_load(pathlib.Path.home().joinpath('.portico/portico.yaml').read_text())
server = yaml.safe_load(open('/opt/zportico/config/portico.yaml'))
server['vendors'] = local.get('vendors', [])
server['models_file'] = '/app/config/models.yaml'
pathlib.Path('/opt/zportico/config/portico.yaml').write_text(yaml.safe_dump(server, sort_keys=False))
PY
scp ~/.portico/models.yaml  host:/opt/zportico/config/models.yaml
scp ~/.portico/secrets.yaml host:/opt/zportico/data/secrets.yaml
ssh host 'chmod 600 /opt/zportico/data/secrets.yaml && cd /opt/zportico && docker compose restart'
```

## 公网访问与回环限制

设置/密钥写入只接受回环 Host（`127.0.0.1` / `localhost`）。公网 IP 或反代
访问时浏览器可以把页面打开，但保存会报「写设置只允许通过本机回环地址访问」。
推荐 SSH 隧道，而不是把 8787 暴露到公网：

```bash
ssh -N -L 8787:127.0.0.1:8787 root@<server>
# http://127.0.0.1:8787
```

公网暴露前请开启登录鉴权（`PORTICO_AUTH_PASSWORD`，见 [docs/auth.md](auth.md)），
否则等于把模型额度和工作区交给所有人。

## 验证沙箱

在宿主机（原生）或容器内：

```bash
# 1) 容器内 bwrap 可用
docker compose exec zportico bwrap --version

# 2) 根文件系统只读（应失败）
docker compose exec zportico bwrap --ro-bind / / --unshare-all -- \
  bash -c 'touch /etc/should-fail' || echo "RO OK"

# 3) 工作区可写（应成功）
docker compose exec zportico bwrap --ro-bind / / --bind /workspaces /workspaces \
  --unshare-all --chdir /workspaces -- bash -c 'touch probe && rm probe' && echo "RW OK"

# 4) 网络跟随 agent.sandbox_network（默认 true：应成功）
docker compose exec zportico bwrap --die-with-parent --new-session --unshare-all --share-net \
  --tmpfs /tmp --ro-bind / / -- bash -c 'curl -m 5 -sS https://example.com >/dev/null' && echo "NET OK"

# 5) 显式关闭网络时（sandbox_network: false，应失败/超时）
docker compose exec zportico bwrap --unshare-all --ro-bind / / -- \
  bash -c 'curl -m 3 -sS https://example.com' || echo "NO NET OK"
```

更贴近真实调用的是直接跑工具提供者（容器内）：

```bash
docker compose exec -T zportico python - <<'PY'
import asyncio
from plugins.tools_code.portico_tools_code import CodeTools, Config

async def main():
    tools = CodeTools(Config(bash_sandbox="bwrap"), allow_bash=True)
    result = await tools.execute(
        "bash",
        {"command": "echo rw > ok.txt && (touch /etc/x || echo RO_OK) && (curl -m 5 -sS https://example.com >/dev/null && echo NET_OK || echo NO_NET)"},
        context={"workspace": "/workspaces"},
    )
    print(result.value)

asyncio.run(main())
PY
```

期望看到 `RO_OK`，网络默认 `NET_OK`；把 `sandbox_network` 设为 false 后应变成 `NO_NET`。
两种情况下 `/workspaces/ok.txt` 都应落盘。

### 已验证（2026-12-10，ali_hy）

- Ubuntu 22.04 / Docker 29.9.3 / 镜像内 bubblewrap 0.8.0；
- 镜像 878 MB，容器启动后 10 个插件全部 active，`/api/v1/health` 200；
- 宿主机与容器内均验证：工作区可写、`/etc` 只读；沙箱无网时 `1.1.1.1:80` 不可达；
- 工具提供者实测 `meta.sandbox = "bwrap"`，命令输出 `RW_OK / RO_OK`；
- 移除容器内 `/usr/bin/bwrap` 后重启：插件日志「本次不提供 bash 工具」，
  直接调用返回 `sandbox_unavailable`（fail-closed 生效）；
- 通过 `PUT /settings/agent` 写入成功，`config/portico.yaml.bak` 生成。

## 原生 Linux 部署

```bash
sudo apt-get update && sudo apt-get install -y bubblewrap git
python3 -m venv .venv  # 需要 Python ≥ 3.11
.venv/bin/pip install -e '.[dev]'
cd web && npm ci && npm run build && cd ..
.venv/bin/portico serve
```

systemd 可用一个简单的 unit（`WorkingDirectory=/opt/zportico`，`ExecStart=/opt/zportico/.venv/bin/portico serve`），
把 `~/.portico/portico.yaml` 的 `agent.bash_sandbox` 保持 `auto` 即可。

### 宿主原生部署（容器退役后的形态）

在宿主上跑服务，agent 的 bash 仍然走 bwrap 沙箱 —— 沙箱的只读根绑的是**宿主根**，
所以宿主装的 node / npm / rustc / uv 都能直接用，同时可写范围仍只有会话工作区。

上面这几步用一条命令做完（幂等，可重复跑）：

```bash
# 以 root 在部署机上执行：建账号、装 git 身份、修工作区属主、装 systemd 单元、
# 把审批模式纠正成 manual、重启并做健康检查
bash scripts/install-host-service.sh \
  --config /opt/zportico/config/portico.yaml \
  --workspaces /workspaces \
  --unit /etc/systemd/system/zportico.service
```

手工铺开就是这个：
```bash
# 1) 专用账号（不要用 root：/root 下的凭据对 agent 全透明）
useradd --create-home --shell /bin/bash portico

# 2) 工具链：Python ≥ 3.11 与 node 都放宿主（镜像里的那套 agent 用不了）
#    standalone CPython：https://registry.npmmirror.com/-/binary/python-build-standalone/
#    node：https://registry.npmmirror.com/-/binary/node/
#    装好后软链到 /usr/local/bin/{node,npm,npx}

# 3) 版本目录（发布产物形态：venv / plugins / dist）
/opt/zportico/releases/<版本>/{venv,plugins,dist}

# 4) 工作区归服务账号所有
chown -R portico:portico /workspaces

# 5) 系统级 git 身份（容器镜像里是 git config --system user.name/email，宿主原生不能漏）
git config --system user.name "ZPortico Agent"
git config --system user.email "zportico-agent@localhost"
```

systemd 单元要点（完整示例见 `docs/deploy-plan-host-native.html`）：

```ini
[Service]
User=portico
WorkingDirectory=/opt/zportico/current
ExecStart=/opt/zportico/current/venv/bin/portico serve -c /opt/zportico/config/portico.yaml
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=true
NoNewPrivileges=true
ReadWritePaths=/opt/zportico/data /workspaces
```

**工作区属主与 git**：工作区归 `portico` 后，容器内或宿主上以 root 跑的 git 会报
`dubious ownership` 并拒绝一切操作。容器侧用 `GIT_CONFIG_SYSTEM=/app/config/gitconfig`
放行（配置见 `deploy/gitconfig`，注意 git 2.39 只认字面量 `*`，不认 `/workspaces/*`）；
宿主侧 git 2.34 不支持通配符，只能逐个 `git config --system --add safe.directory <路径>`。

**提交身份**：容器时代 `deploy/gitconfig` 顺带给了 `user.name/user.email`，切到宿主原生部署
（`User=portico` + `ProtectHome=read-only`）后服务账号既没有 `~/.gitconfig` 也写不进去，
agent 的 `git_commit`、`git_sync` 与「合并到 main」会一律 `Author identity unknown`。内核
`src/portico/kernel/git_identity.py` 因此做了一层兜底：`git var GIT_AUTHOR_IDENT` 判不出身份时
才按次补 `-c user.name/-c user.email`（沿用容器时代的 `ZPortico Agent <zportico-agent@localhost>`），
环境变量或 `git config` 已配好身份时**完全不干预**，而且不写任何配置文件（用户仓库与
`~/.gitconfig` 都不碰）。工具层把「这次是否用了兜底」记进结果 meta 的 `identity_fallback`，
便于事后审计。想用真实身份提交就把 `user.name/user.email` 写进服务账号能读到的配置
（例如 `git config --system`）；安装脚本 `scripts/install-host-service.sh` 里的
`git config --system` 那两步就是补这个。

**工作区属主必须是服务账号**：容器时代 git 以 root 跑，`.git/objects/` 里会留下
root 属主的对象目录；切到宿主原生后服务账号写不动它们，`git add` 直接报
`insufficient permission for adding an object to repository database`。
`chown -R portico:portico /workspaces` 是必需步骤，不是可选项。

**专用 SSH 密钥（可选，但推荐）**：服务账号可以配一把只给它自己用的 SSH 密钥，
用来拉取和推送代码。远端写成 `git@github.com:<owner>/<repo>.git` 时，
`git_push` 工具会**优先走这把密钥**（不改写地址、不需要令牌，密钥也不会出现在
URL 或进程参数里）；这台机器上没有可用密钥时，才退回 HTTPS + `PORTICO_GIT_TOKEN`。
判定「有没有可用密钥」用的是 `ssh -G <host>` 报出来的 identityfile 是否真的存在，
与 ssh 自己会用哪把钥匙一致。

要点：

- 密钥放在服务账号的 `~/.ssh/`（`id_ed25519` + `config` + `known_hosts`），
  私钥 600、`.ssh` 目录 700，属主是服务账号；
- `~/.ssh/config` 里建议写 `IdentitiesOnly yes`（只认这一把）与
  `StrictHostKeyChecking yes`（主机公钥必须已登记）；
- systemd 单元的 `ProtectHome=read-only` 下服务**能读** `~/.ssh` 但不能写，
  所以 `known_hosts` 要由部署方预先填好（用 GitHub 官方公布的主机公钥）；
- 公钥登记在 GitHub 账号的 SSH keys（或仓库 deploy key）上；SSH 推送被拒时
  工具会自动回退一次 HTTPS + 令牌，别让一把没配好的钥匙把推送能力卡死；
- 结果 meta 里的 `credential` 字段会写明这次推送走的是 `ssh` 还是 `token`。

**审批模式必须是 manual**：`auto` 意味着 bash / write / edit / git_* 一律不经人工
确认直接执行 —— 容器里这只是「写容器内目录」，宿主原生之后它等于「直接在真实机器
上动手」，界面上的确认选择框也不会再出现。安装脚本会检查并纠正这一项；内核启动时
若仍是 `auto`/`never` 也会打一条告警日志（见 `src/portico/kernel/kernel.py`）。

**秘密遮蔽**：`tools.code` / `tools.jobs` / `tools.workflow` 的 bwrap 遮蔽清单从运行期配置推导
（数据目录 + 配置文件目录为必须遮蔽，缺失即报沙箱不可用），不再写死 `/data`、`/app/config`；
部署方可用 `agent.secret_masks` 追加必须遮蔽的路径。

## 已知边界

- Docker 镜像不包含 macOS 的 `zgraph-tool-exec` 二进制（Linux 上无意义），bash 走 Python + bwrap；
- 容器默认以 root 运行（文件属主也是 root），`/workspaces` 里新建文件属主也是 root；多用户场景建议自行映射 UID；
- 反向代理若改写了 Host 头，设置保存会被拒绝（回环限制），请用 SSH 隧道或同源代理。
