"""agent.graph 插件：图资产目录 + 会话绑定 + 运行态持久化（M1）。

M2 将在此插件上叠加 `graph_controller`（主 Agent 监督者）。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from portico_agent_graph_controller import GraphController
from portico_agent_graph_service import GraphService
from portico_agent_graph_store import GraphStore
from pydantic import BaseModel, ConfigDict

from portico.kernel.graph import GRAPH_CONTROLLER_CAPABILITY, GRAPH_ENGINE_CAPABILITY
from portico.kernel.storage import migrate
from portico.kernel.tooling import TOOL_PROVIDER_CAPABILITY
from portico.sdk import PluginBase

LOGGER = logging.getLogger("portico.plugin.agent.graph")

PLUGIN_ID = "agent.graph"


class Config(BaseModel):
    """插件配置（`plugins.agent.graph.config`）。"""

    model_config = ConfigDict(extra="forbid")

    db_name: str = "graph.db"


class Plugin(PluginBase):
    """图引擎插件：注册 `graph_engine` 能力。"""

    config_model = Config

    def __init__(self) -> None:
        self._service: GraphService | None = None
        self._controller: GraphController | None = None
        self._conn: Any = None

    async def setup(self, ctx: Any) -> None:
        conn = ctx.storage.sqlite(name=ctx.config.db_name)
        try:
            migrate(conn, PLUGIN_ID, Path(__file__).parent / "migrations")
        except Exception:
            conn.close()
            raise
        self._conn = conn
        service = GraphService(GraphStore(conn))
        controller = GraphController(service, runtime=ctx.runtime)
        agent = getattr(ctx.runtime.config, "agent", None)
        paths = list(getattr(agent, "graph_paths", []) or [])
        try:
            service.load_from_paths(paths)
        except Exception as exc:  # noqa: BLE001 - 图资产问题不拖垮插件启动
            LOGGER.warning("图资产加载失败：%s", exc)
        self._service = service
        self._controller = controller
        ctx.capabilities.provide(GRAPH_ENGINE_CAPABILITY, service, priority=10)
        ctx.capabilities.provide(GRAPH_CONTROLLER_CAPABILITY, controller, priority=10)
        ctx.capabilities.provide(TOOL_PROVIDER_CAPABILITY, controller, priority=30)

    async def teardown(self) -> None:
        self._service = None
        self._controller = None
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None


__all__ = ["Config", "GraphService", "GraphStore", "Plugin"]
