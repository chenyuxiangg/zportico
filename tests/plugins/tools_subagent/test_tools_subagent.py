"""tools.subagent：独立 child request 与只读工具边界。"""
from __future__ import annotations

from pathlib import Path

from portico.kernel.harness import PluginHarness
from portico.kernel.tooling import ToolCall

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_RUNTIME_DIR = REPO_ROOT / "plugins" / "tool_runtime"
TOOLS_CODE_DIR = REPO_ROOT / "plugins" / "tools_code"
SUBAGENT_DIR = REPO_ROOT / "plugins" / "tools_subagent"


async def test_subagent_returns_child_text(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    models = tmp_path / "models.yaml"
    models.write_text(
        "models:\n  smart:\n    - {provider: fake, model: fake-model, priority: 1}\n"
        "routing:\n  default: smart\n",
        encoding="utf-8",
    )
    harness = PluginHarness(root=tmp_path)
    harness.kernel.config.models_file = models
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(TOOLS_CODE_DIR)
        await harness.load(SUBAGENT_DIR)
        runtime = harness.kernel.capabilities.require("tool_runtime")
        result = await runtime.execute(
            ToolCall(
                call_id="c1",
                name="subagent",
                arguments={"prompt": "summarize the repository"},
            ),
            session_id="s1",
            context={"session_id": "s1", "workspace": str(workspace)},
        )
        assert result.status == "ok"
        assert result.output == "你好"
        assert result.meta["subagent_id"]
        assert "read" in result.meta["tools"]
        # child request 不包含 subagent 自己，避免递归
        assert all(tool.name != "subagent" for tool in harness.fake_llm.requests[-1].tools)
    finally:
        await harness.stop()


async def test_subagent_write_approval_scope(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    models = tmp_path / "models.yaml"
    models.write_text(
        "models:\n  smart:\n    - {provider: fake, model: fake-model, priority: 1}\n"
        "routing:\n  default: smart\n",
        encoding="utf-8",
    )
    harness = PluginHarness(root=tmp_path)
    harness.kernel.config.models_file = models
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(TOOLS_CODE_DIR)
        await harness.load(SUBAGENT_DIR)
        runtime = harness.kernel.capabilities.require("tool_runtime")
        result = await runtime.execute(
            ToolCall(
                call_id="c2",
                name="subagent",
                arguments={"prompt": "write a file", "allow_write": True},
            ),
            session_id="s1",
            context={"session_id": "s1", "workspace": str(workspace)},
        )
        assert result.status == "ok"
        child = harness.fake_llm.requests[-1]
        child_tools = {tool.name for tool in child.tools}
        assert {"read", "write", "edit"} <= child_tools
        assert "bash" not in child_tools
        assert child.conversation_id.startswith("s1/subagent/")
    finally:
        await harness.stop()


async def test_subagent_model_default_and_explicit_override(tmp_path: Path):
    """`agent.subagent_model` 是缺省值，调用参数里的 model 仍然优先。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    models = tmp_path / "models.yaml"
    models.write_text(
        "models:\n"
        "  smart:\n    - {provider: fake, model: fake-smart, priority: 1}\n"
        "  cheap:\n    - {provider: fake, model: fake-cheap, priority: 1}\n"
        "routing:\n  default: smart\n",
        encoding="utf-8",
    )
    harness = PluginHarness(root=tmp_path)
    harness.kernel.config.models_file = models
    harness.kernel.config.agent.subagent_model = "cheap"
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(TOOLS_CODE_DIR)
        await harness.load(SUBAGENT_DIR)
        runtime = harness.kernel.capabilities.require("tool_runtime")
        context = {"session_id": "s1", "workspace": str(workspace)}

        await runtime.execute(
            ToolCall(call_id="c3", name="subagent", arguments={"prompt": "research"}),
            session_id="s1",
            context=context,
        )
        # 管线把别名解析成部署键后才交给适配器，所以这里断言解析结果。
        assert harness.fake_llm.requests[-1].model.endswith("/fake-cheap")

        await runtime.execute(
            ToolCall(
                call_id="c4",
                name="subagent",
                arguments={"prompt": "research", "model": "smart"},
            ),
            session_id="s1",
            context=context,
        )
        assert harness.fake_llm.requests[-1].model.endswith("/fake-smart")
    finally:
        await harness.stop()
