# graph_framework（zgraph）对 Portico MVP 的价值评估

> 核对对象：本地 `~/lczyzs/code/zgraph`，remote `github.com/chenyuxiangg/graph_framework`，HEAD `78b2fbd`（v0.5.0，2026-11-04）。
> 规模：Rust **89,494 行** + Python **5,333 行**；`zgraph-harness` 31,029 行、`zgraph-cli` 20,075、`zgraph-kernel` 13,947、`zgraph-trace` 12,693。
> 自述状态：`cargo test --workspace` 1295/0/6；e2e 174；pytest 203。
> 许可：`Cargo.toml` 声明 **Apache-2.0**；仓库根没有 `LICENSE` 文件，复制代码前补确认与 NOTICE。

## 0. 结论

**有帮助，但价值集中在「工具 / 沙箱 / 审计」这一层；它不是 Portico MVP 的替代品，也不建议作为依赖直接接入。**

- **值得借**：workspace jail 的路径规则、macOS Seatbelt 沙箱、8 个内置工具的语义与上限、工具审计字段、大量边界测试。把这几块移植进 `tools.code` / `WorkspaceFS`，工作量对应 MVP 的 A3/A4/A5（合计 7 人日）——**是换一种更稳的实现，不是额外加 6–8 天**；净增约 0–1 天，但能省掉最容易踩坑的 3–5 天返工，并显著抬高安全底线。
- **不建议直接接**：zgraph 是 **run-centric 的图工作流引擎**，Portico MVP 是 **session-centric 的聊天 agent**；Rust/Python 边界、没有 HTTP/Web、没有工具级审批，接进来会把 6 周的 MVP 拖成 10+ 周，还会出现两个 agent loop。
- **P2 再看**：如果 Portico 之后要做可复现工作流 / 多 agent 编排，zgraph 是很合适的 **workflow backend**；反过来，zgraph 也可以把 Portico 当多厂商 LLM provider。这两件事都不是 MVP。

---

## 1. 它已经解决了 MVP 的哪些难点

| zgraph 资产 | 位置 | 对 MVP 的价值 | 用法 |
|---|---|---|---|
| **Workspace jail** | `crates/zgraph-harness/src/builtin/jail.rs` | 词法拒绝 `..` → `canonicalize`（解析 symlink）→ 组件级前缀 → 只读/可写白名单 → 特殊文件拒绝；已经有 `path_escape` / `path_read_only` / `not_regular_file` 闭集 | **移植规则 + 测试** |
| **macOS Seatbelt 沙箱** | `builtin/sandbox.rs`（79 行 SBPL profile） | 固定 `/bin/bash --noprofile --norc -c`；workspace 读写、allow-path 只读、exec 目录收窄、网络默认全拒；preflight、进程组 SIGTERM→SIGKILL | **移植 profile（可选加分项）** |
| **文件工具** | `builtin/files.rs` | `read`/`write`/`edit`/`apply_patch`/`diff` 的完整语义：行号、二进制探测、utf-8 截断、32 KiB 结果、sha256、原子写、唯一匹配 | **移植语义与上限** |
| **搜索工具** | `builtin/search.rs` | `grep`：regex/fixed、`.gitignore`、隐藏文件、NUL 二进制跳过、单文件 ≤2 MiB、按 (path,line,column) 排序；`glob`：globset、只文件、确定排序 | **移植语义** |
| **bash 执行** | `builtin/bash.rs` | 固定 PATH、`HOME=workspace`、`TMPDIR=workspace/.tmp`、env 白名单（剔除 `BASH_ENV`/`LD_*`/`DYLD_*`/代理）、stdin=null、新进程组、2s 宽限后 SIGKILL、drain 2 MiB | **移植执行器** |
| **工具上限常量** | `constants.rs` | read 1 MiB / 10k 行；write 1 MiB；结果 32 KiB；grep 100 条；glob 1000/5000；bash 命令 8 KiB、最大 600s、stdout/stderr 各 16 KiB head+tail | **直接抄数值** |
| **Agent loop / 预算** | `agent_loop.rs`、`budget.rs` | 六状态循环、迭代上限 10、单响应最多 32 个 tool_call、tool timeout 30s、node 180s、上下文 0.8 安全系数、空响应连续 2 次才失败 | **参考，不替换现有管线** |
| **工具审计** | `crates/zgraph-trace/src/toolcall.rs` | `args_json`/`result_json`/`error_json` ≤32 KiB + 完整 sha256；bash stdout/stderr 16 KiB head+tail；side_effect path / cwd；truncated 标记 | **借到 `session_events`** |
| **测试与边界** | `jail.rs` 内联测试、`tests/tool_replay.rs` 等 | path escape、symlink 逃逸、hardlink 残余、二进制、超时、进程组 kill、嵌套沙箱、审计截断 | **照抄用例** |
| **MCP / skills** | `mcp/`、`skills.rs` | 外部工具与渐进披露技能；MVP 不做，P1 可参考 | 参考 |

