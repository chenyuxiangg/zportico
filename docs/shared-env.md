# 项目共享环境区（shared env）设计稿 v2：生态无关

> 目标：**每个项目一个可读可写的环境区**，项目下所有会话复用；可以往里新增安装；换会话、换分支不用重装；不弄脏仓库。
> v2 修订（2026-12-28）：v1 把 python 当主角、node 当附属，回答不了「CMake / Rust / Go / Java 项目怎么办」。这一版把「环境区」抽成通用层，**python / node 只是两个适配器**；任何生态都能用同一套机制表达，最差也能用几行 toml 兜底。

## 0. 教训（为什么要做这件事）

线上「归档格式」会话（`sess_f5c5603d695e40be`）在 23:17–00:22 反复装 python 环境：默认 `python3` 是 3.10、没装 `python3.10-venv`；重试 `venv` 没删坏 `.venv`；`/tmp` 只读；`ensurepip` 只生成 `pip3`；最后靠软链宿主生产 venv 才跑通。

根因不是 python，是**每个会话的 worktree 都是全新的，环境没有复用点**。CMake 项目会以另一副面孔遇到同一件事：`cmake: not found`、交叉工具链路径靠人手 source、每次全量编译、ccache 冷启动。

## 1. 结论：通用核心 + 声明式清单 + 适配器

核心层只做五件与语言无关的事：

1. **目录与配额**：每项目一个可写环境区；
2. **运行环境注入**：PATH、环境变量、软链、`env.sh`；
3. **步骤执行**：按「指纹」跑准备命令，产物落代际目录，带锁、带 `READY`、带审计；
4. **生命周期**：attach / step / repair / gc；
5. **探测与展示**：生成 `env.json` 给工具和提示词。

生态知识全部下沉到两处：

- **内置适配器**：探测项目文件（`pyproject.toml`、`Cargo.lock`、`CMakeLists.txt`…）→ 生成 plan；
- **项目清单 `.portico/env.toml`**：适配器没覆盖的生态，直接写命令、变量、软链。

所以「支持一个新生态」= 加一个适配器，或在项目里写几行 toml，**核心层不动**。

## 2. 四类资源，三块地盘

| 资源 | 例子 | 能否共享 | 放哪 |
|---|---|---|---|
| 工具链 / SDK | python3.13、node22、riscv-none-elf、cmake、JDK | 全项目共用、只读 | 全局 `toolchain/`（宿主） |
| 依赖仓库 | venv、node_modules、CARGO_HOME、GOMODCACHE、m2、BUNDLE_PATH | 项目内共享、可写 | 环境区 `deps/` |
| 缓存 | pip/npm、ccache、GOCACHE、gradle、composer | 跨项目共享、可写 | 全局 `cache/` |
| 构建产物 | `build/`、`target/`、`dist/`、`*.o` | **不能** | worktree 内（每会话） |

一句话：**能共享的是工具链、依赖仓库和缓存；构建产物永远不共享**。

## 3. 目录布局（通用）

```
<workspaces>/.portico/envs/<project_id>/
├── env.json                      # 解析后的 plan（工具与提示词读它）
├── env.sh                        # source 即得 PATH / 变量 / 缓存
├── bin/                          # shim：python/pip/node/npm/cargo/go/cmake/riscv-none-elf-gcc…
├── toolchains/                   # 只读引用宿主工具链（可多个）
├── deps/
│   ├── python/<pyver>-<dephash>/gN/{venv,freeze.txt,READY}
│   ├── node/<lockhash>/{node_modules,READY}
│   ├── rust/<cargo-hash>/READY          # 依赖在共享 CARGO_HOME，这里只放标记
│   ├── go/<go-sum-hash>/READY
│   └── generic/<step>-<hash>/READY
├── cache/{pip,npm,ccache,go,gradle,m2,nuget,composer,…}
├── locks/write.lock
├── logs/
└── state.json                    # 代际 → 引用它的会话；最后使用时间；健康检查
```

放在工作区卷上、不放进仓库：`git clean -fdx` 清不掉、`git status` 看不见、换 release 不丢。目录名用 `project_id`，改名不串。

## 4. 项目清单：一个文件描述任何生态

