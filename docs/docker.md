# Docker 部署与 Linux 沙箱

ZPortico 提供两种 Linux 运行方式：

- **宿主机原生**：`apt install bubblewrap` 后用 `.venv/bin/portico serve`；
- **Docker**：镜像自带 bubblewrap，一条 `docker compose up -d --build`。

macOS 继续走随包的 `zgraph-tool-exec`（Seatbelt），Linux 的 bash 由 bubblewrap 沙箱执行：
只读根文件系统、只有工作区可写、独立 PID/IPC/网络命名空间、环境变量收敛。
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
`config/data/workspaces` 三个目录；容器内的 bash 又只能写工作区、且没有网络。
容器里的沙箱有一处与宿主机原生不同：嵌套 user namespace 通常**不允许重新挂载 `/proc`**，
所以检测到容器（`/.dockerenv`）时 bwrap 不再传 `--proc /proc`，`/proc` 是容器的视图；
只读根、工作区可写、无网络这三点不变（已实测）。

如果不想给容器 `SYS_ADMIN`：

1. 把 `agent.bash_sandbox` 设为 `none`，只依赖容器边界（bash 将有容器网络）；或
2. 不用 Docker，在宿主机原生运行（bubblewrap 以普通用户身份工作，无需特权）。

Docker Desktop（macOS/Windows）跑的是 Linux 虚拟机，嵌套 user namespace 常被禁；
容器起不来 bash 时优先改用宿主机原生部署，或临时把沙箱设为 `none`。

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

部署参考（`ali_hy` 当前即此布局）：

```
/opt/zportico
├── docker-compose.yml   # image 指向 VPC 地址 + config/data/workspaces 挂载
├── update.sh            # 转发 scripts/update-rollback.sh，需带期望版本
├── scripts/
│   └── update-rollback.sh  # pull → up → 健康检查 → 版本校验 → 失败回滚
├── config/portico.yaml
├── data/                # SQLite / secrets.yaml
└── workspaces/          # agent 工作区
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

# 4) 无网络（应失败/超时）
docker compose exec zportico bwrap --ro-bind / / --unshare-all -- \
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
        {"command": "echo rw > ok.txt && (touch /etc/x || echo RO_OK) && (curl -m 2 -sS https://example.com || echo NO_NET)"},
        context={"workspace": "/workspaces"},
    )
    print(result.value)

asyncio.run(main())
PY
```

期望看到 `RO_OK`、`NO_NET`，并且 `/workspaces/ok.txt` 落盘。

### 已验证（2026-12-10，ali_hy）

- Ubuntu 22.04 / Docker 29.9.3 / 镜像内 bubblewrap 0.8.0；
- 镜像 878 MB，容器启动后 10 个插件全部 active，`/api/v1/health` 200；
- 宿主机与容器内均验证：工作区可写、`/etc` 只读、`1.1.1.1:80` 不可达；
- 工具提供者实测 `meta.sandbox = "bwrap"`，命令输出 `RW_OK / RO_OK / NO_NET`；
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

## 已知边界

- Docker 镜像不包含 macOS 的 `zgraph-tool-exec` 二进制（Linux 上无意义），bash 走 Python + bwrap；
- 容器默认以 root 运行（文件属主也是 root），`/workspaces` 里新建文件属主也是 root；多用户场景建议自行映射 UID；
- 反向代理若改写了 Host 头，设置保存会被拒绝（回环限制），请用 SSH 隧道或同源代理。
