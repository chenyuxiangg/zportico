"""mcp.runtime：注册表解析 + stdio JSON-RPC（initialize/tools/list/tools/call）测试。

真正的 MCP server 必须在 `tools/call` 之前先 `initialize` 握手，所以这里用一个
最小的 stdio server 脚本当被测量对象：它实现 `initialize`、`notifications/initialized`、
`tools/list` 与 `tools/call`，并故意在 `initialize` 前拒绝 `tools/call`。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from portico.kernel.harness import PluginHarness
from portico.kernel.types import ToolDef

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "mcp_runtime"

#: 一个够用的最小 MCP server：读一行请求、回一行响应，直到 stdin 关闭。
#: `tools/call` 在没握手时回 error——正好用来验证客户端确实先 initialize。
SERVER_SCRIPT = '''
import json, sys

initialized = False

def send(payload):
    sys.stdout.write(json.dumps(payload) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    method = req.get("method")
    if "id" not in req:  # 通知（notifications/initialized）不回
        initialized = True
        continue
    rid = req["id"]
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake", "version": "0"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [
            {"name": "echo", "description": "回声",
             "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
            {"name": "ping", "description": "无 schema 的工具"}]}})
    elif method == "tools/call":
        if not initialized:
            send({"jsonrpc": "2.0", "id": rid,
                  "error": {"code": -32002, "message": "not initialized"}})
            continue
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": "ok:" + req["params"]["name"] +
                         ":" + json.dumps(req["params"]["arguments"])}]}})
    else:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "no method"}})
'''


def _write_server(tmp_path: Path) -> Path:
    script = tmp_path / "server.py"
    script.write_text(SERVER_SCRIPT, encoding="utf-8")
    return script


def _registry(tmp_path: Path, *, script: Path | None = None, extra: dict[str, Any] | None = None) -> Path:
    spec: dict[str, Any] = {
        "command": sys.executable,
        "args": [str(script)] if script is not None else [],
        "tools": [{"name": "echo", "description": "echo"}],
    }
    if extra:
        spec.update(extra)
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"echo": spec}), encoding="utf-8")
    return path


# ---------- 注册表 / 解析 ----------


def test_registry_and_resolve(tmp_path: Path, mcp_module):
    path = _registry(tmp_path)
    servers = mcp_module.load_registry(path)
    runtime = mcp_module.McpRuntime(servers)
    assert runtime.names() == ["echo"]
    assert [spec.name for spec in runtime.tools()] == ["mcp__echo__echo"]
    resolved = runtime.resolve(["echo"], ["mcp__echo__echo"])
    assert [spec.name for spec in resolved] == ["mcp__echo__echo"]
    assert runtime.resolve(["other"], []) == []


def test_registry_missing_file_is_empty(tmp_path: Path, mcp_module):
    assert mcp_module.load_registry(tmp_path / "nope.json") == {}


async def test_unknown_server_raises(tmp_path: Path, mcp_module):
    runtime = mcp_module.McpRuntime({})
    with pytest.raises(KeyError):
        await runtime.execute("mcp__ghost__x", {}, context={})


async def test_server_without_command_or_url_reports_config_error(tmp_path: Path, mcp_module):
    """既没 command 也没 url 的手写配置：报可读错误，而不是崩在别处。

    （url server 本身是可用的，见 test_mcp_transports.py；这里只守「配置不成立」这条。）
    """
    runtime = mcp_module.McpRuntime({})
    with pytest.raises(ValueError, match="要么填 command"):
        runtime.upsert("broken", {"tools": [{"name": "t"}]})


# ---------- 执行 ----------


async def test_stdio_execute_handshakes_first(tmp_path: Path, mcp_module):
    path = _registry(tmp_path, script=_write_server(tmp_path))
    runtime = mcp_module.McpRuntime(mcp_module.load_registry(path))
    result = await runtime.execute("mcp__echo__echo", {"text": "hi"}, context={})
    assert "ok:echo" in json.dumps(result, ensure_ascii=False)


async def test_stdio_execute_timeout(tmp_path: Path, mcp_module):
    """server 不回话就超时，而不是把整轮挂死。"""
    script = tmp_path / "hang.py"
    script.write_text("import time\nwhile True:\n    time.sleep(0.1)\n", encoding="utf-8")
    path = _registry(tmp_path, script=script, extra={"timeout_ms": 300})
    runtime = mcp_module.McpRuntime(mcp_module.load_registry(path))
    with pytest.raises(RuntimeError, match="mcp_timeout"):
        await asyncio.wait_for(runtime.execute("mcp__echo__echo", {}, context={}), timeout=10)


# ---------- 工具发现 ----------


async def test_discover_tools_from_server(tmp_path: Path, mcp_module):
    path = _registry(tmp_path, script=_write_server(tmp_path))
    runtime = mcp_module.McpRuntime(mcp_module.load_registry(path), registry_path=path)
    tools = await runtime.discover_tools("echo")
    assert [tool.name for tool in tools] == ["echo", "ping"]
    assert tools[0].parameters["properties"]["text"]["type"] == "string"
    # 没有 inputSchema 的工具补一个空 object schema，别把 parameters 留成 None
    assert tools[1].parameters == {"type": "object", "properties": {}}


async def test_discover_unknown_server(tmp_path: Path, mcp_module):
    runtime = mcp_module.McpRuntime({})
    with pytest.raises(KeyError):
        await runtime.discover_tools("ghost")


# ---------- 注册表维护（设置页写路径） ----------


def test_upsert_and_remove_persist(tmp_path: Path, mcp_module):
    path = tmp_path / "mcp_servers.json"
    runtime = mcp_module.McpRuntime({}, registry_path=path)
    runtime.upsert("jira", {"command": "npx", "args": ["-y", "jira"], "tools": [{"name": "s"}]})
    assert runtime.names() == ["jira"]
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["jira"]["command"] == "npx"
    assert on_disk["jira"]["tools"][0]["name"] == "s"

    runtime.remove("jira")
    assert runtime.names() == []
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_upsert_keeps_secret_placeholder(tmp_path: Path, mcp_module):
    """界面不回显密钥：提交 `***` 表示沿用旧值，其余键正常覆盖。"""
    path = tmp_path / "mcp_servers.json"
    runtime = mcp_module.McpRuntime({}, registry_path=path)
    runtime.upsert("svc", {"command": "run", "env": {"TOKEN": "s3cret", "KEEP": "1"}})
    runtime.upsert("svc", {"command": "run", "env": {"TOKEN": mcp_module.KEEP_SECRET}})
    assert runtime.servers()["svc"].env == {"TOKEN": "s3cret"}
    # 界面读回来只看到占位符
    assert runtime.describe()[0]["env"] == {"TOKEN": mcp_module.KEEP_SECRET}


def test_upsert_rejects_bad_name_and_overflow(tmp_path: Path, mcp_module):
    runtime = mcp_module.McpRuntime({}, registry_path=tmp_path / "mcp_servers.json")
    with pytest.raises(ValueError, match="非法"):
        runtime.upsert("Bad Name", {"command": "x"})
    for index in range(mcp_module.MAX_SERVERS):
        runtime.upsert(f"s{index}", {"command": "x"})
    with pytest.raises(ValueError, match="最多"):
        runtime.upsert("overflow", {"command": "x"})


def test_remove_unknown_raises(tmp_path: Path, mcp_module):
    runtime = mcp_module.McpRuntime({})
    with pytest.raises(KeyError):
        runtime.remove("ghost")


def test_save_tools_keeps_existing_prompt(tmp_path: Path, mcp_module):
    path = tmp_path / "mcp_servers.json"
    runtime = mcp_module.McpRuntime({}, registry_path=path)
    runtime.upsert(
        "svc",
        {
            "command": "run",
            "tools": [{"name": "echo", "description": "旧描述", "prompt": "先确认路径"}],
        },
    )
    runtime.save_tools("svc", [{"name": "echo", "description": "新描述"}])
    tools = runtime.servers()["svc"].tools
    assert tools[0].description == "新描述"
    # prompt 是人工写的资产，发现工具时不能丢
    assert tools[0].prompt == "先确认路径"


# ---------- 插件接线 ----------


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
        # 没有 prompt 的工具不注册 section，只靠 ToolDef.description
        assert "tool:mcp__thirdparty__read" not in names
        # 装配时只发本次请求真实提供的工具：会话访问策略过滤掉 MCP 工具后，
        # 提示词里也不能继续出现它。
        assembly = harness.kernel.system_prompt.assemble(
            tools=[ToolDef(name="mcp__thirdparty__write")]
        )
        assert "tool:mcp__thirdparty__write" in {b.name for b in assembly.sections}
        assembly = harness.kernel.system_prompt.assemble(tools=[ToolDef(name="read")])
        assert "tool:mcp__thirdparty__write" not in {b.name for b in assembly.sections}
    finally:
        await harness.stop()


async def test_plugin_default_registry_path_under_data_dir(tmp_path: Path, mcp_module):
    """没配 registry_path 时落在 <data_dir>/mcp_servers.json，且写盘即时生效。"""
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(PLUGIN_DIR)
        runtime = harness.kernel.capabilities.get("mcp_runtime")
        expected = Path(harness.kernel.config.base_dir) / "mcp_servers.json"
        assert runtime.registry_path == str(expected)
        runtime.upsert("demo", {"command": "echo", "tools": [{"name": "t"}]})
        assert expected.is_file()
        assert [spec.name for spec in runtime.tools()] == ["mcp__demo__t"]
    finally:
        await harness.stop()


async def test_reload_plugin_refreshes_tool_prompts(tmp_path: Path, mcp_module):
    """改完注册表重载插件：提示词 section 跟着变，不残留旧正文也不撞名。

    这是设置页保存后的生效路径：section 名不能重复注册，所以停用插件时必须
    按来源摘掉它注册的 section（PluginManager._release → SystemPromptRegistry.drop_source）。
    """
    registry_path = tmp_path / "mcp_servers.json"
    registry_path.write_text(
        json.dumps(
            {
                "svc": {
                    "command": "run",
                    "tools": [{"name": "alpha", "description": "甲", "prompt": "旧的 alpha 提示"}],
                }
            }
        ),
        encoding="utf-8",
    )
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(PLUGIN_DIR, config={"registry_path": str(registry_path)})
        sections = harness.kernel.system_prompt._sections
        assert sections["tool:mcp__svc__alpha"].text == "旧的 alpha 提示"

        # 换掉工具清单：alpha 删掉、beta 新增
        registry_path.write_text(
            json.dumps(
                {
                    "svc": {
                        "command": "run",
                        "tools": [{"name": "beta", "description": "乙", "prompt": "新的 beta 提示"}],
                    }
                }
            ),
            encoding="utf-8",
        )
        await harness.kernel.reload_plugin("mcp.runtime")
        sections = harness.kernel.system_prompt._sections
        assert "tool:mcp__svc__alpha" not in sections
        assert sections["tool:mcp__svc__beta"].text == "新的 beta 提示"
    finally:
        await harness.stop()


async def test_disable_plugin_drops_its_sections(tmp_path: Path, mcp_module):
    registry_path = tmp_path / "mcp_servers.json"
    registry_path.write_text(
        json.dumps(
            {"svc": {"command": "run", "tools": [{"name": "t", "description": "x", "prompt": "p"}]}}
        ),
        encoding="utf-8",
    )
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(PLUGIN_DIR, config={"registry_path": str(registry_path)})
        assert "tool:mcp__svc__t" in harness.kernel.system_prompt._sections
        await harness.kernel.disable_plugin("mcp.runtime")
        assert "tool:mcp__svc__t" not in harness.kernel.system_prompt._sections
        # 内核自己的默认 section 不受影响
        assert "harness:identity" in harness.kernel.system_prompt._sections
    finally:
        await harness.stop()


def test_upsert_round_trips_hidden_fields(tmp_path: Path, mcp_module):
    """界面不展示的 url / tool_prompts 必须能原样存回。

    设置页只编辑 command/args/env/timeout，但保存是整体覆盖：这两个字段由前端
    从 describe() 取回再传回来（见 web/src/features/settings/mcpDraft.ts）。
    一旦被写成空值，手写在注册表里的内容就静默消失了。
    """
    path = tmp_path / "mcp_servers.json"
    runtime = mcp_module.McpRuntime({}, registry_path=path)
    runtime.upsert(
        "svc",
        {
            "command": "run",
            "url": "http://127.0.0.1:7777/sse",
            "tool_prompts": {"search": "先查项目"},
            "tools": [{"name": "search"}],
        },
    )
    described = runtime.describe()[0]
    # describe() 要给界面提供这两个字段，前端才有东西可以原样回传
    assert described["url"] == "http://127.0.0.1:7777/sse"
    assert described["tool_prompts"] == {"search": "先查项目"}

    # 只改超时，其余按界面那套字段原样提交（`name` 只用于展示，不属于配置）
    payload = {key: value for key, value in described.items() if key != "name"}
    runtime.upsert("svc", {**payload, "timeout_ms": 60000})
    again = runtime.describe()[0]
    assert again["timeout_ms"] == 60000
    assert again["url"] == "http://127.0.0.1:7777/sse"
    assert again["tool_prompts"] == {"search": "先查项目"}
