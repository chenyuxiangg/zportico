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


async def test_commit_without_any_identity_uses_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """宿主原生部署下服务账号没有 ~/.gitconfig：提交要靠兜底身份，不能 Author unknown。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(name, raising=False)

    work = tmp_path / "anonymous"
    work.mkdir()
    # 只用环境变量初始化：仓库里不写 user.name/user.email，模拟真实形态。
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    (work / "a.txt").write_text("x\n")

    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    result = await tools.execute(
        "git_commit", {"message": "No identity"}, context={"workspace": str(work)}
    )
    assert result.meta["sha"]
    assert _git(work, "log", "-1", "--format=%an <%ae>").strip() == (
        "ZPortico Agent <zportico-agent@localhost>"
    )
    # 身份是 `-c` 一次性传的：HOME 与仓库配置里都不该留下作者信息。
    assert list(home.iterdir()) == [], f"不该写 ~/.gitconfig：{list(home.iterdir())}"
    assert "user.name" not in _git(work, "config", "--local", "--list")


async def test_commit_uses_fallback_identity_when_none_configured(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """宿主部署漏配 git 身份时提交仍要能用（否则 agent 直接提交不了）。

    git 自己会报 `Author identity unknown`；这里用兜底署名提交成功，并在
    meta 里标出来，便于事后审计是谁签的名。
    """
    _git(repo, "config", "--unset", "user.email")
    _git(repo, "config", "--unset", "user.name")
    empty = tmp_path / "empty.gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(empty))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (repo / "a.txt").write_text("changed\n")

    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    result = await tools.execute(
        "git_commit", {"message": "No identity configured"}, context={"workspace": str(repo)}
    )
    assert result.meta["sha"]
    assert result.meta["identity_fallback"] is True
    assert "zportico-agent@localhost" in result.value
    author = _git(repo, "log", "-1", "--format=%an <%ae>").strip()
    assert author == "ZPortico Agent <zportico-agent@localhost>"


async def test_commit_keeps_configured_identity(repo: Path) -> None:
    """配了身份就用配的，不被兜底覆盖。"""
    (repo / "a.txt").write_text("changed\n")
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    result = await tools.execute(
        "git_commit", {"message": "Keep identity"}, context={"workspace": str(repo)}
    )
    assert result.meta["identity_fallback"] is False
    author = _git(repo, "log", "-1", "--format=%an <%ae>").strip()
    assert author == "t <t@example.com>"
