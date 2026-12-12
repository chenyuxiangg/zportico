"""agent.graph：子 Agent 派发 / skill 装载 / 复盘输入测试（M3）。"""

from __future__ import annotations

from typing import Any

import pytest

from portico.kernel.graph import GraphDefinition, GraphRunError, NodeStatus
from portico.kernel.tooling import ToolSpec
from portico.kernel.types import CanonicalRequest, StreamEvent


class _FakeSkill:
    name = "build"
    body = "构建步骤说明"


class _FakeSkills:
    def __init__(self) -> None:
        self.loaded: list[tuple[str, str | None]] = []

    def load(self, name: str, workspace: str | None = None) -> _FakeSkill:
        self.loaded.append((name, workspace))
        return _FakeSkill()


class _FakeToolRuntime:
    def list_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="read_text_file",
                description="read",
                parameters={"type": "object", "properties": {}},
                provider="tools.code",
            ),
            ToolSpec(
                name="graph_complete",
                description="graph control",
                parameters={"type": "object", "properties": {}},
                provider="agent.graph",
            ),
        ]


class _FakeCapabilities:
    def __init__(self, skills: Any = None) -> None:
        self._skills = skills
        self._tools = _FakeToolRuntime()

    def get(self, name: str) -> Any:
        if name == "skills":
            return self._skills
        if name == "tool_runtime":
            return self._tools
        return None


class _FakeRuntime:
    def __init__(self, text: str = '{"ok": true}', skills: Any = None) -> None:
        self.requests: list[CanonicalRequest] = []
        self.text = text
        self.capabilities = _FakeCapabilities(skills)

    async def stream_chat(self, req: CanonicalRequest, rc: Any):
        self.requests.append(req)
        yield StreamEvent(type="text.delta", index=0, text=self.text)
        yield StreamEvent(type="end", finish_reason="stop")


def graph_dict(*, review: bool = False, model: str | None = None, skill: str | None = None) -> dict:
    node_a: dict[str, Any] = {"id": "a", "type": "step", "step": "do a"}
    if model is not None:
        node_a["model"] = model
        node_a["reasoning_effort"] = "high"
    if skill is not None:
        node_a["skill"] = skill
    return {
        "id": "demo",
        "version": "1.0",
        "name": "demo",
        "review": {"enabled": review},
        "nodes": [
            {"id": "enter", "type": "enter"},
            node_a,
            {"id": "b", "type": "step", "step": "do b"},
            {"id": "end", "type": "end", "inputs": [{"port": "in"}]},
        ],
        "edges": [
            {"id": "e1", "from": "enter", "to": "a"},
            {"id": "e2", "from": "a", "to": "b"},
            {"id": "e3", "from": "b", "to": "end"},
        ],
    }


def _req(session_id: str = "s1") -> CanonicalRequest:
    return CanonicalRequest(id="r1", trace_id="t1", conversation_id=session_id, model="fake")


def _bind(service, graph_controller_cls, runtime, data: dict):
    service.register_model(GraphDefinition.model_validate(data))
    service.bind("s1", "demo")
    controller = graph_controller_cls(service, runtime=runtime)
    controller.bind(_req())
    return controller


async def _enter(controller) -> None:
    await controller.execute(
        "graph_activate", {"node_id": "enter"}, context={"session_id": "s1"}
    )
    await controller.execute(
        "graph_complete", {"node_id": "enter", "output": {"q": 1}}, context={"session_id": "s1"}
    )


async def test_dispatch_step_node(service, graph_controller_cls):
    runtime = _FakeRuntime(text='{"summary": "ok"}')
    controller = _bind(service, graph_controller_cls, runtime, graph_dict())
    await _enter(controller)
    result = await controller.execute(
        "graph_dispatch", {"node_id": "a"}, context={"session_id": "s1"}
    )
    assert result.value["status"] == "Completed"
    assert result.value["output"] == {"summary": "ok"}
    request = runtime.requests[0]
    assert request.conversation_id.startswith("s1/node/a/")
    assert "node_step" in {block.name for block in request.system_blocks}
    assert request.model == "fake"
    # 计量按节点记账：node_id 透传到子请求元数据（meter 读它写 usage.node_id）
    assert request.metadata["node_id"] == "a"


