"""真实 zgraph-tool-exec 的集成测试（macOS arm64）。

随包二进制在 ``plugins/tools_code/bin/zgraph-tool-exec``；没有它或不在 macOS 上
自动跳过。嵌套沙箱环境里 helper 不注册 bash，bash 用例会跳过并说明原因。
"""

from __future__ import annotations

import platform
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "plugins" / "tools_code"))
from portico_tools_code import CodeTools, Config  # noqa: E402
from tools_code_zgraph import BUNDLED_BIN, ZgraphBackend  # noqa: E402

pytestmark = pytest.mark.skipif(
    platform.system() != "Darwin" or not BUNDLED_BIN.is_file(),
    reason="需要 macOS + 随包 zgraph-tool-exec 二进制",
)


@pytest.fixture
def backend() -> ZgraphBackend:
    return ZgraphBackend(BUNDLED_BIN, expected_version="0.5.0", allow_bash=True)


@pytest.fixture
def tools(backend: ZgraphBackend) -> CodeTools:
    return CodeTools(Config(), allow_bash=True, backend=backend, mask_paths=[])


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    (root / "src" / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    return root


def ctx(ws: Path) -> dict[str, object]:
    return {"workspace": str(ws)}


async def test_version_and_tool_list(backend: ZgraphBackend):
    assert await backend.version() == "0.5.0"
    names = {item["name"] for item in await backend.list_tools()}
    assert {"builtin__read", "builtin__write", "builtin__edit", "builtin__grep", "builtin__glob"} <= names


async def test_read_glob_grep(tools: CodeTools, ws: Path):
    read = await tools.execute("read", {"path": "src/calc.py"}, context=ctx(ws))
    assert read.value.splitlines()[0] == "1\tdef add(a, b):"
    assert read.meta["backend"] == "zgraph"
    assert read.meta["lines"] == 2

    glob = await tools.execute("glob", {"pattern": "**/*.py"}, context=ctx(ws))
    assert glob.value.strip() == "src/calc.py"
    assert glob.meta["count"] == 1

    grep = await tools.execute("grep", {"pattern": "return"}, context=ctx(ws))
    assert "src/calc.py:2:" in grep.value
    assert grep.meta["matches"] == 1


async def test_write_edit_with_portico_diff(tools: CodeTools, ws: Path):
    write = await tools.execute("write", {"path": "new.txt", "content": "hi\n"}, context=ctx(ws))
    assert (ws / "new.txt").read_text(encoding="utf-8") == "hi\n"
    assert write.meta["path"] == "new.txt"
    assert write.meta["added"] == 1

    edit = await tools.execute(
        "edit",
        {"path": "src/calc.py", "old_string": "return a + b", "new_string": "return a + b  # fixed"},
        context=ctx(ws),
    )
    assert "return a + b  # fixed" in (ws / "src" / "calc.py").read_text(encoding="utf-8")
    assert edit.meta["replacements"] == 1
    assert edit.meta["added"] == 1 and edit.meta["removed"] == 1


async def test_jail_escape_rejected_by_real_helper(tools: CodeTools, ws: Path, tmp_path: Path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(ValueError, match="path_escape"):
        await tools.execute("read", {"path": "../outside.txt"}, context=ctx(ws))


async def test_bash_in_seatbelt(tools: CodeTools, ws: Path, tmp_path: Path):
    # 嵌套沙箱里 helper 不注册 bash：这是环境限制，不是代码问题
    backend = tools.backend
    assert backend is not None
    names = {item["name"] for item in await backend.list_tools()}
    if "builtin__bash" not in names:
        pytest.skip("当前宿主在沙箱里（嵌套 Seatbelt），bash 不可用；需非沙箱宿主")

    result = await tools.execute("bash", {"command": "pwd && echo hi"}, context=ctx(ws))
    assert "hi" in result.value
    assert result.meta.get("exit_code") == 0

    # 工作区外的写入必须被 Seatbelt 拒绝
    target = tmp_path / "escape.txt"
    denied = await tools.execute(
        "bash", {"command": f"echo x > {target}"}, context=ctx(ws)
    )
    assert denied.meta.get("exit_code") not in (0, None)
    assert not target.exists()
