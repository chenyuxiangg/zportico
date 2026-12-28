"""契约测试：tools.code 的八个代码工具（含 git_push/git_sync）（ADE M1-c）。

分两层：
- 提供者直测：每个工具的语义、上限与围栏拒绝（context 里传会话工作区）；
- 运行时契约：read 免审批直接执行、write 挂起等审批、批准后落盘。

环境收敛与超时杀进程组在 bash 用例里验证；OS 沙箱（Seatbelt）归 M1-d 的
zgraph 辅助二进制，这里只保证「未批准不执行 + 路径逃逸拒绝」。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from plugins.tools_code.portico_tools_code import (
    CodeTools,
    Config,
    _diff_snapshot,
    _workspace_snapshot,
)
from portico.kernel.tooling import ToolCall

TOOLS_DIR = Path(__file__).resolve().parents[3] / "plugins" / "tools_code"
SSE_DIR = Path(__file__).resolve().parents[3] / "plugins" / "stream_sse"
TOOL_RUNTIME_DIR = Path(__file__).resolve().parents[3] / "plugins" / "tool_runtime"


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "src").mkdir()
    (root / "src" / "calc.py").write_text(
        "def divide(a, b):\n    return a / b\n\n\ndef twice(x):\n    return x * 2\n",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def tools(ws: Path) -> CodeTools:
    return CodeTools(Config(), allow_bash=True, logger=None, mask_paths=[])  # type: ignore[arg-type]


def ctx(ws: Path) -> dict[str, object]:
    return {"session_id": "sess_x", "workspace": str(ws)}


def spec_names(tools: CodeTools) -> list[str]:
    return [spec.name for spec in tools.tools()]


def approval_map(tools: CodeTools) -> dict[str, bool]:
    return {spec.name: spec.requires_approval for spec in tools.tools()}


# ---------- 注册表 ----------


def test_registers_tools(tools: CodeTools):
    assert spec_names(tools) == [
        "read",
        "glob",
        "grep",
        "write",
        "edit",
        "apply_patch",
        "bash",
        "git_commit",
        "git_push",
        "git_sync",
    ]


def test_approval_semantics(tools: CodeTools):
    approvals = approval_map(tools)
    assert approvals["read"] is False
    assert approvals["glob"] is False
    assert approvals["grep"] is False
    assert approvals["write"] is True
    assert approvals["edit"] is True
    assert approvals["bash"] is True
    assert approvals["git_commit"] is True
    assert approvals["git_push"] is True
    assert approvals["git_sync"] is True


def test_bash_can_be_disabled(tmp_path: Path):
    tools = CodeTools(Config(enabled_tools=["read", "bash"]), allow_bash=False, logger=None, mask_paths=[])  # type: ignore[arg-type]
    assert spec_names(tools) == ["read"]


# ---------- read ----------


async def test_read_returns_numbered_lines(tools: CodeTools, ws: Path):
    result = await tools.execute("read", {"path": "src/calc.py"}, context=ctx(ws))
    meta = result.meta
    assert meta["path"] == "src/calc.py"
    assert meta["lines"] == 6
    assert "1\tdef divide" in result.value


async def test_read_offset_and_limit(tools: CodeTools, ws: Path):
    result = await tools.execute(
        "read", {"path": "src/calc.py", "offset": 2, "limit": 2}, context=ctx(ws)
    )
    assert result.value.count("\n") == 1
    assert result.meta["offset"] == 2
    assert result.meta["truncated"] is True


async def test_read_rejects_escape(tools: CodeTools, tmp_path: Path, ws: Path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(ValueError, match="path_escape"):
        await tools.execute("read", {"path": str(outside)}, context=ctx(ws))


async def test_read_rejects_sensitive(tools: CodeTools, ws: Path):
    (ws / ".env").write_text("TOKEN=1", encoding="utf-8")
    with pytest.raises(ValueError, match="sensitive"):
        await tools.execute("read", {"path": ".env"}, context=ctx(ws))


async def test_read_rejects_binary(tools: CodeTools, ws: Path):
    (ws / "blob.bin").write_bytes(b"\0\1\2binary")
    with pytest.raises(ValueError, match="binary_file"):
        await tools.execute("read", {"path": "blob.bin"}, context=ctx(ws))


async def test_requires_workspace(tools: CodeTools):
    with pytest.raises(ValueError, match="no_workspace"):
        await tools.execute("read", {"path": "x"}, context={"session_id": "s"})


# ---------- glob / grep ----------


async def test_glob_matches_and_prunes(tools: CodeTools, ws: Path):
    (ws / "src" / "extra.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "node_modules").mkdir()
    (ws / "node_modules" / "junk.py").write_text("junk\n", encoding="utf-8")
    result = await tools.execute("glob", {"pattern": "**/*.py"}, context=ctx(ws))
    matches = result.value.splitlines()
    assert "src/calc.py" in matches
    assert "src/extra.py" in matches
    assert not any("node_modules" in m for m in matches)


async def test_grep_returns_path_line_text(tools: CodeTools, ws: Path):
    result = await tools.execute("grep", {"pattern": "return", "include": "*.py"}, context=ctx(ws))
    assert "src/calc.py:2:     return a / b" in result.value
    assert result.meta["files"] == 1


async def test_grep_invalid_regex(tools: CodeTools, ws: Path):
    with pytest.raises(ValueError, match="invalid_args"):
        await tools.execute("grep", {"pattern": "(unclosed"}, context=ctx(ws))


# ---------- write / edit ----------


async def test_write_creates_file_with_diff_meta(tools: CodeTools, ws: Path):
    result = await tools.execute(
        "write", {"path": "docs/note.md", "content": "# hi\n"}, context=ctx(ws)
    )
    assert (ws / "docs" / "note.md").read_text(encoding="utf-8") == "# hi\n"
    assert result.meta["path"] == "docs/note.md"
    assert result.meta["added"] == 1
    assert result.meta["removed"] == 0
    assert "+# hi" in result.meta["diff"]


async def test_write_overwrite_diff_counts(tools: CodeTools, ws: Path):
    (ws / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    result = await tools.execute(
        "write", {"path": "a.txt", "content": "one\nTWO\nthree\n"}, context=ctx(ws)
    )
    assert result.meta["added"] == 2
    assert result.meta["removed"] == 1


async def test_write_rejects_sensitive(tools: CodeTools, ws: Path):
    with pytest.raises(ValueError, match="sensitive"):
        await tools.execute(
            "write", {"path": "certs/server.pem", "content": "key"}, context=ctx(ws)
        )


async def test_write_rejects_directory_target(tools: CodeTools, ws: Path):
    with pytest.raises(ValueError, match="not_regular_file"):
        await tools.execute("write", {"path": "src", "content": "x"}, context=ctx(ws))


async def test_edit_unique_match(tools: CodeTools, ws: Path):
    result = await tools.execute(
        "edit",
        {
            "path": "src/calc.py",
            "old_string": "return a / b",
            "new_string": "return a / b if b else 0",
        },
        context=ctx(ws),
    )
    text = (ws / "src" / "calc.py").read_text(encoding="utf-8")
    assert "return a / b if b else 0" in text
    assert result.meta["replacements"] == 1


async def test_edit_no_match(tools: CodeTools, ws: Path):
    with pytest.raises(ValueError, match="no_match"):
        await tools.execute(
            "edit",
            {"path": "src/calc.py", "old_string": "不存在", "new_string": "x"},
            context=ctx(ws),
        )


async def test_edit_ambiguous_match_requires_replace_all(tools: CodeTools, ws: Path):
    (ws / "dup.txt").write_text("ab ab\n", encoding="utf-8")
    with pytest.raises(ValueError, match="ambiguous_match"):
        await tools.execute(
            "edit", {"path": "dup.txt", "old_string": "ab", "new_string": "cd"}, context=ctx(ws)
        )
    result = await tools.execute(
        "edit",
        {"path": "dup.txt", "old_string": "ab", "new_string": "cd", "replace_all": True},
        context=ctx(ws),
    )
    assert (ws / "dup.txt").read_text(encoding="utf-8") == "cd cd\n"
    assert result.meta["replacements"] == 2


# ---------- bash ----------


async def test_bash_runs_in_workspace(tools: CodeTools, ws: Path):
    (ws / "hello.txt").write_text("hi\n", encoding="utf-8")
    result = await tools.execute("bash", {"command": "cat hello.txt && pwd"}, context=ctx(ws))
    assert "hi" in result.value
    assert result.meta["exit_code"] == 0
    assert result.meta["cwd"] == str(ws)


async def test_bash_exit_code_and_stderr(tools: CodeTools, ws: Path):
    result = await tools.execute("bash", {"command": "echo boom >&2; exit 3"}, context=ctx(ws))
    assert result.meta["exit_code"] == 3
    assert "boom" in result.value


async def test_bash_output_head_tail_truncation(tools: CodeTools, ws: Path):
    result = await tools.execute(
        "bash", {"command": "python3 -c \"print('x'*60000)\""}, context=ctx(ws)
    )
    assert len(result.value) < 40000
    assert "输出已截断" in result.value


async def test_bash_timeout_kills_process_group(tools: CodeTools, ws: Path):
    result = await tools.execute(
        "bash", {"command": "sleep 30 & wait", "timeout_s": 1}, context=ctx(ws)
    )
    assert result.meta["timed_out"] is True
    assert result.meta["exit_code"] in (-9, -15, None)


async def test_bash_command_too_long(tools: CodeTools, ws: Path):
    with pytest.raises(ValueError, match="command_too_long"):
        await tools.execute("bash", {"command": "echo " + "x" * 9000}, context=ctx(ws))


async def test_bash_env_is_reduced(tools: CodeTools, ws: Path):
    result = await tools.execute(
        "bash",
        {
            "command": "python3 -c \"import os; print('HOME='+os.environ.get('HOME','')); print('MYVAR='+os.environ.get('MYVAR','unset'))\""
        },
        context=ctx(ws),
    )
    assert f"HOME={ws}" in result.value
    assert "MYVAR=unset" in result.value


def test_workspace_snapshot_detects_changed_created_deleted(ws: Path):
    (ws / "old.txt").write_text("old\n", encoding="utf-8")
    before = _workspace_snapshot(ws)
    (ws / "src" / "calc.py").write_text("def divide(a, b):\n    return 0\n", encoding="utf-8")
    (ws / "new.txt").write_text("new\n", encoding="utf-8")
    (ws / "old.txt").unlink()
    after = _workspace_snapshot(ws)

    changed, created, deleted = _diff_snapshot(before, after)
    assert "src/calc.py" in changed
    assert created == ["new.txt"]
    assert deleted == ["old.txt"]


async def test_bash_reports_files_written_by_heredoc(tools: CodeTools, ws: Path):
    """heredoc/重定向绕过 write/edit 时，命令前后快照仍要认出「新增了文件」。"""
    result = await tools.execute(
        "bash",
        {"command": "cat > made.txt <<'EOF'\nhello\nEOF\n"},
        context=ctx(ws),
    )
    assert result.meta["created_files"] == ["made.txt"]
    assert result.meta["changed_files"] == []
    # 文件增删改只走 meta（给界面）：正文里不再有「[文件变化] 新增 1」这种记账噪声
    assert "文件变化" not in result.value


# ---------- 运行时契约 ----------


@pytest.fixture
async def rt_client(make_harness):
    """只装 tool.runtime + tools.code，走真实插件装配（含 depends 顺序）。"""
    harness = make_harness()
    harness.register_fakes()
    await harness.load(TOOL_RUNTIME_DIR)
    await harness.load(TOOLS_DIR)
    try:
        yield harness
    finally:
        await harness.stop()


def _code_provider(harness) -> CodeTools:
    providers = [
        binding.impl
        for binding in harness.kernel.capabilities.providers("tool_provider")
        if getattr(binding.impl, "plugin_id", "") == "tools.code"
    ]
    assert providers, "tools.code 没有注册 tool_provider 能力"
    return providers[0]


async def test_runtime_approval_flow(rt_client, tmp_path: Path):
    """write：先挂起 → 拒绝不落盘 → 批准后落盘并带 meta → always 后不再问。"""
    harness = rt_client
    workspace = tmp_path / "rt_ws"
    workspace.mkdir()
    runtime = harness.kernel.capabilities.require("tool_runtime")
    provider = _code_provider(harness)
    names = {spec.name for spec in provider.tools()}
    assert "write" in names
    assert {spec.name for spec in provider.tools() if spec.requires_approval} <= {
        "write",
        "edit",
        "apply_patch",
        "bash",
        "git_commit",
        "git_push",
        "git_sync",
    }

    def call(cid: str) -> ToolCall:
        return ToolCall(call_id=cid, name="write", arguments={"path": "a.txt", "content": "hello"})

    # 1) 首次调用要挂起等审批
    decision = await runtime.decide(call("call_1"), session_id="sess_rt", request_id="req_rt")
    assert decision.action == "suspend"

    # 2) 拒绝：结果回填 denied，文件没写
    runtime.decide_approval("call_1", session_id="sess_rt", decision="deny")
    outcome = await runtime.execute(
        call("call_1"), session_id="sess_rt", context={"workspace": str(workspace)}
    )
    assert outcome.status == "denied"
    assert not (workspace / "a.txt").exists()

    # 3) 批准后执行：文件落盘，meta 带 path 与 diff
    decision = await runtime.decide(call("call_2"), session_id="sess_rt", request_id="req_rt")
    assert decision.action == "suspend"
    runtime.decide_approval("call_2", session_id="sess_rt", decision="approve")
    decision = await runtime.decide(call("call_2"), session_id="sess_rt", request_id="req_rt")
    assert decision.action == "execute"
    outcome = await runtime.execute(
        call("call_2"), session_id="sess_rt", context={"workspace": str(workspace)}
    )
    assert outcome.status == "ok"
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "hello"
    assert outcome.meta["path"] == "a.txt"
    assert outcome.meta["added"] == 1

    # 4) 单次批准不算会话授权：新调用仍要挂起
    decision = await runtime.decide(call("call_3"), session_id="sess_rt", request_id="req_rt")
    assert decision.action == "suspend"

    # 5) always：写会话级授权后，同类调用直接执行
    runtime.decide_approval("call_3", session_id="sess_rt", decision="always")
    decision = await runtime.decide(call("call_4"), session_id="sess_rt", request_id="req_rt")
    assert decision.action == "execute"


async def test_runtime_executes_read_without_approval(rt_client, tmp_path: Path):
    """read 免审批直接执行；路径按会话工作区解析。"""
    harness = rt_client
    workspace = tmp_path / "rt_ws2"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "m.py").write_text("print('ok')\n", encoding="utf-8")
    runtime = harness.kernel.capabilities.require("tool_runtime")

    call = ToolCall(call_id="call_r1", name="read", arguments={"path": "src/m.py"})
    decision = await runtime.decide(call, session_id="sess_r", request_id="req_r")
    assert decision.action == "execute"
    outcome = await runtime.execute(
        call, session_id="sess_r", context={"workspace": str(workspace)}
    )
    assert outcome.status == "ok"
    assert "print('ok')" in outcome.output
    assert outcome.meta["path"] == "src/m.py"


def test_flat_import_exposes_in_container():
    """部署时插件目录在 sys.path 走扁平导入，不能漏 in_container。"""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[3]
    # src 也带上：子进程里 import portico 必须落在这份 checkout 上，否则测到的是
    # site-packages 里的旧安装副本（插件里新增的 kernel 模块在旧包里根本没有）。
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(repo / "src"), str(repo / "plugins" / "tools_code")]
        ),
    }
    code = "import portico_tools_code as m; assert callable(m.in_container)"
    subprocess.run([sys.executable, "-c", code], cwd=repo, env=env, check=True)


async def test_read_dedupes_same_range_within_one_request(tools: CodeTools, ws: Path):
    """同一次请求里重复读同一段：第二次只回引用，force=true 才重读。"""
    first = await tools.execute(
        "read", {"path": "src/calc.py", "offset": 0, "limit": 6}, context=ctx(ws)
    )
    assert "def divide" in first.value
    assert not (first.meta or {}).get("deduped")

    second = await tools.execute(
        "read", {"path": "src/calc.py", "offset": 0, "limit": 6}, context=ctx(ws)
    )
    assert second.meta.get("deduped") is True
    assert "已经给过你" in second.value
    assert "def divide" not in second.value, "不许把正文再搬一遍"
    assert "force=true" in second.value

    forced = await tools.execute(
        "read", {"path": "src/calc.py", "offset": 0, "limit": 6, "force": True}, context=ctx(ws)
    )
    assert "def divide" in forced.value

    # 换了区间 = 新内容，不该被折叠
    other = await tools.execute(
        "read", {"path": "src/calc.py", "offset": 3, "limit": 3}, context=ctx(ws)
    )
    assert "def twice" in other.value


async def test_read_dedup_respects_content_change(tools: CodeTools, ws: Path):
    """文件内容变了：同样的参数也要回新正文，不能拿旧引用糊弄。"""
    await tools.execute("read", {"path": "src/calc.py", "offset": 0, "limit": 6}, context=ctx(ws))
    (ws / "src" / "calc.py").write_text(
        "def divide(a, b):\n    return a // b\n", encoding="utf-8"
    )
    result = await tools.execute(
        "read", {"path": "src/calc.py", "offset": 0, "limit": 6}, context=ctx(ws)
    )
    assert result.meta.get("deduped") is None
    assert "//" in result.value


async def test_read_dedup_cache_resets(tools: CodeTools, ws: Path):
    """新请求/压缩之后缓存清空：上次说过的「已经给过你」不再成立。"""
    await tools.execute("read", {"path": "src/calc.py", "offset": 0, "limit": 6}, context=ctx(ws))
    tools.reset_read_cache()
    result = await tools.execute(
        "read", {"path": "src/calc.py", "offset": 0, "limit": 6}, context=ctx(ws)
    )
    assert "def divide" in result.value
    assert not (result.meta or {}).get("deduped")


# ---------- apply_patch ----------


def _patch(body: str) -> dict[str, str]:
    return {"input": "*** Begin Patch\n" + body + "\n*** End Patch"}


async def test_apply_patch_updates_with_context_only(tools: CodeTools, ws: Path):
    """改一处只需要几行上下文，不必复述整段原文。"""
    result = await tools.execute(
        "apply_patch",
        _patch(
            "*** Update File: src/calc.py\n"
            "@@\n"
            " def divide(a, b):\n"
            "-    return a / b\n"
            "+    if b == 0:\n"
            "+        raise ValueError('b must not be zero')\n"
            "+    return a / b\n"
        ),
        context=ctx(ws),
    )
    text = (ws / "src" / "calc.py").read_text(encoding="utf-8")
    assert "b must not be zero" in text
    assert "def twice" in text, "其它部分原样保留"
    assert "更新 src/calc.py" in result.value


async def test_apply_patch_add_delete_and_move(tools: CodeTools, ws: Path):
    """一次补丁可以新建、删除、移动并更新，多个操作按顺序生效。"""
    (ws / "src" / "old.py").write_text("OLD = True\n", encoding="utf-8")
    result = await tools.execute(
        "apply_patch",
        _patch(
            "*** Add File: src/new.py\n"
            "+VALUE = 1\n"
            "+\n"
            "*** Update File: src/calc.py\n"
            "*** Move to: src/math2.py\n"
            "@@ def twice\n"
            " def twice(x):\n"
            "-    return x * 2\n"
            "+    return x << 1\n"
            "*** Delete File: src/old.py\n"
        ),
        context=ctx(ws),
    )
    assert (ws / "src" / "new.py").read_text(encoding="utf-8") == "VALUE = 1\n\n"
    assert not (ws / "src" / "calc.py").exists(), "移动后源文件不在了"
    assert "x << 1" in (ws / "src" / "math2.py").read_text(encoding="utf-8")
    assert not (ws / "src" / "old.py").exists()
    assert "新建 src/new.py" in result.value and "删除 src/old.py" in result.value
    assert "移动并更新" in result.value


async def test_apply_patch_rejection_changes_nothing(tools: CodeTools, ws: Path):
    """任一 hunk 对不上：整包拒绝，一个字节都不改。"""
    before = (ws / "src" / "calc.py").read_text(encoding="utf-8")
    with pytest.raises(ValueError) as excinfo:
        await tools.execute(
            "apply_patch",
            _patch(
                "*** Update File: src/calc.py\n"
                "@@\n"
                "-这段原文根本不存在\n"
                "+替换\n"
                "*** Add File: src/should_not_exist.py\n"
                "+x = 1\n"
            ),
            context=ctx(ws),
        )
    assert "patch_no_match" in str(excinfo.value)
    assert (ws / "src" / "calc.py").read_text(encoding="utf-8") == before
    assert not (ws / "src" / "should_not_exist.py").exists(), "预检失败不能留下新文件"


async def test_apply_patch_rejects_bad_syntax(tools: CodeTools, ws: Path):
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("apply_patch", {"input": "*** Update File: src/calc.py"}, context=ctx(ws))
    assert "invalid_patch" in str(excinfo.value)


async def test_apply_patch_requires_approval(tools: CodeTools):
    assert approval_map(tools)["apply_patch"] is True
