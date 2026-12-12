"""self_check：宿主机质量门汇总，失败时把摘要回灌 agent。"""

from __future__ import annotations

from pathlib import Path

import pytest

from plugins.tools_code.portico_tools_code import CodeTools, Config


@pytest.fixture
def tools() -> CodeTools:
    return CodeTools(
        Config(),
        allow_bash=True,
        quality_gate_commands=[
            {"name": "ready", "command": "test -f README.md"},
            {"name": "deliberate-fail", "command": "exit 3"},
        ],
    )


async def test_self_check_runs_commands_and_reports_failure(tools: CodeTools, tmp_path: Path):
    (tmp_path / "README.md").write_text("ok\n")
    result = await tools.execute("self_check", {}, context={"workspace": str(tmp_path)})
    assert result.meta["passed"] is False
    checks = result.meta["checks"]
    assert [item["name"] for item in checks] == ["ready", "deliberate-fail"]
    assert checks[0]["passed"] is True
    assert checks[1]["passed"] is False
    assert "FAIL" in result.value


async def test_self_check_requires_configured_commands(tmp_path: Path):
    tools = CodeTools(Config(), allow_bash=True)
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("self_check", {}, context={"workspace": str(tmp_path)})
    assert "no_quality_gate" in str(excinfo.value)
