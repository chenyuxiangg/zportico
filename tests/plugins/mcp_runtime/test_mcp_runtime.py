"""mcp.runtime：注册表解析 + stdio JSON-RPC 执行测试（P1）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from portico.kernel.harness import PluginHarness

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "mcp_runtime"


def _registry(tmp_path: Path, *, command: str, script: Path | None = None) -> Path:
    spec = {
        "command": command,
        "args": [str(script)] if script is not None else [],
        "tools": [{"name": "echo", "description": "echo"}],
    }
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"echo": spec}), encoding="utf-8")
    return path


def test_registry_and_resolve(tmp_path: Path, mcp_module):
    path = _registry(tmp_path, command="python3")
    servers = mcp_module.load_registry(path)
    runtime = mcp_module.McpRuntime(servers)
    assert runtime.names() == ["echo"]
    assert [spec.name for spec in runtime.tools()] == ["mcp__echo__echo"]
    resolved = runtime.resolve(["echo"], ["mcp__echo__echo"])
    assert [spec.name for spec in resolved] == ["mcp__echo__echo"]
    assert runtime.resolve(["other"], []) == []


async def test_stdio_execute(tmp_path: Path, mcp_module):
    script = tmp_path / "server.py"
    script.write_text(
        "import json, sys\n"
        "req = json.loads(sys.stdin.readline())\n"
        "print(json.dumps({'jsonrpc': '2.0', 'id': req['id'],"
        " 'result': {'content': [{'type': 'text', 'text': 'ok:' + req['params']['name']}]}}))\n",
        encoding="utf-8",
    )
    path = _registry(tmp_path, command=sys.executable, script=script)
    runtime = mcp_module.McpRuntime(mcp_module.load_registry(path))
    result = await runtime.execute("mcp__echo__echo", {"text": "hi"}, context={})
    assert "ok:echo" in json.dumps(result)


async def test_unknown_server_raises(tmp_path: Path, mcp_module):
    runtime = mcp_module.McpRuntime({})
    try:
        await runtime.execute("mcp__ghost__x", {}, context={})
    except KeyError:
        return
    raise AssertionError("expected KeyError")


async def test_mcp_tool_prompt_registers_system_section(tmp_path: Path, mcp_module):
    registry_path = tmp_path / "mcp_servers.json"
    registry_path.write_text(
        json.dumps(
            {
                "thirdparty": {
                    "command": "python3",
                    "tool_prompts": {"write": "## thirdparty write\nConfirm the target path first."},
                    "tools": [
                        {"name": "write", "description": "write a file", "prompt": ""},
                        {"name": "read", "description": "read a file"},
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(PLUGIN_DIR, config={"registry_path": str(registry_path)})
        names = harness.kernel.system_prompt._sections
        assert "tool:mcp__thirdparty__write" in names
        assert "Confirm the target path first." in names["tool:mcp__thirdparty__write"].text
        # 没有 prompt 的工具不注册 section，留给 generic fallback
        assert "tool:mcp__thirdparty__read" not in names
    finally:
        await harness.stop()
