"""tools.present：交付物声明与敏感文件拒绝。"""
from __future__ import annotations

from pathlib import Path

from portico.kernel.harness import PluginHarness
from portico.kernel.tooling import ToolCall

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_RUNTIME_DIR = REPO_ROOT / "plugins" / "tool_runtime"
PRESENT_DIR = REPO_ROOT / "plugins" / "tools_present"


async def _boot(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    await harness.load(TOOL_RUNTIME_DIR)
    await harness.load(PRESENT_DIR)
    runtime = harness.kernel.capabilities.require("tool_runtime")
    return harness, runtime, workspace


async def _run(runtime, workspace: Path, path: str):
    return await runtime.execute(
        ToolCall(call_id="c1", name="present", arguments={"path": path, "title": "Report"}),
        session_id="s1",
        context={"session_id": "s1", "workspace": str(workspace)},
    )


async def test_present_file_returns_deliverable_meta(tmp_path: Path):
    harness, runtime, workspace = await _boot(tmp_path)
    try:
        (workspace / "report.md").write_text("# result\n", encoding="utf-8")
        result = await _run(runtime, workspace, "report.md")
        assert result.status == "ok"
        assert result.meta["present"]["path"] == "report.md"
        assert result.meta["present"]["title"] == "Report"
        assert "下载" in result.output
    finally:
        await harness.stop()


async def test_present_rejects_sensitive_file(tmp_path: Path):
    harness, runtime, workspace = await _boot(tmp_path)
    try:
        (workspace / ".env").write_text("SECRET=x\n", encoding="utf-8")
        result = await _run(runtime, workspace, ".env")
        assert result.status == "error"
        assert "敏感" in result.output
    finally:
        await harness.stop()
