"""agent.graph：节点 MCP 工具装载测试（P1）。"""

from __future__ import annotations

from portico.kernel.graph import GraphDefinition
from portico.kernel.tooling import ToolSpec
from portico.kernel.types import CanonicalRequest, StreamEvent


class _FakeMcp:
    def resolve(self, servers, allow):
        return [
            ToolSpec(
                name="mcp__jira__search",
                description="search",
                parameters={"type": "object", "properties": {}},
                provider="mcp.runtime",
            )
        ]


class _Caps:
    def __init__(self) -> None:
        self.mcp = _FakeMcp()

    def get(self, name: str):
        return self.mcp if name == "mcp_runtime" else None


class _Runtime:
    def __init__(self) -> None:
        self.requests: list[CanonicalRequest] = []
        self.capabilities = _Caps()

    async def stream_chat(self, req: CanonicalRequest, rc):
        self.requests.append(req)
        yield StreamEvent(type="text.delta", index=0, text="{}")
        yield StreamEvent(type="end", finish_reason="stop")


def _graph() -> dict:
    return {
        "id": "mcpdemo",
        "version": "1.0",
        "name": "mcpdemo",
        "review": {"enabled": False},
        "nodes": [
            {"id": "enter", "type": "enter"},
            {
                "id": "a",
                "type": "step",
                "step": "a",
                "mcp": {"servers": ["jira"], "allow": ["mcp__jira__search"]},
            },
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        "edges": [
            {"from": "enter", "to": "a"},
            {"from": "a", "to": "end"},
        ],
    }


async def test_node_mcp_tools_attached(service, graph_controller_cls):
    runtime = _Runtime()
    service.register_model(GraphDefinition.model_validate(_graph()))
    service.bind("s1", "mcpdemo")
    controller = graph_controller_cls(service, runtime=runtime)
    controller.bind(
        CanonicalRequest(id="r1", trace_id="t1", conversation_id="s1", model="fake")
    )
    await controller.execute("graph_activate", {"node_id": "enter"}, context={"session_id": "s1"})
    await controller.execute(
        "graph_complete", {"node_id": "enter", "output": {}}, context={"session_id": "s1"}
    )
    await controller.execute("graph_dispatch", {"node_id": "a"}, context={"session_id": "s1"})
    request = runtime.requests[0]
    assert [tool.name for tool in request.tools] == ["mcp__jira__search"]
