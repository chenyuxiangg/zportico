"""git_push：host 侧推送、分支保护与令牌边界。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from plugins.tools_code import portico_tools_code as mod
from plugins.tools_code.portico_tools_code import (
    CodeTools,
    Config,
    _github_https_push_url,
    _github_ssh_url,
    _ssh_identity_available,
)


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


def test_github_ssh_url_recognition() -> None:
    """认出「本来就是 GitHub SSH 地址」的远端：这种远端可以走专用密钥，不用令牌。"""
    assert _github_ssh_url("git@github.com:o/r.git") == "git@github.com:o/r.git"
    assert _github_ssh_url("ssh://git@github.com/o/r.git") == "ssh://git@github.com/o/r.git"
    assert _github_ssh_url("https://github.com/o/r.git") is None
    assert _github_ssh_url("git@gitlab.com:o/r.git") is None


def _fake_ssh(monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int = 0) -> None:
    """把 `ssh -G` 换成假实现：不联网、结果固定。"""

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(
        mod,
        "subprocess",
        SimpleNamespace(run=fake_run, SubprocessError=subprocess.SubprocessError),
    )


def test_ssh_identity_available_reads_ssh_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """判定依据是 ssh 自己算出来的 identityfile 文件在不在。"""
    key = tmp_path / "id_ed25519_portico"
    key.write_text("private\n")
    _fake_ssh(monkeypatch, f"host github.com\nidentityfile {key}\n")
    assert _ssh_identity_available("github.com", env={}) is True

    # 配置里指了钥匙但文件不在 → 没有可用身份
    _fake_ssh(monkeypatch, f"identityfile {tmp_path / 'missing'}\n")
    assert _ssh_identity_available("github.com", env={}) is False


def test_ssh_identity_available_without_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    """宿主上没装 ssh（或 ssh 读不了配置）时按「没有可用身份」处理，不报错。"""

    def boom(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("ssh")

    monkeypatch.setattr(
        mod,
        "subprocess",
        SimpleNamespace(run=boom, SubprocessError=subprocess.SubprocessError),
    )
    assert _ssh_identity_available("github.com", env={}) is False


def _record_pushes(monkeypatch: pytest.MonkeyPatch, remote_url: str, ssh_ok: bool = True) -> list[dict[str, Any]]:
    """把宿主 git 调用换成假实现，记录每次 push 的地址与环境。"""
    seen: list[dict[str, Any]] = []

    async def fake_run(root: Path, args: list[str], *, env: dict[str, str], timeout_s: float):
        if args[0] == "rev-parse":
            return 0, b"feature\n", b""
        if args[0] == "remote":
            return 0, f"{remote_url}\n".encode(), b""
        if args[0] == "push":
            seen.append({"target": args[1], "env": dict(env)})
            if args[1].startswith("ssh://") or args[1].startswith("git@"):
                if ssh_ok:
                    return 0, b"", b""
                return 1, b"", b"Permission denied (publickey)."
            return 0, b"", b""
        return 0, b"", b""

    monkeypatch.setattr(mod, "_run_host_git", fake_run)
    return seen


async def test_push_uses_ssh_when_identity_available(repo, monkeypatch):
    """远端是 GitHub SSH 地址、宿主有可用密钥时：直接走 SSH，不改写地址、不塞令牌。"""
    work, _ = repo
    _git(work, "checkout", "-qb", "feature")
    _git(work, "remote", "set-url", "origin", "git@github.com:o/r.git")
    monkeypatch.delenv("PORTICO_GIT_TOKEN", raising=False)
    monkeypatch.setattr(mod, "_ssh_identity_available", lambda host, *, env: True)
    pushes = _record_pushes(monkeypatch, "git@github.com:o/r.git")

    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    result = await tools.execute("git_push", {}, context={"workspace": str(work)})

    assert len(pushes) == 1
    assert pushes[0]["target"] == "git@github.com:o/r.git"
    # 令牌没被塞进环境：SSH 路径不需要凭据 header
    assert "GIT_CONFIG_COUNT" not in pushes[0]["env"]
    assert result.meta["credential"] == "ssh"
    assert result.meta["exit_code"] == 0


async def test_push_without_identity_keeps_token_path(repo, monkeypatch):
    """宿主上没有可用密钥时保持原样：改写成 HTTPS，仍然要令牌。"""
    work, _ = repo
    _git(work, "checkout", "-qb", "feature")
    _git(work, "remote", "set-url", "origin", "git@github.com:o/r.git")
    monkeypatch.delenv("PORTICO_GIT_TOKEN", raising=False)
    monkeypatch.setattr(mod, "_ssh_identity_available", lambda host, *, env: False)

    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("git_push", {}, context={"workspace": str(work)})
    assert "git_token_missing" in str(excinfo.value)


async def test_push_falls_back_to_token_when_ssh_rejected(repo, monkeypatch):
    """密钥没被 GitHub 授权时（SSH 推送被拒），有令牌就自动回退 HTTPS 推一次。"""
    work, _ = repo
    _git(work, "checkout", "-qb", "feature")
    _git(work, "remote", "set-url", "origin", "git@github.com:o/r.git")
    monkeypatch.setenv("PORTICO_GIT_TOKEN", "tok")
    monkeypatch.setattr(mod, "_ssh_identity_available", lambda host, *, env: True)
    pushes = _record_pushes(monkeypatch, "git@github.com:o/r.git", ssh_ok=False)

    tools = CodeTools(Config(), allow_bash=True, mask_paths=[])
    result = await tools.execute("git_push", {}, context={"workspace": str(work)})

    assert [p["target"] for p in pushes] == [
        "git@github.com:o/r.git",
        "https://github.com/o/r.git",
    ]
    assert "GIT_CONFIG_COUNT" in pushes[1]["env"]
    assert result.meta["credential"] == "token"
    assert result.meta["exit_code"] == 0
    assert "已自动改用 HTTPS" in result.value


async def test_git_push_local_remote(repo, monkeypatch):
    """真推一次（远端是本地裸库）：确认改动没把普通的本地推送路径搞坏。"""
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


async def test_push_rejects_protected_branch(repo, monkeypatch):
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
