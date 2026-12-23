"""凭证探测的纯逻辑：仓库形态、平台边界、错误映射（不打真实外网）。"""

from __future__ import annotations

import pytest

from plugins.auth_worktoken import credential_verify as verify


def test_parse_remote_accepts_host_owner_repo_and_git_suffix():
    assert verify.parse_remote("github.com/acme/widgets") == ("github.com", "acme", "widgets")
    assert verify.parse_remote("github.com/acme/widgets.git") == (
        "github.com",
        "acme",
        "widgets",
    )


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com/acme/widgets",
        "git@github.com:acme/widgets.git",
        "github.com/acme",
        "evil.example/acme/widgets",
        "",
    ],
)
def test_parse_remote_rejects_urls_and_unknown_hosts(remote):
    with pytest.raises(verify.VerifyError):
        verify.parse_remote(remote)


def test_generic_platform_is_reported_as_unsupported_without_network():
    result = verify.verify_credential(platform="generic", kind="api_key", secret="x")
    assert result["ok"] is False
    assert result["code"] == "unsupported"
    assert "secret" not in result


def test_remote_host_mismatch_is_rejected_before_network():
    with pytest.raises(verify.VerifyError):
        verify.verify_credential(
            platform="github",
            kind="pat",
            secret="ghp_x",
            remote="gitlab.com/acme/widgets",
        )


def test_github_401_maps_to_invalid(monkeypatch):
    monkeypatch.setattr(verify, "_get_json", lambda url, headers, timeout: (401, {}))
    result = verify.verify_credential(platform="github", kind="pat", secret="ghp_bad")
    assert result["ok"] is False
    assert result["code"] == "invalid"
    assert "ghp_bad" not in str(result)


def test_github_repo_permissions_map_to_can_push(monkeypatch):
    calls: list[str] = []

    def fake_get(url, headers, timeout):
        calls.append(url)
        if url.endswith("/user"):
            return 200, {"login": "octocat"}
        return 200, {"permissions": {"pull": True, "push": False}}

    monkeypatch.setattr(verify, "_get_json", fake_get)
    result = verify.verify_credential(
        platform="github",
        kind="pat",
        secret="ghp_ok",
        remote="github.com/acme/widgets",
    )
    assert result["ok"] is True
    assert result["user"] == "octocat"
    assert result["can_read"] is True
    assert result["can_push"] is False
    assert any(call.endswith("/repos/acme/widgets") for call in calls)


def test_github_missing_repo_reports_not_found(monkeypatch):
    def fake_get(url, headers, timeout):
        if url.endswith("/user"):
            return 200, {"login": "octocat"}
        return 404, {"message": "Not Found"}

    monkeypatch.setattr(verify, "_get_json", fake_get)
    result = verify.verify_credential(
        platform="github",
        kind="pat",
        secret="ghp_ok",
        remote="github.com/acme/private",
    )
    assert result["ok"] is False
    assert result["code"] == "repo_not_found"
    assert result["can_read"] is False


def test_ssh_without_binary_is_reported(monkeypatch):
    monkeypatch.setattr(verify.shutil, "which", lambda name: None)
    result = verify.verify_credential(
        platform="github", kind="ssh", secret="-----BEGIN OPENSSH PRIVATE KEY-----"
    )
    assert result["ok"] is False
    assert result["code"] == "ssh_unavailable"
