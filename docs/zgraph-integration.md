# 直接集成 graph_framework（zgraph）：可行性与方案

> 结论：**能做。** 但"直接集成"有三种层级，代价和保留的东西完全不同。
> 推荐 **L1：把 zgraph 当沙箱工具执行器**（2 周左右），Portico 继续做会话/管线/审批/UI。
> 不建议在 MVP 阶段做 **L2：把 zgraph 当聊天 agent 引擎**（6–8 周，且会丢掉按工具审批和聊天历史）。
> **L3：PyO3 代码级嵌入**（4–6 周）不推荐。

---

## 0. 先定义"集成"

| 层级 | 做法 | 工作量 | 保留 Portico 会话/审批/UI | 保留 zgraph 工具/沙箱 | MVP 适用 |
|---|---|---|---|---|---|
| **L1 工具执行器** | 新增 `zgraph-tool-exec` 辅助二进制；Portico 每次工具调用走子进程 JSON | **~2 周** | ✅ 全部保留 | ✅ 全部保留 | ✅ **推荐** |
| **L2 Agent 引擎** | Portico 每轮调 `zgraph run`，由 zgraph 的 `agent_call` 跑 loop/tools | 6–8 周 | ❌ 会话/审批要重做 | ✅ | ❌ 不建议 |
| **L3 代码嵌入** | PyO3 把 `zgraph-harness` 编成 Python 扩展 | 4–6 周 | ✅ | ✅ | ❌ 版本耦合 |

---

## 1. L1：zgraph 当沙箱工具执行器（推荐）

### 1.1 架构

```
Portico Web / API / SSE
  └─ Portico pipeline（会话、turn、审批、压缩、计量）
       └─ tools.code 插件（Portico 侧）
            └─ zgraph-tool-exec（Rust 辅助二进制，一次调用一进程）
                 └─ zgraph-harness::BuiltinToolSet
                      ├─ WorkspaceJail（路径围栏）
                      ├─ macOS Seatbelt（bash 沙箱）
                      └─ 8 个内置工具：read/write/edit/apply_patch/diff/grep/glob/bash
```

- **Portico 仍然拥有**：会话、消息、turn、LLM 流、工具审批、UI、压缩、计量。
- **zgraph 只负责**：给定 workspace + tool + args，执行一次工具，返回 JSON。
- **审批顺序不变**：模型发起 `write`/`edit`/`bash` → Portico 挂起审批 → 用户批准 → Portico 才调用 helper。helper 本身不做审批，只做 jail/沙箱。
- **没有图、没有 run、没有 trace 依赖**：不需要 `graph.json`、不需要 zgraph 的 SQLite。

### 1.2 zgraph 侧改动（约 3–4 天）

新增一个独立 binary crate：`crates/zgraph-tool-exec`（不改现有内核）。

它只做四件事：

1. 解析一次 JSON 请求；
2. 用 `BuiltinToolSet::new_with_paths(workspace, allow_paths, allow_write_paths, enable_file_tools, bash)` 构造工具集；
3. 调 `set.call(tool_name, &args)`（公开 API，返回紧凑 JSON 字符串）；
4. 把结果/错误写成 JSON。

请求：

```json
{
  "workspace": "/Users/me/code/demo",
  "allow_paths": [],
  "allow_write_paths": [],
  "allow_bash": true,
  "tool": "builtin__read",
  "args": { "path": "src/calc.py" },
  "bash_timeout_ms": 120000
}
```

成功响应：

```json
{ "ok": true, "content": { "path": "src/calc.py", "content": "...", "truncated": false } }
```

失败响应：

```json
{ "ok": false, "error": { "code": "path_escape", "message": "..." } }
```

另外提供：

```bash
zgraph-tool-exec --list   # 输出 ToolDef[]（name/description/parameters/timeout_ms）
zgraph-tool-exec --version
```

`BuiltinToolSet` / `BashOptions` 已经是 `zgraph-harness` 的公开导出（`lib.rs` 里 `pub use builtin::{BashOptions, BuiltinToolSet}`），所以**不需要改 zgraph 内核**；新增的是 CLI/包装层。

测试：临时 workspace 上的 read/write/edit/grep/glob/bash；路径逃逸、symlink、二进制、超时、沙箱不可用；`--list` schema 稳定。

### 1.3 Portico 侧改动（约 5–6 天）