```toml
# <repo>/.portico/env.toml（可评审、可复现；宿主配置可覆盖）
[toolchain]
python = "3.13.18"
node   = "22.20.0"
# rust = "1.83.0"; go = "1.23"; jdk = "21"; cmake = "4.0.3"; cross = "riscv-none-elf"

[env]
PYTHONPATH = "{worktree}/src"       # 项目自身不装进共享环境，走 PYTHONPATH
NODE_ENV = "development"

[path]
prepend = ["{env}/bin"]

[[link]]
target = ".venv"                     # worktree 内路径（git 已忽略）
source = "deps/python/current/venv"

[[step]]
name = "python:deps"
fingerprint = ["pyproject.toml"]
run = "pip install -r {env}/generated/requirements.txt"   # 适配器从 pyproject 生成，只装第三方
smoke = "python -c 'import pytest, fastapi'"

[[step]]
name = "node:deps"
fingerprint = ["web/package-lock.json"]
run = "npm ci --prefix web"          # 首次在 worktree 建，之后提升为共享代际（见 §6）
smoke = "node -e 'require.resolve(\"vite\", {paths:[\"web\"]})'"
```

`{env}` / `{worktree}` 两个占位符在 attach 时展开；`fingerprint` 是文件列表，内容哈希不变就跳过该 step。

### 同一套字段，其他生态长这样

**Rust**（依赖仓库在 CARGO_HOME，构建产物不共享）：

```toml
[env]
CARGO_HOME = "{env}/cache/cargo"
RUSTUP_HOME = "{env}/toolchains/rustup"
CARGO_TARGET_DIR = "{worktree}/target"
[[step]]
name = "rust:fetch"
fingerprint = ["Cargo.toml", "Cargo.lock"]
run = "cargo fetch --locked"
smoke = "cargo metadata --no-deps --format-version 1 >/dev/null"
```

**Go**（GOMODCACHE / GOCACHE 本身就是内容寻址，天然可共享）：

```toml
[env]
GOMODCACHE = "{env}/cache/go/mod"
GOCACHE    = "{env}/cache/go/build"
GOFLAGS    = "-mod=readonly"
[[step]]
name = "go:deps"
fingerprint = ["go.mod", "go.sum"]
run = "go mod download"
```

**Java / Maven / Gradle**：

```toml
[env]
MAVEN_OPTS = "-Dmaven.repo.local={env}/cache/m2"
GRADLE_USER_HOME = "{env}/cache/gradle"
[[step]]
name = "java:deps"
fingerprint = ["pom.xml"]
run = "mvn -q -DskipTests dependency:go-offline"
```

**C / C++ / CMake（zos、riscv_sim 就是这类）**：

```toml
[toolchain]
cmake = "4.0.3"
cross = "riscv-none-elf"

[env]
CCACHE_DIR = "{env}/cache/ccache"
CC = "ccache gcc"

[path]
prepend = ["{env}/bin"]              # 工具链 shim：cmake / ninja / riscv-none-elf-gcc

[[step]]
name = "cmake:configure"
fingerprint = ["CMakeLists.txt", "construct/**", "targets/**"]
run = "cmake -S . -B build -G Ninja"
smoke = "cmake --build build --target help >/dev/null"
```

注意 `build/` 必须留在 worktree：里面有绝对路径和增量状态，跨目录共享会串；共享的只有工具链和 ccache。

**Ruby / PHP / .NET / Deno**：

```toml
# Ruby
[env] BUNDLE_PATH = "{env}/deps/ruby/current"
[[step]] name = "ruby:deps" fingerprint = ["Gemfile.lock"] run = "bundle install"

# PHP
[env] COMPOSER_CACHE_DIR = "{env}/cache/composer"
[[step]] name = "php:deps" fingerprint = ["composer.lock"] run = "composer install --no-interaction"

# .NET
[env] NUGET_PACKAGES = "{env}/cache/nuget"
[[step]] name = "dotnet:deps" fingerprint = ["*.csproj", "*.sln"] run = "dotnet restore"

# Deno
[env] DENO_DIR = "{env}/cache/deno"
```

**完全未知的生态**（没有适配器）也能用：

```toml
[env]
PATH_PREPEND = "{env}/bin"
[[step]]
name = "setup"
run = "./scripts/setup.sh"
fingerprint = ["scripts/setup.sh"]
[[link]]
target = "vendor/sdk"
source = "deps/sdk/current"
```

底线是：哪怕只有一句 `setup.sh`，它仍然**共享、加锁、按指纹跳过、可审计、可修复**。

