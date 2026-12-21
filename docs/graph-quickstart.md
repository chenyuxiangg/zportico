# zportico_with_graph 快速开始

> 设计见 [`docs/design/zportico-with-graph.html`](design/zportico-with-graph.html)。本文只讲「怎么把它跑起来」。

## 1. 让平台发现图资产

图资产是 `.json` 文件，按 `agent.graph_paths` 扫描（目录或 glob）：

```yaml
agent:
  graph_paths:
    - ./examples/graphs
```

启动时加载；也可调 `POST /api/v1/graph-models/rescan` 重扫。示例图：[`examples/graphs/software_sop.json`](../examples/graphs/software_sop.json)。

## 2. 注册 / 查看图模型

```bash
# 列出
curl -s http://127.0.0.1:8787/api/v1/graph-models
# 详情（含编译态与 dsl_json）
curl -s http://127.0.0.1:8787/api/v1/graph-models/software_sop
# 注册（body 为图定义 JSON）
curl -s -X POST http://127.0.0.1:8787/api/v1/graph-models \
  -H 'content-type: application/json' --data @examples/graphs/software_sop.json
```

## 3. 创建会话时绑图（对话中不能改绑）

```bash
curl -s -X POST http://127.0.0.1:8787/api/v1/sessions \
  -H 'content-type: application/json' \
  -d '{"title":"SOP 演示","graph_model_id":"software_sop"}'
```

拿到 `id` 后正常发消息（`POST /api/v1/chat/stream`），主 Agent 就会按图推进。

## 4. 看运行态

```bash
curl -s http://127.0.0.1:8787/api/v1/sessions/<session_id>/graph
```

前端：「新建会话」旁的「新会话图模型」下拉选择图；对话页顶部 `GraphPanel` 实时显示节点状态（点击节点看产出/错误），侧栏页脚「图模型」可编辑 JSON。

## 5. 真实模型联调（需要 API key）

```bash
export DEEPSEEK_API_KEY=...      # 或配置 models.yaml 里对应的 key 环境变量
uv run portico serve             # 默认 127.0.0.1:8787
```

然后按 §3 建一个绑定 `software_sop` 的会话，发一句需求，观察 `GraphPanel` 节点依次 Running→Completed，最后 `__review__` 复盘节点产出。`failure_policy` 设为 `recover` 可观察失败重试/降级。

## 6. 审批模式（子 Agent 工具）

`~/.portico/portico.yaml` 的 `agent` 段（也可在设置页「沙箱与 agent」或输入框右下角切换）：

```yaml
agent:
  approval_mode: partition     # manual | auto | partition | always
  auto_approve:                # 仅 partition 生效：命中的工具直接放行
    - read_text_file
    - grep
    - mcp__jira__*
```

- `manual`（默认）：按工具自己的 `requires_approval` 问；
- `auto`：一律不问；
- `partition`：白名单 `auto_approve` 内放行、其余一律问（支持 `mcp__*` 通配）；
- `always`：一律问（保留的旧模式）。

> 子 Agent 的工具集：派发时会带上工具运行时里**除图控制工具外的全部工具**（含 `read_text_file` / `write` / `edit` / `bash` / `grep` / `glob`），外加节点 `mcp` 允许的 MCP 工具。子 Agent 没有人工确认入口，需要审批的调用会被**自动拒绝**并回写「权限范围在派发时固定」的说明——要让子 Agent 用这些工具，请把 `approval_mode` 设为 `auto`，或用 `partition` + `auto_approve` 放行所需工具（如 `read_text_file`、`bash`）。

## 7. 已知限制

- **澄清回环**：`graph_ask_user` 目前把问题返回给主 Agent 转述，用户下一条消息即回答（未走 `tool_resume` 的自由文本答案回填；需要时再改核心审批链路）。
- **两套人工入口**：图里的人工节点（`graph_human` / `graph_ask_user`）走的是**图自己的**等待态，在图面板上「采纳/驳回 + 回答」；而对话里的 `ask_user` 工具走**提问通道**，在聊天区渲染「问题 + 候选项 + 自由输入」，答案直接回灌给模型。两者措辞刻意分开（采纳/驳回 vs 允许/拒绝），因为它们判的不是一件事。
- **图更新**：已绑定会话继续用绑定时的 `dsl_json`（「用旧图」），新会话才用新图。
- **前端编辑器**：v1 是 JSON 文本编辑；拖拽式可视化节点编辑器待后续。
- **恢复**：网关重启后 `Running` 节点回退 `Ready`，`side_effect=non_idempotent` 的节点转 `WaitingHuman` 等人工确认。
