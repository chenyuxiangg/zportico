"""图模型相关能力名（内核与插件之间只通过这些常量发现彼此）。"""

from __future__ import annotations

#: 图引擎能力：图资产目录 + 会话绑定 + 运行态持久化。
GRAPH_ENGINE_CAPABILITY = "graph_engine"
#: 图控制器能力：主 Agent 监督者（M2 提供）。
GRAPH_CONTROLLER_CAPABILITY = "graph_controller"
#: MCP 运行时能力：server 注册表 + 工具发现/执行（P1 提供）。
MCP_RUNTIME_CAPABILITY = "mcp_runtime"