新增 `plugins/tools_code/`：

- 读配置 `agent.zgraph_tool_bin`（默认从 `PATH` 找 `zgraph-tool-exec`，找不到就 `plugin check` 失败并提示构建命令）；
- 启动时调 `--list` 拿工具 schema，映射成 Portico 的 `ToolSpec`（`builtin__read` → 模型可见的 `read`，以此类推）；
- `execute(name, args, context)`：
  - 从 `context` 取会话 workspace（Portico 的 `WorkspaceFS` 校验后传入，不信任客户端）；
  - `asyncio.create_subprocess_exec` 调 helper，stdin 写 JSON，`asyncio.wait_for` 超时，stdout 读 JSON；
  - 成功 → `ToolOutcome(status="ok", output=render(content), meta=...)`；
  - 失败 → 把 `error.code` 映射成 `status`（`path_escape`/`invalid_args`/`timeout`/`sandbox_unavailable` 等），回灌给模型；
- 审批沿用 `tool_runtime`：`write`/`edit`/`bash` 的 `requires_approval=True`；`read`/`glob`/`grep` 为 False；
- diff：`write`/`edit` 在调用前读原文件（Portico 侧），调用后用 `difflib` 生成 unified diff，放进 `meta.diff`；不依赖 zgraph 的 `builtin__diff`；
- 配置：

```yaml
agent:
  zgraph_tool_bin: "/usr/local/bin/zgraph-tool-exec"  # 或留空走 PATH
  allow_bash_sandbox: true        # false = 不注册 bash（fail closed）
  zgraph_version: "0.5.0"         # 启动时校验
```

- 测试：假 helper（脚本）跑单测；真实 helper 用 `ZGRAPH_TOOL_BIN` 门控跑 E2E；路径逃逸/超时/拒绝不执行。

### 1.4 部署

- 构建：`cargo build -p zgraph-tool-exec --release`；产物和 Portico 一起打包（macOS arm64 先行）。
- 版本：Portico 启动时 `zgraph-tool-exec --version` 必须匹配配置的 `zgraph_version`，不匹配直接报错，避免协议漂移。
- 平台：macOS 有 Seatbelt；Linux 上 `allow_bash_sandbox=true` 会失败（zgraph fail-closed），此时要么关闭 bash、要么用 Portico 自己的“审批 + 无沙箱”fallback（建议默认关闭）。
- 运行期不要求 Rust 工具链，只需要这个二进制。

### 1.5 为什么值得

| 收益 | 说明 |
|---|---|
| 安全 | 直接拿到 zgraph 已验证的 jail + Seatbelt，不用在 Python 里重写路径/进程组/SBPL |
| 工具质量 | read/write/edit/grep/glob/bash 的边界（二进制、截断、CAS、原子写、ignore）都是现成的 |
| 未来可升级 | zgraph 工具改进可以直接通过升级二进制获得，不用 Portico 重写 |
| 保留产品 | 会话、审批、UI、SSE、压缩、计量仍归 Portico；不被 zgraph 的 run 模型绑死 |
| 可回退 | helper 是独立进程，出问题可以切回 Python 工具实现（保留接口） |

### 1.6 风险

| 风险 | 对策 |
|---|---|
| 每次调用一个进程，延迟 | 先测量；单次通常 10–50ms，MVP 可接受；>100ms 再考虑 daemon/JSON-RPC 常驻 |
| 跨语言调试 | helper 返回结构化 `error.code`；Portico 日志记录 request/response 摘要（不含敏感内容） |
| 版本漂移 | 固定 zgraph tag（v0.5.0）+ `--version` 校验；升级走单独 PR |
| 工具名/输出格式耦合 | `--list` 取 schema；对 `content` 做 Portico 侧 schema 校验 |
| 二进制分发 | macOS 先做；Linux/Windows 后续；缺失时 `plugin check` 明确失败 |
| 许可 | zgraph Apache-2.0；分发 helper 时附 LICENSE/NOTICE；Portico 侧保留声明 |

---

## 2. L2：zgraph 当聊天 agent 引擎（不建议 MVP）

如果目标是“让 zgraph 跑整个 agent loop”，需要先解决四个硬问题：

