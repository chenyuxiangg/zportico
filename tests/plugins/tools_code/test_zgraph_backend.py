"""契约测试：zgraph-tool-exec 后端（ADE M1-d，Portico 侧）。

用假 helper（实现同一 JSON stdin/stdout 协议的脚本）验证：
- --version / --list 探测与版本漂移防护；
- 一次工具调用的请求形状与结果映射（value / meta / 错误码）；
- CodeTools 挂上后端后 write/edit 的 diff 仍由 Portico 侧计算；
- helper 缺失或探测失败时回退 Python 执行器（fail-open 到回退，不阻塞启动）。

真实 helper 的 Seatbelt 行为归 zgraph 仓的测试与 M1-d 验收手测。
"""

from __future__ import annotations

import logging
import stat
from pathlib import Path

import pytest

from plugins.tools_code.portico_tools_code import CodeTools, Config
from plugins.tools_code.tools_code_zgraph import ZgraphBackend, resolve_helper_bin

TOOLS_DIR = Path(__file__).resolve().parents[3] / "plugins" / "tools_code"
TOOL_RUNTIME_DIR = Path(__file__).resolve().parents[3] / "plugins" / "tool_runtime"

FAKE_HELPER = '''#!/usr/bin/env python3
"""假 zgraph-tool-exec：只实现测试需要的协议子集。"""
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
if "--version" in args:
    print(json.dumps({"version": "0.5.0"}))
    sys.exit(0)
if "--list" in args:
    print(json.dumps([
        {"name": "builtin__read", "description": "read"},
        {"name": "builtin__write", "description": "write"},
        {"name": "builtin__bash", "description": "bash"},
    ]))
    sys.exit(0)

payload = json.loads(sys.stdin.read())
tool = payload["tool"]
a = payload.get("args") or {}
ws = Path(payload["workspace"])

def resolve(rel):
    p = Path(rel)
    return p if p.is_absolute() else ws / p

if tool == "builtin__read":
    target = resolve(a["path"])
    if ".." in Path(a["path"]).parts or (target.is_absolute() and ws not in target.parents):
        print(json.dumps({"ok": False, "error": {"code": "path_escape", "message": "越界"}}))
    elif not target.is_file():
        print(json.dumps({"ok": False, "error": {"code": "not_found", "message": "文件不存在"}}))
    else:
        print(json.dumps({"ok": True, "content": {"output": target.read_text(), "path": a["path"], "truncated": False}}))
elif tool == "builtin__write":
    target = resolve(a["path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(a["content"])
    print(json.dumps({"ok": True, "content": {"path": a["path"], "exit_code": 0, "truncated": False}}))
elif tool == "builtin__bash":
    r = subprocess.run(a["command"], shell=True, cwd=str(ws), capture_output=True, text=True)
    print(json.dumps({"ok": True, "content": {"output": r.stdout + r.stderr, "exit_code": r.returncode}}))
else:
    print(json.dumps({"ok": False, "error": {"code": "unknown_tool", "message": tool}}))
'''


@pytest.fixture
def helper(tmp_path: Path) -> Path:
    path = tmp_path / "fake-zgraph-tool-exec"
    path.write_text(FAKE_HELPER, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "hello.txt").write_text("hi\n", encoding="utf-8")
    return root


@pytest.fixture
def backend(helper: Path) -> ZgraphBackend:
    return ZgraphBackend(helper, expected_version="0.5.0", allow_bash=True)


def ctx(ws: Path) -> dict[str, object]:
    return {"session_id": "s", "workspace": str(ws)}


# ---------- 探测 ----------


async def test_version_and_list(backend: ZgraphBackend):
    assert await backend.version() == "0.5.0"
    names = {item["name"] for item in await backend.list_tools()}
    assert names == {"builtin__read", "builtin__write", "builtin__bash"}


async def test_version_mismatch(helper: Path):
    backend = ZgraphBackend(helper, expected_version="9.9.9")
    with pytest.raises(ValueError, match="version_mismatch"):
        await backend.version()


async def test_missing_bin_raises_helper_missing(tmp_path: Path):
    backend = ZgraphBackend(tmp_path / "nope")
    with pytest.raises(ValueError, match="helper_missing"):
        await backend.version()


# ---------- 执行 ----------


async def test_execute_read_via_helper(backend: ZgraphBackend, ws: Path):
    result = await backend.execute("read", {"path": "hello.txt"}, workspace=str(ws), timeout_s=10)
    assert result.value == "hi\n"
    assert result.meta["backend"] == "zgraph"
    assert result.meta["path"] == "hello.txt"
    assert result.meta["truncated"] is False
    assert "duration_ms" in result.meta


async def test_execute_bash_via_helper(backend: ZgraphBackend, ws: Path):
    result = await backend.execute("bash", {"command": "echo ok"}, workspace=str(ws), timeout_s=10)
    assert "ok" in result.value
    assert result.meta["exit_code"] == 0


async def test_helper_error_code_passthrough(backend: ZgraphBackend, ws: Path):
    with pytest.raises(ValueError, match="path_escape"):
        await backend.execute("read", {"path": "../outside.txt"}, workspace=str(ws), timeout_s=10)


async def test_helper_unknown_tool(backend: ZgraphBackend, ws: Path):
    # --list 没列出的工具在本地就拦下，不再浪费一次进程
    with pytest.raises(ValueError, match="unknown_tool"):
        await backend.execute("grep", {"pattern": "x"}, workspace=str(ws), timeout_s=10)


async def test_helper_error_payload(backend: ZgraphBackend, ws: Path):
    backend._tool_names = {"builtin__read", "builtin__write", "builtin__bash"}  # noqa: SLF001
    with pytest.raises(ValueError, match="not_found"):
        await backend.execute("read", {"path": "missing.txt"}, workspace=str(ws), timeout_s=10)