## 5. 内置适配器（自动探测）

| 探测文件 | 适配器 | 共享什么 | 每会话保留什么 |
|---|---|---|---|
| `pyproject.toml` / `requirements.txt` | python | venv + pip cache | `.venv` 软链 |
| `package-lock.json` / `pnpm-lock.yaml` | node | node_modules（按 lockhash）+ npm cache | `node_modules` 软链 |
| `Cargo.lock` | rust | CARGO_HOME + sccache | `target/` |
| `go.sum` | go | GOMODCACHE + GOCACHE | — |
| `pom.xml` / `build.gradle` | java | m2 / gradle | `build/` |
| `CMakeLists.txt` | cmake | ccache + toolchain | `build/` |
| `Gemfile.lock` | ruby | BUNDLE_PATH | — |
| `composer.lock` | php | composer cache | `vendor/`（可软链） |
| `*.csproj` / `*.sln` | dotnet | NUGET_PACKAGES | `bin/` `obj/` |
| `deno.json` | deno | DENO_DIR | — |
| 都没有 | generic | 清单声明 | 清单声明 |

多生态 monorepo：一个环境区并存多个 `deps/<adapter>/`，`env.sh` 合并，提示词里逐个列出。

## 6. 共享边界（哪些绝对不能共享）

| 东西 | 共享 | 原因 |
|---|---|---|
| 纯第三方 venv | 能 | 路径稳定；项目自身不装进去 |
| node_modules（按 lockhash） | 能 | 解析稳定；但要防 worktree 里 `npm ci` 把软链换成真目录 |
| cargo registry / go mod cache / m2 / gradle cache / ccache / sccache | 能 | 内容寻址或按 key 命中 |
| `target/`、`build/`、`obj/`、测试库、覆盖率 | **不能** | 绝对路径 + 增量状态，跨目录会串 |
| `.env` / secrets / 本机数据库 | **不能** | 安全 |
| 项目自身（`pip install -e .`、`pip install .`） | **不能装进共享** | 会把路径钉到某个 worktree（实测：经 `worktree/.venv/bin/python -m pip install` 装的脚本，shebang 就是那个 worktree 路径） |

两个「首次构建」细节：

- **node**：`npm ci` 需要 package.json + lock 在 cwd。首选在环境区的 `deps/node/<hash>/` 里放这两个文件的副本再装；个别包 postinstall 依赖仓库文件时，退回「第一个会话在 worktree 里装好 → 硬链接提升为共享代际」。
- **python**：venv 在环境区直接建，只装第三方；项目自身走 `PYTHONPATH`，`-e` 默认禁止（需要 entry point 的项目用会话私有 overlay 逃生）。

## 7. 工具链：只从宿主来（已定）

决定：**环境区不下载工具链**。清单只能写「名字 + 版本」，由宿主解析到
`/opt/zportico/toolchain/<name>-<version>`；解析不到就 `env doctor` 明确报错，
由部署方补装。清单里不允许出现 URL、绝对路径、sha256。

理由：下载会引入网络依赖、版本漂移、离线部署不可用；当前是单机自用网关，
「部署方装一次、所有项目共享」更省心、更可复现。以后要放开，也只需加
`agent.env_allow_toolchain_download`，目录布局不变。

现状盘点（ali_hy，2026-12-28）：

- 宿主编译基础工具只有 `gcc` / `g++` / `make`（连 `pkg-config` 都没有）；**没有** cmake / ninja / ccache / rust / go / java / maven / gradle / dotnet / ruby / php / deno；
- 但 `/workspaces/toolchain/osz` 里已经躺着 **1.7G** 的 RISC-V 交叉工具链 + QEMU + CMake 4.0.3（`bin/cmake` 是包装脚本），靠 `env.sh` 手动 source；
- `/opt/toolchains/zos` 下还有一份 toolchain + qemu。

结论：python / node / CMake+RISC-V 现在就能用；rust / go / java 要等部署方把
工具链放进 `/opt/zportico/toolchain/`，放进去之后只改清单、不改代码。

## 8. 会话接线（与生态无关）