1. **没有多轮消息**：`agent_call` 的输入是 `system + 单条 user JSON`（`assemble_initial_messages`），没有 `messages` 数组。聊天历史要么塞进 user JSON（模型看到的是“一段文本”），要么改 zgraph 的 `AgentConfig`/`assemble`（Rust 改动，会影响 trace/replay 的冻结语义）。
2. **没有工具级审批**：zgraph 是 run 启动时 `--allow-builtin-tools` / `--allow-bash` + 沙箱；`human` 是图节点，不是“这次 write 要不要批准”。Portico 的审批 UI 无法插进 zgraph 的 tool loop，除非给 zgraph 加 hook（Rust）。
3. **没有聊天流协议**：`zgraph run --stream` 输出 token delta 到 stdout，工具事件走 stderr/trace；没有 SSE/JSON 事件流；Portico 要写一个脆弱的 stdout 解析器。
4. **run ≠ session**：每次 turn 是一个 run；会话恢复、多轮上下文、审批挂起跨请求，都要在 Portico 侧重做映射。

要做成，需要：zgraph 增加 `messages` 输入（2–4 天）+ 流式 JSON 事件协议（3–5 天）+ 工具审批 hook（4–6 天）+ Portico 适配（5–8 天），合计 **6–8 周**，而且会失去“Portico 自有 loop/审批”的优势。**不适合 6 周的 MVP。**

> 如果未来要做“可复现工作流 / 多 agent / 定时任务”，L2 可以换个形态：Portico 只发起 `zgraph run` 并展示 trace，不把聊天塞进图。这属于 P2。

---

## 3. L3：PyO3 嵌入（不推荐）

把 `zgraph-harness` 编成 Python 扩展，直接调 `HarnessExecutor`/`BuiltinToolSet`。技术上可行，但：

- PyO3 + tokio 运行时 + `Send`/`GIL` 边界，2–3 周起步；
- zgraph 的 API 不是为嵌入设计的（`HarnessCtx`、`NodeContext`、trace 写入）；
- 版本升级要重新编译，和 Python 包生命周期耦合；
- 对 MVP 没有额外收益（L1 已经能拿到工具/沙箱）。

---

## 4. 推荐落地顺序

### 第 1 周：只接 bash 沙箱（最小垂直切片）

- zgraph：`zgraph-tool-exec` 支持 `builtin__bash` + `--list`；
- Portico：`tools_code` 只注册 `bash`，审批沿用现有；
- 验收：真实命令在 Seatbelt 下跑；超时/取消 kill 进程组；路径逃逸拒绝；`rm -rf` 类命令需审批。

### 第 2 周：接文件/搜索工具

- zgraph：helper 支持 read/write/edit/grep/glob；
- Portico：工具 schema 映射、diff 计算、meta 展示、错误映射；
- 验收：MVP 第 1 节的 7 条链全过；路径/symlink/二进制/超时测试全绿。

### 第 3 周（可选）：打磨

- helper 常驻模式（如果进程开销明显）；
- Linux 构建；
- 版本校验/doctor/文档；
- 失败回退到 Python 工具。

总计 **~2 周（10 人日）**；相对 MVP 的 A3/A4/A5（7 人日）净增 **3 人日**，但换来沙箱和 8 个成熟工具。MVP 总排期从 6–7 周变成 **7–8 周**。

---

## 5. 需要你确认的三件事

1. **集成的目标**：是"用 zgraph 的工具/沙箱"（L1，推荐），还是"用 zgraph 跑 agent"（L2）？
2. **平台**：MVP 先 macOS（Seatbelt 可用）还是必须同时 Linux？（决定 bash 是否有沙箱）
3. **二进制分发**：接受 Portico 仓库里带一个预编译 `zgraph-tool-exec`，还是构建时 `cargo build`（要求 Rust 1.99）？

如果确认 L1 + macOS 优先，我可以直接给出：
- `zgraph-tool-exec` 的 Rust 代码骨架（新 crate + JSON 协议 + 测试）；
- Portico 的 `tools_code` 插件骨架（配置、清单、子进程 runner、错误映射）；
- 一份 2 周的验收清单。

---

## 6. 一句话

**能做，而且 L1 是"直接集成"里性价比最高的：zgraph 出工具和沙箱，Portico 出会话、审批和 UI。**  
不要把 zgraph 当聊天引擎（L2）：它没有多轮 messages、没有工具级审批、没有 SSE；为了这些改 zgraph，成本比在 Portico 里接一个 helper 高一个数量级。
