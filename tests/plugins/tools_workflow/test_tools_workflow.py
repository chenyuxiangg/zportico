"""tools.workflow：声明式多步只读工作流。"""
from __future__ import annotations

from pathlib import Path

from portico.kernel.harness import PluginHarness
from portico.kernel.tooling import ToolCall

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_RUNTIME_DIR = REPO_ROOT / "plugins" / "tool_runtime"
TOOLS_CODE_DIR = REPO_ROOT / "plugins" / "tools_code"
WORKFLOW_DIR = REPO_ROOT / "plugins" / "tools_workflow"


async def test_workflow_runs_steps_in_order(tmp_path: Path):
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
        await harness.load(WORKFLOW_DIR)
        runtime = harness.kernel.capabilities.require("tool_runtime")
        result = await runtime.execute(
            ToolCall(
                call_id="c1",
                name="workflow",
                arguments={
                    "steps": [
                        {"id": "one", "prompt": "first"},
                        {"id": "two", "prompt": "second"},
                    ]
                },
            ),
            session_id="s1",
            context={"session_id": "s1", "workspace": str(workspace)},
        )
        assert result.status == "ok"
        assert result.meta["count"] == 2
        assert [s["id"] for s in result.meta["steps"]] == ["one", "two"]
        assert "你好" in result.meta["steps"][0]["output"]
    finally:
        await harness.stop()


async def test_workflow_js_agent_bridge(tmp_path: Path):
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
        await harness.load(WORKFLOW_DIR, config={"allow_unsandboxed_script": True, "sandbox": "none"})
        runtime = harness.kernel.capabilities.require("tool_runtime")
        result = await runtime.execute(
            ToolCall(
                call_id="c2",
                name="workflow",
                arguments={
                    "script": "const a = await agent('first'); const b = await agent('second'); output({a, b});"
                },
            ),
            session_id="s1",
            context={"session_id": "s1", "workspace": str(workspace)},
        )
        assert result.status == "ok", result.output
        assert result.meta["sandbox"] == "none"
        assert result.meta["result"]["a"] == "你好"
        assert result.meta["result"]["b"] == "你好"
    finally:
        await harness.stop()