一句话：**MVP 里“路径安全、命令沙箱、工具语义/截断”这三件最难的事，zgraph 已经做完并测过。** 这三件正好是 Portico 现在最薄的地方——`ScopedFS` 只有简单 containment，`bash` 还没有。

---

## 2. 为什么不能直接接进来

| 原因 | 具体表现 | 对 MVP 的影响 |
|---|---|---|
| **产品形态不同** | zgraph 是“图 + run”：`zgraph run graph.json`，节点是 `agent_call` / `human` / Python；没有 chat session、没有对话 SSE、没有按会话的 workspace | 要把它改造成聊天后端，等于再写一层 session/stream 适配 |
| **语言/进程边界** | Rust 内核 + Python worker；Portico 是 Python | 嵌入要 FFI 或子进程协议；MVP 多一个构建链和部署物 |
| **没有 HTTP/Web** | 只有 CLI 子命令：`validate` / `run` / `replay` / `trace` / `decide`；没有 serve/WebSocket/SSE | Portico 的 Web UI 仍要自己写；zgraph 无法直接当后端 |
| **审批模型不同** | zgraph 是 run 启动时 opt-in（`--allow-builtin-tools` / `--allow-bash`）+ 沙箱；`human` 是图节点 | Portico 要“每次写/命令人工批准 + 会话授权”，语义对不上 |
| **重复 agent loop** | zgraph 已有完整 harness（loop/tools/budget/retry/MCP/skills） | Portico 管线也有工具循环/审批/压缩；两个都跑会互相打架 |
| **依赖成本** | 89k 行 Rust、Rust 1.99、约 1,295 个测试；当前机器有 target 但版本演进快 | MVP 不需要为 8 个工具引入整个图引擎 |

**结论**：zgraph 适合做“参考实现”或“未来的工作流后端”，不适合做 MVP 的运行时依赖。

---

## 3. 建议的用法

### 3.1 MVP：移植规则，不引依赖（对应 A3/A4/A5 的 7 人日，净增 0–1 天）

1. **`WorkspaceFS`（2 天）**  
   按 `jail.rs` 的顺序实现：拒绝 `..` → `realpath` → 组件级前缀 → 只读/可写白名单 → 特殊文件拒绝。  
   测试照抄：`..`、绝对路径、symlink 内/外、hardlink 残余、目录当文件、不存在、超长路径。  
   这比现在 `ScopedFS` 的 `target == root or root in target.parents` 严谨得多。

2. **`read`/`write`/`edit`（2 天）**  
   抄 `files.rs` 的语义与上限：read 1 MiB / 10k 行、二进制探测、行号；write 1 MiB、原子临时文件 + rename；edit 唯一匹配、0/多匹配结构化错误；结果统一 32 KiB；diff 用 `difflib`。  
   `apply_patch` 可以不做（MVP 用 `edit`），但 `diff` 的展示元数据要留。

3. **`grep`/`glob`（1 天）**  
   按 `search.rs`：`.gitignore`、隐藏文件、NUL 跳过、单文件 2 MiB、结果排序、grep 100 条 / glob 1000 条、32 KiB。  
   Python 侧用 `pathlib` + `fnmatch`/`re` 即可，不引 `ripgrep`。

4. **`bash` 执行器（1–2 天）**  
   抄 `bash.rs` 的 env 白名单、`HOME`/`TMPDIR` 重写、stdin=null、新进程组、SIGTERM 2s→SIGKILL、stdout/stderr 16 KiB head+tail、命令 8 KiB、最大 600s。  
   **MVP 先做“审批 + jail”，Seatbelt 作为可选开关**；如果时间够，再把 `sandbox.rs` 的 profile 翻成 `sandbox-exec -p` 包装。

5. **审计字段（0.5 天）**  
   `session_events` / `messages.meta` 里加：`args_sha256`、`result_sha256`、`truncated`、`side_effect_path`、`bash.exit_code/stdout/stderr`。  
   不用抄整张 `tool_calls` 表，借字段即可。

6. **测试用例（1 天）**  
   把 `jail.rs` 的边界用例翻成 pytest；`tests/tool_replay.rs` 的“只读工具重放”思路可留到 P1。

