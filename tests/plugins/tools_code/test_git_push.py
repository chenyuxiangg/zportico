"""git_push：host 侧推送、分支保护与令牌边界。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from plugins.tools_code.portico_tools_code import CodeTools, Config, _github_https_push_url


def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "t")
    (work / "README.md").write_text("hi\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "init")
    _git(work, "remote", "add", "origin", str(remote))
    return work, remote


def test_github_ssh_url_conversion() -> None:
    assert _github_https_push_url("git@github.com:o/r.git") == "https://github.com/o/r.git"
    assert _github_https_push_url("ssh://git@github.com/o/r.git") == "https://github.com/o/r.git"
    assert _github_https_push_url("https://github.com/o/r.git") is None


async def test_git_push_local_remote(repo, monkeypatch):
    work, remote = repo
    _git(work, "checkout", "-qb", "feature")
    (work / "x.txt").write_text("x")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "feature")
    monkeypatch.delenv("PORTICO_GIT_TOKEN", raising=False)

    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    result = await tools.execute("git_push", {}, context={"workspace": str(work)})
    assert result.meta["exit_code"] == 0
    assert result.meta["branch"] == "feature"
    ref = subprocess.run(
        ["git", "--git-dir", str(remote), "rev-parse", "refs/heads/feature"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert ref


async def test_git_push_rejects_protected_branch(repo, monkeypatch):
    work, _ = repo
    monkeypatch.delenv("PORTICO_GIT_TOKEN", raising=False)
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("git_push", {}, context={"workspace": str(work)})
    assert "protected_branch" in str(excinfo.value)


async def test_git_push_requires_token_for_https(repo, monkeypatch):
    work, _ = repo
    _git(work, "checkout", "-qb", "feature")
    _git(work, "remote", "set-url", "origin", "https://github.com/o/r.git")
    monkeypatch.delenv("PORTICO_GIT_TOKEN", raising=False)
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("git_push", {}, context={"workspace": str(work)})
    assert "git_token_missing" in str(excinfo.value)


async def test_git_push_rejects_non_github_http(repo, monkeypatch):
    work, _ = repo
    _git(work, "checkout", "-qb", "feature")
    _git(work, "remote", "set-url", "origin", "https://evil.example/o/r.git")
    monkeypatch.setenv("PORTICO_GIT_TOKEN", "tok")
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("git_push", {}, context={"workspace": str(work)})
    assert "unsupported_remote" in str(excinfo.value)
