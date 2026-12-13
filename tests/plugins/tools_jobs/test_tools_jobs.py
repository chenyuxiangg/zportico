"""tools.jobs：后台 job 启动/输出/列出/终止。"""
from __future__ import annotations

import asyncio
from pathlib import Path

from portico.kernel.harness import PluginHarness
from portico.kernel.tooling import ToolCall

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOL_RUNTIME_DIR = REPO_ROOT / "plugins" / "tool_runtime"
TOOLS_CODE_DIR = REPO_ROOT / "plugins" / "tools_code"
JOBS_DIR = REPO_ROOT / "plugins" / "tools_jobs"


async def _boot(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    await harness.load(TOOL_RUNTIME_DIR)
    await harness.load(TOOLS_CODE_DIR)
    await harness.load(JOBS_DIR, config={"bash_sandbox": "none", "allow_unsandboxed": True})
    runtime = harness.kernel.capabilities.require("tool_runtime")
    return harness, runtime, workspace


async def _run(runtime, name: str, args: dict, workspace: Path):
    return await runtime.execute(
        ToolCall(call_id=f"c-{name}", name=name, arguments=args),
        session_id="s1",
        context={"session_id": "s1", "workspace": str(workspace)},
    )


async def test_job_start_output_list(tmp_path: Path):
    harness, runtime, workspace = await _boot(tmp_path)
    try:
        started = await _run(runtime, "job_start", {"command": "echo hello-job"}, workspace)
        assert started.meta["status"] == "running"
        job_id = started.meta["job_id"]
        await asyncio.sleep(0.3)
        output = await _run(runtime, "job_output", {"job_id": job_id}, workspace)
        assert "hello-job" in output.output
        listed = await _run(runtime, "job_list", {}, workspace)
        assert job_id in listed.output
    finally:
        await harness.stop()


async def test_job_kill(tmp_path: Path):
    harness, runtime, workspace = await _boot(tmp_path)
    try:
        started = await _run(runtime, "job_start", {"command": "sleep 5"}, workspace)
        job_id = started.meta["job_id"]
        killed = await _run(runtime, "job_kill", {"job_id": job_id}, workspace)
        assert "已终止" in killed.output
        await asyncio.sleep(0.2)
        output = await _run(runtime, "job_output", {"job_id": job_id}, workspace)
        assert "status:" in output.output
    finally:
        await harness.stop()


async def test_unsandboxed_jobs_require_explicit_opt_in(tmp_path: Path):
    harness = PluginHarness(root=tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(TOOLS_CODE_DIR)
        await harness.load(JOBS_DIR, config={"bash_sandbox": "none"})
        runtime = harness.kernel.capabilities.require("tool_runtime")
        result = await runtime.execute(
            ToolCall(call_id="c1", name="job_start", arguments={"command": "echo no"}),
            session_id="s1",
            context={"session_id": "s1", "workspace": str(workspace)},
        )
        assert result.status == "error"
        assert "allow_unsandboxed" in result.output
    finally:
        await harness.stop()
