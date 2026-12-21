"""宿主侧 git 身份：缺身份时用 `-c` 内联补，且**不写任何配置文件**。

为什么强调「不写文件」：服务账号的 `~/.gitconfig` 在 `ProtectHome=read-only` 下
写不进去（这就是原来的故障），而我们也不该把作者信息写进用户的仓库 `.git/config`。
所以这里既测「能提交」，也逐条钉住「没有副作用」。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from portico.kernel.git_identity import DEFAULT_EMAIL, DEFAULT_NAME, git_identity_args


def _git(path: Path, *args: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@pytest.fixture
def bare_env(tmp_path: Path) -> dict[str, str]:
    """一个没有任何 git 身份来源的环境：空 HOME + 屏蔽系统配置。"""
    home = tmp_path / "home"
    home.mkdir()
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


@pytest.fixture
def repo(tmp_path: Path, bare_env: dict[str, str]) -> Path:
    """没有 user.name/user.email 的仓库——宿主原生部署下的真实形态。"""
    work = tmp_path / "repo"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, env=bare_env)
    (work / "README.md").write_text("hi\n")
    return work


def test_missing_identity_returns_inline_config(repo: Path, bare_env: dict[str, str]) -> None:
    args = git_identity_args(cwd=str(repo), base_env=bare_env)
    assert args == [
        "-c",
        f"user.name={DEFAULT_NAME}",
        "-c",
        f"user.email={DEFAULT_EMAIL}",
    ]
    # 放在子命令之前是 `git -c … commit` 的合法形态；git 自己认得这个身份。
    assert _git(repo, *args, "var", "GIT_AUTHOR_IDENT", env=bare_env).startswith(DEFAULT_NAME)


def test_configured_identity_yields_no_args(tmp_path: Path, bare_env: dict[str, str]) -> None:
    work = tmp_path / "configured"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, env=bare_env)
    _git(work, "config", "user.name", "Real Person", env=bare_env)
    _git(work, "config", "user.email", "real@example.com", env=bare_env)
    # 配好了就返回空：部署方自己的身份不被覆盖。
    assert git_identity_args(cwd=str(work), base_env=bare_env) == []


def test_env_identity_yields_no_args(repo: Path, bare_env: dict[str, str]) -> None:
    env = {
        **bare_env,
        "GIT_AUTHOR_NAME": "a",
        "GIT_AUTHOR_EMAIL": "a@example.com",
        "GIT_COMMITTER_NAME": "a",
        "GIT_COMMITTER_EMAIL": "a@example.com",
    }
    assert git_identity_args(cwd=str(repo), base_env=env) == []


def test_only_email_missing_keeps_configured_name(tmp_path: Path, bare_env: dict[str, str]) -> None:
    work = tmp_path / "halfway"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, env=bare_env)
    _git(work, "config", "user.name", "Real Person", env=bare_env)
    args = git_identity_args(cwd=str(work), base_env=bare_env)
    assert "user.name=Real Person" in args
    assert f"user.email={DEFAULT_EMAIL}" in args


def test_commit_succeeds_and_writes_no_config_files(
    repo: Path, bare_env: dict[str, str], tmp_path: Path
) -> None:
    """端到端：能提交，而且 HOME 与 `.git/config` 里都没被塞进作者信息。"""
    args = git_identity_args(cwd=str(repo), base_env=bare_env)
    _git(repo, *args, "add", "-A", env=bare_env)
    _git(repo, *args, "commit", "-qm", "init", env=bare_env)

    assert _git(repo, "log", "-1", "--format=%an <%ae>", env=bare_env) == (
        f"{DEFAULT_NAME} <{DEFAULT_EMAIL}>"
    )
    # 没有写出 ~/.gitconfig：
    home = Path(bare_env["HOME"])
    assert list(home.iterdir()) == [], f"不该在 HOME 里留下文件：{list(home.iterdir())}"
    # 也没有把作者写进仓库配置：
    assert "user.name" not in (_git(repo, "config", "--local", "--list", env=bare_env) + "")


def test_merge_no_ff_succeeds_without_any_identity(repo: Path, bare_env: dict[str, str]) -> None:
    """合并提交同样需要身份：`--no-ff` 的合并是 agent「合并到 main」那条路径。"""
    args = git_identity_args(cwd=str(repo), base_env=bare_env)
    _git(repo, *args, "add", "-A", env=bare_env)
    _git(repo, *args, "commit", "-qm", "init", env=bare_env)
    _git(repo, *args, "checkout", "-q", "-b", "ade/s1", env=bare_env)
    (repo / "b.txt").write_text("from branch\n")
    _git(repo, *args, "add", "-A", env=bare_env)
    _git(repo, *args, "commit", "-qm", "add b", env=bare_env)
    _git(repo, *args, "checkout", "-q", "main", env=bare_env)
    _git(repo, *args, "merge", "--no-ff", "ade/s1", "-m", "Merge ade/s1", env=bare_env)
    assert _git(repo, "log", "-1", "--format=%s", env=bare_env) == "Merge ade/s1"


def test_worktree_service_merge_works_without_identity(
    tmp_path: Path, bare_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`WorktreeService.merge` 走的就是界面上的「合并到 main」：身份缺失时也要能合。"""
    from portico.kernel.worktree import WorktreeService

    for key in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in bare_env.items():
        monkeypatch.setenv(key, value)

    repo = tmp_path / "ws"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=bare_env)
    (repo / "README.md").write_text("hi\n")
    args = git_identity_args(cwd=str(repo), base_env=bare_env)
    _git(repo, *args, "add", "-A", env=bare_env)
    _git(repo, *args, "commit", "-qm", "init", env=bare_env)

    svc = WorktreeService()
    info = svc.create(repo=repo, session_id="sess_ident")
    worktree = Path(info.worktree)
    (worktree / "feature.txt").write_text("feat\n")
    _git(worktree, *args, "add", "-A", env=bare_env)
    _git(worktree, *args, "commit", "-qm", "feature", env=bare_env)

    result = svc.merge(repo=repo, branch=info.branch)
    assert result["target"] == "main"
    assert (repo / "feature.txt").read_text() == "feat\n"
    assert _git(repo, "log", "-1", "--format=%an", env=bare_env) == DEFAULT_NAME


def test_create_tag_works_without_identity(
    tmp_path: Path, bare_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`git tag -a` 会记下打标签的人：发布路径（创建 tag 触发 CI）同样需要身份。"""
    from portico.kernel.worktree import WorktreeService

    for key in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in bare_env.items():
        monkeypatch.setenv(key, value)

    repo = tmp_path / "tagrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=bare_env)
    (repo / "README.md").write_text("hi\n")
    args = git_identity_args(cwd=str(repo), base_env=bare_env)
    _git(repo, *args, "add", "-A", env=bare_env)
    _git(repo, *args, "commit", "-qm", "init", env=bare_env)

    WorktreeService().create_tag(repo=repo, tag="v9.9.9", message="release 9.9.9")
    # annotated tag 存在，且打标签的人是兜底身份（不是空）。
    assert _git(repo, "tag", "--list", "v9.9.9", env=bare_env) == "v9.9.9"
    assert _git(repo, "cat-file", "-p", "v9.9.9", env=bare_env).count("tagger") == 1
