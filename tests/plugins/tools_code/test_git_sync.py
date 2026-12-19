"""git_sync：宿主机 fetch + 合并基线，拒绝脏工作区。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from plugins.tools_code.portico_tools_code import CodeTools, Config


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)

    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "main", str(seed)], check=True)
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "t")
    (seed / "README.md").write_text("base\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "base")
    _git(seed, "remote", "add", "origin", str(remote))
    _git(seed, "push", "-q", "-u", "origin", "main")

    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True)
    _git(work, "config", "user.email", "t@example.com")
    _git(work, "config", "user.name", "t")
    _git(work, "checkout", "-qb", "feature")
    (work / "local.txt").write_text("local\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "local")

    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    _git(other, "config", "user.email", "t@example.com")
    _git(other, "config", "user.name", "t")
    (other / "remote.txt").write_text("remote\n")
    _git(other, "add", ".")
    _git(other, "commit", "-qm", "remote")
    _git(other, "push", "-q", "origin", "main")
    return work, remote


async def test_git_sync_merges_remote_base(repo):
    work, _ = repo
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    result = await tools.execute("git_sync", {}, context={"workspace": str(work)})
    assert result.meta["up_to_date"] is False
    assert result.meta["branch"] == "feature"
    assert result.meta["base"] == "origin/main"
    assert (work / "remote.txt").exists()
    assert (work / "local.txt").exists()
    assert _git(work, "rev-parse", "--abbrev-ref", "HEAD") == "feature"


async def test_git_sync_refuses_dirty_worktree(repo):
    work, _ = repo
    (work / "README.md").write_text("dirty\n")
    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("git_sync", {}, context={"workspace": str(work)})
    assert "dirty_worktree" in str(excinfo.value)
