"""凭证只读探测：确认「这把凭证现在能不能用、能读还是能推」。

设计约束（安全优先）：

- 目标主机由平台固定（GitHub / GitLab），**不接受调用方传 URL**，仓库只接受
  `host/owner/repo` 形态且 host 必须命中部署 `allowed_repo_hosts`，避免变成 SSRF 跳板。
- 禁止重定向、禁用环境代理（`ProxyHandler({})`）、带超时；只发只读 GET。
- 返回值永远不含凭证值；错误细节最多保留一行服务端消息。
- SSH 私钥只写进临时目录（0600），探测结束随临时目录删除；`known_hosts` 也用临时文件，
  不污染宿主。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

GITHUB_API = "https://api.github.com"
GITLAB_API = "https://gitlab.com/api/v4"
_USER_AGENT = "zportico-credential-verify/1"
_SSH_HOST = {"github": "github.com", "gitlab": "gitlab.com"}
_REMOTE_RE = re.compile(
    r"^(?P<host>github\.com|gitlab\.com)/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?$",
    re.IGNORECASE,
)


class VerifyError(ValueError):
    """凭证探测无法进行（参数/网络错误），由路由转成 400/502。"""


def parse_remote(remote: str) -> tuple[str, str, str]:
    """把 `host/owner/repo` 解析成 (host, owner, repo)；不合法抛 `VerifyError`。"""
    match = _REMOTE_RE.match(remote.strip())
    if match is None:
        raise VerifyError("仓库要写成 host/owner/repo（例如 github.com/acme/demo）")
    return (
        match.group("host").lower(),
        match.group("owner"),
        match.group("repo"),
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        # 返回 None = 不跟随；urllib 会把 3xx 当 HTTPError 抛出来，由下面统一处理。
        return None


def _get_json(url: str, headers: dict[str, str], timeout: float) -> tuple[int, dict]:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect()
    )
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
            **headers,
        },
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(200_000).decode("utf-8", "replace")
            return int(response.status), json.loads(body or "{}")
    except urllib.error.HTTPError as exc:
        detail = ""
        with contextlib.suppress(Exception):
            detail = exc.read(4096).decode("utf-8", "replace")
        with contextlib.suppress(Exception):
            payload = json.loads(detail or "{}")
            detail = str(
                payload.get("message")
                or payload.get("error")
                or payload.get("error_description")
                or detail
            )
        return int(exc.code), {"message": detail[:300]}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise VerifyError(f"网络不可达：{exc}") from exc


def _result(**overrides) -> dict:
    base = {
        "ok": False,
        "code": "",
        "detail": "",
        "user": None,
        "can_read": None,
        "can_push": None,
        "remote": None,
        "checked_at": datetime.now(UTC).isoformat(),
    }
    base.update(overrides)
    return base


def _verify_github(secret: str, remote: str | None, timeout: float) -> dict:
    status, payload = _get_json(
        f"{GITHUB_API}/user",
        {
            "Authorization": f"Bearer {secret}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout,
    )
    if status == 401:
        return _result(code="invalid", detail="GitHub 返回 401：凭证无效或已过期")
    if status == 403:
        return _result(code="forbidden", detail=f"GitHub 返回 403：{payload.get('message', '')}")
    if status != 200:
        return _result(code="unexpected_status", detail=f"GitHub 返回 {status}")
    login = payload.get("login")
    result = _result(ok=True, code="ok", user=login, detail="凭证有效")
    if not remote:
        return result
    host, owner, repo = parse_remote(remote)
    if host != "github.com":
        raise VerifyError("GitHub 凭证只能探测 github.com 上的仓库")
    status, payload = _get_json(
        f"{GITHUB_API}/repos/{owner}/{repo}",
        {
            "Authorization": f"Bearer {secret}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        timeout,
    )
    if status == 404:
        return _result(
            code="repo_not_found",
            user=login,
            detail="仓库不存在，或这把凭证看不到它（私有仓库需要该仓库授权）",
            remote=remote,
            can_read=False,
            can_push=False,
        )
    if status != 200:
        return _result(
            code="repo_unexpected_status",
            user=login,
            detail=f"读取仓库返回 {status}: {str(payload.get('message', ''))[:120]}",
            remote=remote,
        )
    perms = payload.get("permissions") or {}
    can_read = bool(perms.get("pull") or perms.get("triage") or perms.get("push") or perms.get("admin") or perms.get("maintain"))
    can_push = bool(perms.get("push") or perms.get("admin"))
    if not can_read:
        return _result(
            code="no_read",
            user=login,
            detail="凭证有效，但没有该仓库的读权限",
            remote=remote,
            can_read=False,
            can_push=False,
        )
    return _result(
        ok=True,
        code="ok",
        user=login,
        can_read=True,
        can_push=can_push,
        detail="可读，可推送" if can_push else "可读，不可推送",
        remote=remote,
    )


def _gitlab_access_level(payload: dict) -> int:
    permissions = payload.get("permissions") or {}
    for key in ("project_access", "group_access"):
        level = (permissions.get(key) or {}).get("access_level")
        if isinstance(level, int):
            return level
    return 0


def _verify_gitlab(secret: str, remote: str | None, timeout: float) -> dict:
    status, payload = _get_json(
        f"{GITLAB_API}/user",
        {"PRIVATE-TOKEN": secret},
        timeout,
    )
    if status == 401:
        return _result(code="invalid", detail="GitLab 返回 401：凭证无效或已过期")
    if status != 200:
        return _result(code="unexpected_status", detail=f"GitLab 返回 {status}")
    login = payload.get("username")
    result = _result(ok=True, code="ok", user=login, detail="凭证有效")
    if not remote:
        return result
    host, owner, repo = parse_remote(remote)
    if host != "gitlab.com":
        raise VerifyError("GitLab 凭证只能探测 gitlab.com 上的仓库")
    project = urllib.parse.quote(f"{owner}/{repo}", safe="")
    status, payload = _get_json(
        f"{GITLAB_API}/projects/{project}",
        {"PRIVATE-TOKEN": secret},
        timeout,
    )
    if status == 404:
        return _result(
            code="repo_not_found",
            user=login,
            detail="项目不存在，或这把凭证看不到它",
            remote=remote,
            can_read=False,
            can_push=False,
        )
    if status != 200:
        return _result(
            code="repo_unexpected_status",
            user=login,
            detail=f"读取项目返回 {status}",
            remote=remote,
        )
    level = _gitlab_access_level(payload)
    can_read = level >= 20
    can_push = level >= 30
    if not can_read:
        return _result(
            code="no_read",
            user=login,
            detail="凭证有效，但没有该项目的读权限",
            remote=remote,
            can_read=False,
            can_push=False,
        )
    return _result(
        ok=True,
        code="ok",
        user=login,
        can_read=True,
        can_push=can_push,
        detail="可读，可推送" if can_push else "可读，不可推送",
        remote=remote,
    )


def _verify_ssh(platform: str, secret: str, timeout: float) -> dict:
    host = _SSH_HOST.get(platform)
    if host is None:
        raise VerifyError("SSH 凭证只支持 GitHub / GitLab")
    if shutil.which("ssh") is None:
        return _result(code="ssh_unavailable", detail="宿主机没有 ssh 命令，无法探测")
    with tempfile.TemporaryDirectory(prefix="portico-verify-") as tmp:
        key_path = os.path.join(tmp, "key")
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(secret if secret.endswith("\n") else secret + "\n")
        known_hosts = os.path.join(tmp, "known_hosts")
        command = [
            "ssh",
            "-T",
            "-i",
            key_path,
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"UserKnownHostsFile={known_hosts}",
            "-o",
            f"ConnectTimeout={max(3, int(timeout))}",
            f"git@{host}",
        ]
        try:
            completed = subprocess.run(  # noqa: S603 - 命令是常量 + 临时密钥路径
                command,
                capture_output=True,
                text=True,
                timeout=timeout + 5,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return _result(code="ssh_timeout", detail=f"连接 {host} 超时")
        output = f"{completed.stdout}\n{completed.stderr}".lower()
        if "successfully authenticated" in output or "welcome to gitlab" in output:
            return _result(
                ok=True,
                code="ok",
                user=None,
                detail=f"{host} 接受这把 SSH 密钥",
            )
        if "permission denied" in output or "publickey" in output:
            return _result(code="invalid", detail=f"{host} 拒绝了这把 SSH 密钥")
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        return _result(
            code="ssh_failed",
            detail=(detail[0][:200] if detail else f"ssh 退出码 {completed.returncode}"),
        )


def verify_credential(
    *,
    platform: str,
    kind: str,
    secret: str,
    remote: str | None = None,
    timeout: float = 10.0,
) -> dict:
    """探测一把凭证；只读、限时、目标固定，返回结构见 `_result`。"""
    if not secret.strip():
        raise VerifyError("凭证值为空")
    if platform not in ("github", "gitlab"):
        return _result(
            code="unsupported",
            detail="通用 API 密钥没有可用的只读探测接口，未做验证",
        )
    if remote:
        host, _, _ = parse_remote(remote)
        expected = "github.com" if platform == "github" else "gitlab.com"
        if host != expected:
            raise VerifyError(f"{platform} 凭证只能探测 {expected} 上的仓库")
    if kind == "ssh":
        return _verify_ssh(platform, secret, timeout)
    if kind != "pat":
        return _result(
            code="unsupported",
            detail="只有 PAT / SSH 私钥支持探测，API key 未做验证",
        )
    if platform == "github":
        return _verify_github(secret, remote, timeout)
    return _verify_gitlab(secret, remote, timeout)


__all__ = ["VerifyError", "parse_remote", "verify_credential"]