- PATH 前置 `{env}/bin` + 各适配器声明的目录；
- 环境变量来自清单 `[env]`（`{env}` / `{worktree}` 在 attach 时展开）；
- 软链来自 `[[link]]`；
- `env.sh` 与 `env.json` 每次 attach 幂等重写；
- 提示词注入一张卡片：工具链版本、依赖仓库、缓存目录、已声明的步骤、禁止事项（别重建 `.venv`、别 `-e`、别在 worktree 里 `npm ci`）。

## 9. 生命周期与并发（v1 的泛化）

- **指纹** = lockfile 内容 hash + 工具链版本 + step 定义 hash；
- **step 执行**（`env_step`，v1 叫 `env_install`）：拿 `flock` → 新代际目录（硬链接复制 current，秒级）→ 跑命令 → 冒烟 → 写 `READY` → 原子切 `current` → 把**发起会话**重新指到新代际；其他会话继续钉在旧代际；
- **读不加锁**：运行中的会话只读它钉住的代际，安装不影响它；
- **修复**：`env doctor` 检查工具链在不在、版本是否匹配、软链指对没、shebang 是否被写成 worktree 路径；能修就修，不能修从清单重建；
- **回收**：保留最近 N 代（默认 3），无引用且超 14 天删除；项目归档/删除整体删；超配额先告警。

## 10. 安全

共享环境是**项目内所有会话可写**的，等于把供应链/持久化风险放大到整个项目：

1. 按项目隔离，不做全局单环境；
2. `env.step` / `env.repair` / `env.gc` 落 `session_events`（谁、什么命令、结果、耗时）；
3. `env_step` 默认不额外打断（`env_step_requires_approval=false`），但每次构建都落 `env.step` 审计；敏感项目可打开审批；
4. 敏感项目可设 `env_mode: read-only`，装包只能进会话私有 overlay；
5. 环境区不在 `data_dir` / `config` / `~/.ssh` 的遮蔽路径里，遮蔽逻辑不变；
6. 目录属主 `portico:portico` 0755，不 setuid，不放 secrets。

## 11. 代码落点

| 位置 | 改动 |
|---|---|
| `src/portico/kernel/envs/__init__.py`（新） | `ProjectEnvService`：resolve / attach / step / doctor / gc / env_vars |
| `src/portico/kernel/envs/manifest.py`（新） | `env.toml` 解析、占位符展开、指纹、plan 校验 |
| `src/portico/kernel/envs/adapters/`（新） | `python.py` `node.py` `rust.py` `go.py` `java.py` `cmake.py` `ruby.py` `php.py` `dotnet.py` `deno.py` `generic.py` |
| `src/portico/kernel/config.py` | `agent.shared_env`、`env_root`、`env_cache_root`、`env_generations`、`env_mode`、`env_step_requires_approval` |
| `plugins/api_v1/portico_api_v1.py` | `_setup_worktree` 后 `attach`（线程池、失败只记事件不阻断）；`GET /projects/{id}/env`、`POST .../env/repair` |
| `plugins/api_v1/portico_api_v1_policy.py` | 新能力 `project_env`：`session_env(session_id) -> {root, bin, vars, links, steps}` |
| `plugins/tools_code/portico_tools_code.py` | env root 进 `extra_write`；`_build_env` 注入清单变量；`.venv` 软链提示 |
| `plugins/tools_jobs/portico_tools_jobs.py` | 后台命令同上（与前台一致） |
| `plugins/env/`（新） | `env_status` / `env_step` / `env_repair` |
| `src/portico/kernel/prompt.py` | `build_runtime_context` 增加 `## Shared environment` |
| `plugins/api_v1/migrations/019_session_env.sql` | `sessions.env_json`（钉住的代际） |
| 测试 | 清单解析/指纹/锁/代际/shebang/GC；CMake 与 node 各一条集成；围栏允许 env root |

顺手修：`plugins/tools_code/tools_code_linux.py:86` 的 `--ro-bind / /` 应在 `--tmpfs /tmp` 之前（现在 `/tmp` 只读，就是会话里那个 `Errno 30`）。

## 12. 分期

**Phase 1（通用核心，2–3 天）**
环境区骨架 + `env.toml` 解析 + 指纹/步骤/锁 + python、node 两个适配器 + attach + PATH/变量/提示词。
验收：zportico 新会话 2 秒内可用 `python -m pytest` 与 `npm run build`，不再触发 `ensurepip`。

