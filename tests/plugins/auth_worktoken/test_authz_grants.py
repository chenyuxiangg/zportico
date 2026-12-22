from __future__ import annotations

from pathlib import Path

import pytest

from plugins.auth_worktoken.authz_grants import (
    GrantError,
    normalize_grants,
    normalize_remote,
    token_allows_host,
    token_allows_repo,
    token_allows_tool,
)


def _normalize(tmp_path: Path, raw: dict) -> object:
    return normalize_grants(
        raw,
        allowed_roots=[tmp_path.resolve()],
        grantable_secrets=["github_pat_acme"],
        allowed_repo_hosts=["github.com"],
    )


def test_remote_normalization_accepts_ssh_https_and_globs() -> None:
    assert normalize_remote("git@github.com:acme/demo.git") == "github.com/acme/demo"
    assert normalize_remote("https://github.com/acme/demo.git") == "github.com/acme/demo"
    assert normalize_remote("ssh://git@github.com/acme/demo.git") == "github.com/acme/demo"
    assert normalize_remote("github.com/acme/*") == "github.com/acme/*"


def test_grants_normalize_and_match(tmp_path: Path) -> None:
    grants = _normalize(
        tmp_path,
        {
            "tools": {"allow": ["read", "mcp__github__*"], "deny": ["bash"]},
            "fs": [{"root": "$workspace", "mode": "rw"}],
            "repos": [
                {
                    "remote": "git@github.com:acme/demo.git",
                    "actions": ["read", "push"],
                    "branches": ["feat/*"],
                    "credential_secret": "github_pat_acme",
                }
            ],
            "network": {"mode": "allowlist", "hosts": ["api.github.com"]},
        },
    )
    assert grants.repos[0].remote == "github.com/acme/demo"
    assert token_allows_tool(grants, "read") == (True, "allow")
    assert token_allows_tool(grants, "bash") == (False, "deny")
    assert token_allows_tool(grants, "mcp__github__issues") == (True, "allow")
    assert token_allows_repo(grants, "github.com/acme/demo", "push", "feat/x")[0] is True
    assert token_allows_repo(grants, "github.com/acme/demo", "push", "main")[0] is False
    assert token_allows_host(grants, "api.github.com")[0] is True
    assert token_allows_host(grants, "evil.example")[0] is False


def test_grants_reject_out_of_ceiling_values(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside"
    outside.mkdir(exist_ok=True)
    with pytest.raises(GrantError, match="allowed_roots"):
        _normalize(tmp_path, {"fs": [{"root": str(outside), "mode": "ro"}]})
    with pytest.raises(GrantError, match="grantable_secrets"):
        _normalize(tmp_path, {"repos": [{"remote": "github.com/a/b", "credential_secret": "nope"}]})
    with pytest.raises(GrantError, match="host"):
        _normalize(tmp_path, {"repos": [{"remote": "gitlab.com/a/b"}]})
