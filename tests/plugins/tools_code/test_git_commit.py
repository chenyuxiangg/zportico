"""git_commit：宿主侧提交（worktree 的 .git 在沙箱里只读，提交必须走宿主）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from plugins.tools_code.portico_tools_code import CodeTools, Config


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    work = tmp_path / "repo"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "t")
    (work / "README.md").write_text("hi\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "init")
    return work


def test_spec_requires_approval() -> None:
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    specs = {spec.name: spec for spec in tools.tools()}
    assert "git_commit" in specs
    assert specs["git_commit"].requires_approval is True


async def test_commit_plain_repo(repo: Path) -> None:
    (repo / "a.txt").write_text("changed\n")
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    result = await tools.execute(
        "git_commit", {"message": "Add a.txt"}, context={"workspace": str(repo)}
    )
    assert result.meta["sha"]
    assert _git(repo, "log", "-1", "--format=%s").strip() == "Add a.txt"
    assert "a.txt" in _git(repo, "show", "--stat", "--oneline", "HEAD")


async def test_commit_in_worktree_uses_host_git(repo: Path, tmp_path: Path) -> None:
    _git(repo, "worktree", "add", "-q", "-b", "ade/s1", str(tmp_path / "wt"))
    work = tmp_path / "wt"
    (work / "b.txt").write_text("from worktree\n")
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    result = await tools.execute(
        "git_commit", {"message": "Commit from worktree"}, context={"workspace": str(work)}
    )
    assert result.meta["sha"]
    assert _git(work, "log", "-1", "--format=%s").strip() == "Commit from worktree"
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD").strip() == "ade/s1"


async def test_nothing_to_commit(repo: Path) -> None:
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("git_commit", {"message": "empty"}, context={"workspace": str(repo)})
    assert "nothing_to_commit" in str(excinfo.value)


async def test_not_a_repo(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("git_commit", {"message": "x"}, context={"workspace": str(plain)})
    assert "not_a_repo" in str(excinfo.value)


async def test_empty_message_rejected(repo: Path) -> None:
    (repo / "a.txt").write_text("x\n")
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("git_commit", {"message": "   "}, context={"workspace": str(repo)})
    assert "invalid_args" in str(excinfo.value)