async def test_dispatch_child_gets_code_tools_but_not_graph_tools(service, graph_controller_cls):
    runtime = _FakeRuntime(text='{"ok": true}')
    controller = _bind(service, graph_controller_cls, runtime, graph_dict())
    await _enter(controller)
    await controller.execute("graph_dispatch", {"node_id": "a"}, context={"session_id": "s1"})
    request = runtime.requests[0]
    names = [tool.name for tool in request.tools]
    assert "read_text_file" in names
    assert "graph_complete" not in names


async def test_dispatch_uses_node_model_and_effort(service, graph_controller_cls):
    runtime = _FakeRuntime()
    controller = _bind(
        service, graph_controller_cls, runtime, graph_dict(model="deepseek/x")
    )
    await _enter(controller)
    await controller.execute("graph_dispatch", {"node_id": "a"}, context={"session_id": "s1"})
    request = runtime.requests[0]
    assert request.model == "deepseek/x"
    assert request.params.reasoning_effort == "high"


async def test_dispatch_injects_skill(service, graph_controller_cls):
    skills = _FakeSkills()
    runtime = _FakeRuntime(skills=skills)
    controller = _bind(
        service, graph_controller_cls, runtime, graph_dict(skill="build")
    )
    await _enter(controller)
    await controller.execute("graph_dispatch", {"node_id": "a"}, context={"session_id": "s1"})
    request = runtime.requests[0]
    skill_blocks = [block for block in request.system_blocks if block.name == "node_skill"]
    assert skill_blocks and "构建步骤说明" in skill_blocks[0].text
    assert skills.loaded and skills.loaded[0][0] == "build"


async def test_dispatch_review_uses_full_process(service, graph_controller_cls):
    runtime = _FakeRuntime(text='{"review": "ok"}')
    controller = _bind(service, graph_controller_cls, runtime, graph_dict(review=True))
    await _enter(controller)
    await controller.execute("graph_dispatch", {"node_id": "a"}, context={"session_id": "s1"})
    await controller.execute("graph_dispatch", {"node_id": "b"}, context={"session_id": "s1"})
    review_node = "__review__"
    assert controller._run("s1").node_states[review_node].status is NodeStatus.Ready
    await controller.execute(
        "graph_dispatch", {"node_id": review_node}, context={"session_id": "s1"}
    )
    review_request = runtime.requests[-1]
    text = review_request.items[0].text()
    assert "复盘节点" in text
    assert "过程" in text
    assert "a [" in text and "b [" in text


async def test_advance_dispatches_ready_steps(service, graph_controller_cls):
    runtime = _FakeRuntime(text="{}")
    controller = _bind(service, graph_controller_cls, runtime, graph_dict())
    await _enter(controller)
    result = await controller.execute("graph_advance", {}, context={"session_id": "s1"})
    dispatched = [entry["node_id"] for entry in result.value["dispatched"]]
    assert dispatched == ["a"]
    run = service.run_for("s1")
    assert run.node_states["a"].status is NodeStatus.Completed
    assert run.node_states["b"].status is NodeStatus.Ready
    # 第二次 advance 派发 b（依赖推进后）
    result2 = await controller.execute("graph_advance", {}, context={"session_id": "s1"})
    assert [entry["node_id"] for entry in result2.value["dispatched"]] == ["b"]


async def test_dispatch_not_ready_raises(service, graph_controller_cls):
    runtime = _FakeRuntime()
    controller = _bind(service, graph_controller_cls, runtime, graph_dict())
    with pytest.raises(GraphRunError):
        await controller.execute("graph_dispatch", {"node_id": "a"}, context={"session_id": "s1"})