**Phase 2（非 python 验证，3–4 天）**
cmake 适配器 + 工具链只读引用 + ccache；代际/钉住/`env_step`/`env_doctor`/GC。
验收：zos 与 riscv_sim 的新会话在**不 source 任何 env.sh** 的前提下 `cmake --build` 通过，ccache 命中率可见。

**Phase 3（铺开，按需）**
rust/go/java/ruby/php/dotnet/deno 适配器；项目页「环境」卡片（版本/代际/磁盘/修复）；`.portico/env.toml` 编辑与校验；全局缓存去重。

灰度顺序：zportico（py+node）→ zos/riscv_sim（cmake+交叉工具链）→ 其余项目。`shared_env: false` 一键退回现状。

## 13. 已定决策（v3，2026-12-28）

1. **清单位置**：仓库里的 `<repo>/.portico/env.toml`。跟着代码走、可 review、可复现；宿主只能禁用或收紧（`agent.env_manifest: require|ignore`），不能放宽。
2. **工具链来源**：只使用宿主提供的 `/opt/zportico/toolchain/<name>-<version>`，环境区不下载；缺了 doctor 报错，由部署方补装。
3. **写权限**：项目内所有会话可写；靠 `flock` 串行 + 代际钉住 + 全量审计保证互不破坏；敏感项目可单独设 `env_mode: read-only`。
4. **`-e` / 装项目自身**：默认禁止。共享环境只装第三方；项目自身走 `PYTHONPATH=<worktree>/src`；需要 console script 时生成 `env/bin/<name>` shim（`exec python -m <module>`）；确实需要 dist metadata 的项目，用会话私有 overlay（`<worktree>/.venv-local`，默认关闭，清单写 `env_overlay = true` 才允许）。

配套的 HTML 方案见 `docs/shared-env.html`。

## 14. 上线状态（2026-12-28，v0.1.143）

已部署并开启：

- 线上配置：`env_mode: shared`、`env_build_on_attach: true`、`env_keep_generations: 3`、`env_max_gb: 20`，`env_pip_index` / `env_npm_registry` 指向国内镜像；health 返回 0.1.143，22 个插件 active、0 failed。
- 宿主工具链：python 3.13.18、node 22.20.0、rust 1.83.0 / 1.101.0（riscv_sim 用 1.101，含 rustfmt/clippy/rust-src/wasm32/wasm-pack）、go 1.23.5、jdk 21.0.13.1、maven 3.9.16、cmake 4.0.3（包装 osz 自带 cmake）、ninja 1.10.1、gtest 1.11、pkg-config 0.29.2。
- 会话 PATH 会带上解析到的工具链 bin（v0.1.143 起），`cargo` / `go` / `mvn` / `cmake` 在 bash 里直接可用。
- riscv_sim 清单额外声明 `RUSTUP_HOME=/opt/zportico/toolchain/rustup` 与 `RUSTUP_TOOLCHAIN=1.101.0`，让 `rustup target list` 能看到 wasm32，并覆盖 `rust-toolchain.toml` 的 stable 别名。
- 三个项目的共享环境均已构建并通过冒烟：
  - zportico：`proj_949ca41f9b884650`，python/node ready，约 860 MB；
  - zos：`proj_1f591453dd5f4929`，`cmake:configure` ready（交叉工具链经 `OSZ_CROSS_*` 指向 `/workspaces/toolchain/osz`，QEMU 走 `QEMU_PATH`）；
  - riscv_sim：`proj_820c367c36ed4fda`，`rust:fetch` ready（CARGO_HOME 共享，约 117 MB）。
- 仓库清单：zportico、zos、riscv-sim 的 `.portico/env.toml` 均已提交并推送；zos 的清单用 cmake 4.0.3 + osz 交叉工具链，riscv-sim 用 rust 1.101.0。
- 代码已合入 main、tag `v0.1.142`；宿主按 `scripts/update-rollback-host.sh` 发布，配置备份在 `/opt/zportico/config/portico.yaml.bak.20261228-*`。

验证：新增 30 条用例；全量 `pytest` 1733 passed / 1 skipped / 1 failed（既有 macOS zgraph-tool-exec 环境问题）；CI 全量 pytest 与 E2E 76 passed。

下一步（未做）：Gradle 项目暂不支持；首次构建仍是串行单步，日志在 `envs/<project>/logs/`；宿主没有 cmake 的 pkg-config 等辅助工具，CMake 项目需要时再补。