> 这些工作本来就在 MVP 的 A3/A4/A5 里；移植 zgraph 的成熟规则不会增加总排期，反而减少返工。  
> 不建议为了“复用工具”而引入 Rust 构建链——MVP 的 6 周经不起。

### 3.2 P2：作为工作流后端

如果 Portico 之后要做“可复现工作流 / 多 agent / 定时任务”，zgraph 是现成引擎：

- Portico Web 发起 run → 调 `zgraph run`（子进程）→ 读 `trace` 表 / `--stream` 输出 → 回显；
- 需要给 zgraph 加一个 HTTP/SSE 包装，或让 Portico 轮询 trace；
- 这时 zgraph 的 `agent_call` / `human` / Python 节点 / replay 才有意义。

**但这不是 MVP**：MVP 的 chat 与 zgraph 的 run 是两种产品形态。

### 3.3 反向互补：zgraph 用 Portico 当 provider

zgraph 的 `genai` adapter 可以指向 OpenAI 兼容端点；Portico 已经有 LiteLLM 多厂商路由。  
给 Portico 补一个 `/v1/chat/completions` 兼容端点，zgraph 用户就能用 MiniMax / 智谱。  
这件事对 Portico MVP 没有直接帮助，但成本低，是一个自然的互补点。

---

## 4. 一个 3 天验证计划（不改 zgraph、不引依赖）

- **Day 1**：读 `jail.rs` / `sandbox.rs` / `files.rs` / `search.rs` / `bash.rs` / `constants.rs`，列出要移植的规则、上限、测试清单。
- **Day 2**：在 Portico 写 `WorkspaceFS` + 单测（逃逸、symlink、敏感文件、目录、超长路径），替换现有 `ScopedFS` 在工具层的使用。
- **Day 3**：写 `bash` 的进程组/超时/env 白名单 + 可选 Seatbelt 包装；用 pytest + 真实命令验证；如果时间不够，Seatbelt 留 P1，MVP 先保证“审批 + jail”。

验收：`pytest` 里新增 ≥10 个边界用例全绿；`bash` 超时/取消不留孤儿进程；工作区外读写全部拒绝。

---

## 5. 对 MVP 文档的调整建议

- `docs/mvp-scope.md` 的 §3.3 / §3.4 增加一句：“路径围栏、工具上限、bash 进程管理参考 zgraph 的 `builtin/*`，按 Apache-2.0 保留声明；MVP 不引入 Rust 依赖。”
- 工具上限改为 zgraph 的成熟值：read 1 MiB/10k 行、结果 32 KiB、bash 命令 8 KiB/最大 600s/输出 16 KiB head+tail；比现在文档里的 200KB/20KB 更有依据。
- 排期不变：移植工作吸收进 A3/A4/A5；如果加 Seatbelt，+1–2 天，作为 MVP 加分项而不是阻塞项。

---

## 6. 风险与注意

1. **hardlink 残余**：zgraph 明确接受“hardlink 到 jail 外 inode”的残余风险（`ISSUE-167`）；Portico 移植时要同样写进已知限制，别宣称“完全隔离”。
2. **Seatbelt 仅 macOS**：Linux/Windows 上 zgraph 是 fail-closed（`sandbox_unavailable`），没有 fallback；Portico 如果跨平台，要明确“无沙箱，仅审批 + jail”。
3. **许可**：`Cargo.toml` 是 Apache-2.0，但仓库根没有 `LICENSE`；复制代码/模板前补 LICENSE/NOTICE，尤其是 SBPL profile 这种“整段抄”的部分。
4. **不要抄整张 trace schema**：Portico 的 `session_events` 更简单；只借工具审计字段，别把 run/node/instance 那套图模型带进来。
5. **不要同时跑两个 loop**：zgraph 的 `agent_loop` 与 Portico 的 `_run_rounds` 只能选一个；MVP 选 Portico 的，zgraph 只做参考。

---

## 7. 一句话回答

**有。** 它把 Portico MVP 最难的“路径 jail + 命令沙箱 + 8 个工具语义 + 审计字段 + 边界测试”已经做完了；但它是 run-centric 的 Rust 图引擎，不是 chat session 后端。  
**正确用法是“抄规则、抄测试、抄上限”，不是“接进来当运行时”。** 先花 2–3 天把 `WorkspaceFS` 和 `bash` 安全做扎实，MVP 的质量会明显不一样；等 P2 真要做工作流，再考虑把 zgraph 当后端。