# ---------- CodeTools 集成 ----------


async def test_codetools_routes_via_backend(helper: Path, ws: Path):
    tools = CodeTools(Config(), allow_bash=True, logger=None, backend=ZgraphBackend(helper), mask_paths=[])  # type: ignore[arg-type]
    result = await tools.execute("read", {"path": "hello.txt"}, context=ctx(ws))
    assert result.value == "hi\n"
    assert result.meta["backend"] == "zgraph"


async def test_codetools_write_diff_computed_portico_side(helper: Path, ws: Path):
    tools = CodeTools(Config(), allow_bash=True, logger=None, backend=ZgraphBackend(helper), mask_paths=[])  # type: ignore[arg-type]
    result = await tools.execute(
        "write", {"path": "a.txt", "content": "line1\nline2\n"}, context=ctx(ws)
    )
    assert (ws / "a.txt").read_text(encoding="utf-8") == "line1\nline2\n"
    assert result.meta["added"] == 2
    assert result.meta["path"] == "a.txt"
    assert result.meta["backend"] == "zgraph"


async def test_codetools_fallback_without_backend(ws: Path):
    tools = CodeTools(Config(), allow_bash=True, logger=None, mask_paths=[])  # type: ignore[arg-type]
    result = await tools.execute("read", {"path": "hello.txt"}, context=ctx(ws))
    assert "backend" not in result.meta
    assert "hi" in result.value


# ---------- 解析与回退 ----------


def test_resolve_helper_bin_explicit(tmp_path: Path, monkeypatch):
    import plugins.tools_code.tools_code_zgraph as zg

    monkeypatch.setattr(zg, "BUNDLED_BIN", tmp_path / "no-bundled")
    assert resolve_helper_bin(str(tmp_path / "nope"), None) is None
    existing = tmp_path / "bin"
    existing.write_text("#!/bin/sh\n", encoding="utf-8")
    assert resolve_helper_bin(str(existing), None) == str(existing)
    # 随包二进制存在时作为回退
    monkeypatch.setattr(zg, "BUNDLED_BIN", existing)
    assert resolve_helper_bin(None, None) == str(existing)


def test_resolve_helper_bin_agent_fallback(tmp_path: Path):
    existing = tmp_path / "agent-bin"
    existing.write_text("#!/bin/sh\n", encoding="utf-8")
    assert resolve_helper_bin(None, str(existing)) == str(existing)


def test_resolve_helper_bin_logs_when_configured_missing(tmp_path: Path, caplog, monkeypatch):
    import plugins.tools_code.tools_code_zgraph as zg

    monkeypatch.setattr(zg, "BUNDLED_BIN", tmp_path / "no-bundled")
    logging.getLogger().setLevel(logging.WARNING)
    with caplog.at_level(logging.WARNING, logger="portico.plugin.tools.code"):
        logger = logging.getLogger("portico.plugin.tools.code")
        assert resolve_helper_bin(str(tmp_path / "gone"), None, logger=logger) is None
        assert any("zgraph-tool-exec" in rec.message for rec in caplog.records)


# ---------- 插件装配 ----------


async def test_plugin_uses_backend_when_available(make_harness, helper: Path, tmp_path: Path):
    harness = make_harness()
    harness.register_fakes()
    harness.kernel.config.agent.allowed_roots = [str(tmp_path)]
    await harness.load(TOOL_RUNTIME_DIR)
    await harness.load(TOOLS_DIR, config={"use_zgraph": True, "zgraph_tool_bin": str(helper)})
    binding = [
        b
        for b in harness.kernel.capabilities.providers("tool_provider")
        if getattr(b.impl, "plugin_id", "") == "tools.code"
    ]
    assert binding and binding[0].impl.backend is not None
    await harness.stop()


async def test_plugin_falls_back_when_helper_missing(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.register_fakes()
    harness.kernel.config.agent.allowed_roots = [str(tmp_path)]
    await harness.load(TOOL_RUNTIME_DIR)
    # 版本要求故意写错：探测失败 → 回退 Python 执行器
    await harness.load(TOOLS_DIR, config={"use_zgraph": True, "zgraph_version": "9.9.9"})
    binding = [
        b
        for b in harness.kernel.capabilities.providers("tool_provider")
        if getattr(b.impl, "plugin_id", "") == "tools.code"
    ]
    assert binding and binding[0].impl.backend is None
    await harness.stop()


async def test_plugin_omits_bash_when_helper_lacks_it(make_harness, tmp_path: Path):
    """helper 的 --list 不含 bash（嵌套沙箱）时，插件不注册 bash 工具。"""
    helper = tmp_path / "no-bash-helper"
    helper.write_text(
        """#!/usr/bin/env python3
import json, sys
if "--version" in sys.argv:
    print(json.dumps({"version": "0.5.0"})); sys.exit(0)
if "--list" in sys.argv:
    print(json.dumps([{"name": "builtin__read", "description": "read"}])); sys.exit(0)
print(json.dumps({"ok": True, "content": {"output": "hi"}}))
""",
        encoding="utf-8",
    )
    helper.chmod(0o755)
    harness = make_harness()
    harness.register_fakes()
    harness.kernel.config.agent.allowed_roots = [str(tmp_path)]
    await harness.load(TOOL_RUNTIME_DIR)
    await harness.load(TOOLS_DIR, config={"use_zgraph": True, "zgraph_tool_bin": str(helper)})
    binding = [
        b
        for b in harness.kernel.capabilities.providers("tool_provider")
        if getattr(b.impl, "plugin_id", "") == "tools.code"
    ]
    assert binding
    names = {spec.name for spec in binding[0].impl.tools()}
    assert "read" in names
    assert "bash" not in names
    await harness.stop()
