"""工作令牌的授权文档：schema、规范化、匹配与上限校验。

这一层不碰数据库、不碰工具。令牌的 `grants_json` 在这里被严格校验成
`Grants`，之后再按会话与部署上限求值。
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class GrantError(ValueError):
    """授权文档不合法（保存时 400）。"""


class ToolGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)


class FsGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: str
    mode: Literal["ro", "rw"] = "ro"
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)


class RepoGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    remote: str
    actions: list[Literal["read", "push"]] = Field(default_factory=lambda: ["read"])
    branches: list[str] = Field(default_factory=lambda: ["*"])
    credential_secret: str | None = None


class NetworkGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["none", "allowlist", "any"] = "none"
    hosts: list[str] = Field(default_factory=list)


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_bash_seconds: float | None = Field(default=None, gt=0, le=600)
    max_jobs: int | None = Field(default=None, gt=0, le=64)


class Grants(BaseModel):
    """一张令牌的完整授权包。字段缺失走安全默认值。"""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    tools: ToolGrant = Field(default_factory=ToolGrant)
    fs: list[FsGrant] = Field(default_factory=list)
    repos: list[RepoGrant] = Field(default_factory=list)
    network: NetworkGrant = Field(default_factory=NetworkGrant)
    secrets: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    limits: Limits = Field(default_factory=Limits)


_WS_ROOT = "$workspace"
_PROJECT_ROOT = "$project"


def _dedupe(values: list[str]) -> list[str]:
    out: list[str] = []
    for raw in values:
        text = str(raw).strip()
        if text and text not in out:
            out.append(text)
    return out


def normalize_remote(remote: str) -> str:
    """把 GitHub 的 SSH/HTTPS 写法归一成 `host/owner/repo`（可含 glob）。"""
    value = str(remote or "").strip()
    if not value:
        raise GrantError("仓库 remote 不能为空")
    if re.match(r"^[A-Za-z0-9.-]+/[^/\s]+/[^/\s]+$", value) and "://" not in value:
        return value.rstrip("/").lower().removesuffix(".git")
    if value.startswith("git@"):
        match = re.match(r"^git@([^:]+):(.+)$", value)
        if match is None:
            raise GrantError(f"无法识别的 SSH remote：{remote}")
        host, path = match.group(1), match.group(2)
    else:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https", "ssh"):
            raise GrantError(f"只支持 GitHub 的 HTTP(S)/SSH remote：{remote}")
        if parsed.hostname is None:
            raise GrantError(f"remote 缺少 host：{remote}")
        host, path = parsed.hostname, parsed.path.lstrip("/")
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not host or not path:
        raise GrantError(f"无法识别的 remote：{remote}")
    return f"{host.lower()}/{path}"


def normalize_fs_root(root: str) -> str:
    text = str(root or "").strip()
    if not text:
        raise GrantError("目录 root 不能为空")
    if text in (_WS_ROOT, _PROJECT_ROOT):
        return text
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        raise GrantError(f"目录 root 必须是绝对路径或 {_WS_ROOT}/{_PROJECT_ROOT}：{root}")
    if ".." in candidate.parts:
        raise GrantError(f"目录 root 不能包含 ..：{root}")
    return str(candidate.resolve())


def _under(path: Path, roots: list[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _check_absolute_roots(fs: list[FsGrant], allowed_roots: list[Path]) -> None:
    for item in fs:
        root = Path(item.root).expanduser()
        if item.root in (_WS_ROOT, _PROJECT_ROOT):
            continue
        if not allowed_roots or not _under(root.resolve(), allowed_roots):
            raise GrantError(f"目录 {item.root} 不在部署方 allowed_roots 内")


def _check_readonly_roots(fs: list[FsGrant], readonly_roots: list[Path]) -> None:
    """部署显式标记为只读的目录，令牌不得申请写权限。

    这一条只对部署方声明的目录生效；`$workspace` / `$project` 的读写由令牌自定。
    """
    if not readonly_roots:
        return
    for item in fs:
        if item.mode != "rw" or item.root in (_WS_ROOT, _PROJECT_ROOT):
            continue
        root = Path(item.root).expanduser().resolve()
        if _under(root, readonly_roots):
            raise GrantError(f"目录 {item.root} 被部署方标记为只读，不能申请读写")


def secret_grantable(name: str, patterns: list[str]) -> bool:
    """`name` 是否落在部署方给的可授权凭证范围内。

    `grantable_secrets` 支持通配（`github_pat_*`）：受管部署里没法预知用户
    会创建哪一把 PAT，但可以限定前缀。精确名仍然是精确匹配。
    """
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def secret_allowed(name: str, patterns: list[str], registered: set[str] | None = None) -> bool:
    """凭证是否可被令牌引用：界面登记过的凭证 ∪ 部署白名单（含通配）。

    `registered` 是 `work_credentials` 表里登记过、值已写入 secrets.yaml 的名字；
    部署白名单仍然生效，作为可选上限（老配置与运维托管凭证走这条）。
    """
    return name in (registered or set()) or secret_grantable(name, patterns)


def normalize_grants(
    raw: Any,
    *,
    allowed_roots: list[Path],
    grantable_secrets: list[str],
    allowed_repo_hosts: list[str],
    registered_secrets: set[str] | None = None,
    readonly_roots: list[Path] | None = None,
) -> Grants:
    """严格校验并规范化一份授权文档；任何越界都抛 `GrantError`。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise GrantError("grants 必须是对象")
    try:
        grants = Grants.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {}
        raise GrantError(str(first.get("msg", "grants 格式非法"))) from exc

    grants.tools.allow = _dedupe(grants.tools.allow)
    grants.tools.deny = _dedupe(grants.tools.deny)
    for item in (*grants.tools.allow, *grants.tools.deny):
        if len(item) > 256:
            raise GrantError(f"工具模式过长：{item[:40]}…")

    for item in grants.fs:
        item.root = normalize_fs_root(item.root)
        item.include = _dedupe(item.include)
        item.exclude = _dedupe(item.exclude)
    _check_absolute_roots(grants.fs, allowed_roots)
    _check_readonly_roots(grants.fs, readonly_roots or [])

    for repo in grants.repos:
        repo.remote = normalize_remote(repo.remote)
        repo.actions = list(dict.fromkeys(repo.actions))
        if not repo.actions:
            raise GrantError(f"仓库 {repo.remote} 至少要有一个 action")
        repo.branches = _dedupe(repo.branches) or ["*"]
        host = repo.remote.split("/", 1)[0]
        if not any(fnmatch.fnmatchcase(host, pattern) for pattern in allowed_repo_hosts):
            raise GrantError(f"仓库 host 不在允许范围：{host}")
        if repo.credential_secret and not secret_allowed(
            repo.credential_secret, grantable_secrets, registered_secrets
        ):
            raise GrantError(
                f"凭证 {repo.credential_secret} 未登记，也不在部署白名单内；"
                "先在「添加凭证」里登记，或让部署方配置 grantable_secrets"
            )

    grants.network.hosts = _dedupe([h.lower() for h in grants.network.hosts])
    for host in grants.network.hosts:
        if "/" in host or "://" in host:
            raise GrantError(f"网络白名单只接受 host 模式：{host}")

    grants.secrets = _dedupe(grants.secrets)
    for name in grants.secrets:
        if not secret_allowed(name, grantable_secrets, registered_secrets):
            raise GrantError(
                f"密钥 {name} 未登记，也不在部署白名单内；"
                "先在「添加凭证」里登记，或让部署方配置 grantable_secrets"
            )

    grants.skills = _dedupe(grants.skills)
    return grants


def parse_stored_grants(raw: Any) -> Grants:
    """读取库里的旧授权；坏数据抛错，由服务层决定降级或告警。"""
    return Grants.model_validate(raw or {})


def matches_tool(pattern: str, tool: str) -> bool:
    return fnmatch.fnmatchcase(tool, pattern)


def token_allows_tool(grants: Grants, tool: str) -> tuple[bool, str]:
    if any(matches_tool(p, tool) for p in grants.tools.deny):
        return False, "deny"
    if not grants.tools.allow:
        return False, ""
    if any(matches_tool(p, tool) for p in grants.tools.allow):
        return True, "allow"
    return False, ""


def resolve_root(grant: FsGrant, *, workspace: str, project: str | None) -> Path | None:
    if grant.root == _WS_ROOT:
        return Path(workspace).expanduser().resolve()
    if grant.root == _PROJECT_ROOT:
        return Path(project).expanduser().resolve() if project else None
    return Path(grant.root).expanduser().resolve()


def _glob_match(rel: str, pattern: str) -> bool:
    if fnmatch.fnmatchcase(rel, pattern):
        return True
    try:
        return PurePosixPath(rel).match(pattern)
    except ValueError:
        return False


def path_match(
    grant: FsGrant,
    path: Path,
    *,
    workspace: str,
    project: str | None,
    write: bool,
) -> tuple[bool, int]:
    """返回 `(是否允许, 根路径深度)`；深度用于「最具体根优先」。"""
    root = resolve_root(grant, workspace=workspace, project=project)
    if root is None:
        return False, -1
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return False, -1
    if resolved != root and root not in resolved.parents:
        return False, -1
    if write and grant.mode != "rw":
        return False, -1
    rel = "." if resolved == root else resolved.relative_to(root).as_posix()
    if grant.include and not any(_glob_match(rel, pattern) for pattern in grant.include):
        return False, -1
    if any(_glob_match(rel, pattern) for pattern in grant.exclude):
        return False, -1
    return True, len(root.parts)


def token_path_rule(
    grants: Grants,
    path: Path,
    *,
    workspace: str,
    project: str | None,
    write: bool,
) -> tuple[bool, str]:
    best_depth = -1
    allowed = False
    rule = ""
    for index, grant in enumerate(grants.fs):
        ok, depth = path_match(
            grant, path, workspace=workspace, project=project, write=write
        )
        if not ok:
            continue
        # 最具体根优先；同深度时 rw 优先（写请求本身只命中 rw 才会到这里）。
        if depth > best_depth or (depth == best_depth and grant.mode == "rw"):
            best_depth = depth
            allowed = True
            rule = f"fs[{index}]:{grant.root}:{grant.mode}"
    return allowed, rule


def token_allows_repo(
    grants: Grants, remote: str, action: str, branch: str
) -> tuple[bool, str]:
    best: tuple[int, str] | None = None
    for index, repo in enumerate(grants.repos):
        if not fnmatch.fnmatchcase(remote, repo.remote):
            continue
        if action not in repo.actions:
            continue
        if action == "push" and branch:
            if not any(fnmatch.fnmatchcase(branch, pattern) for pattern in repo.branches):
                continue
        depth = repo.remote.count("/") + len(repo.remote.replace("*", ""))
        current = (depth, f"repos[{index}]:{repo.remote}:{action}")
        if best is None or current[0] > best[0]:
            best = current
    return (True, best[1]) if best is not None else (False, "")


def token_credential(
    grants: Grants, remote: str, action: str, branch: str
) -> str | None:
    """命中的 repo 规则里最具体、且带 credential_secret 的那个。"""
    best: tuple[int, str] | None = None
    for repo in grants.repos:
        if not fnmatch.fnmatchcase(remote, repo.remote):
            continue
        if action not in repo.actions:
            continue
        if action == "push" and branch and not any(
            fnmatch.fnmatchcase(branch, pattern) for pattern in repo.branches
        ):
            continue
        if not repo.credential_secret:
            continue
        depth = repo.remote.count("/") + len(repo.remote.replace("*", ""))
        if best is None or depth > best[0]:
            best = (depth, repo.credential_secret)
    return best[1] if best else None


def token_allows_host(grants: Grants, host: str) -> tuple[bool, str]:
    value = host.strip().lower()
    if grants.network.mode == "any":
        return True, "network:any"
    if grants.network.mode == "none":
        return False, ""
    for pattern in grants.network.hosts:
        if fnmatch.fnmatchcase(value, pattern):
            return True, f"network:{pattern}"
    return False, ""


def token_allows_secret(grants: Grants, name: str) -> bool:
    return name in grants.secrets or any(
        repo.credential_secret == name for repo in grants.repos
    )


def token_allows_skill(grants: Grants, name: str) -> bool:
    # P2：空列表表示不限制（兼容旧令牌）；非空时按名字/通配筛选。
    if not grants.skills:
        return True
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in grants.skills)


def grant_summary(grants: Grants) -> dict[str, Any]:
    return {
        "tools": len(grants.tools.allow),
        "fs": len(grants.fs),
        "repos": len(grants.repos),
        "network": grants.network.mode,
        "secrets": len(grants.secrets)
        + sum(1 for repo in grants.repos if repo.credential_secret),
        "skills": len(grants.skills),
    }


__all__ = [
    "FsGrant",
    "GrantError",
    "Grants",
    "Limits",
    "NetworkGrant",
    "RepoGrant",
    "ToolGrant",
    "grant_summary",
    "matches_tool",
    "normalize_grants",
    "normalize_remote",
    "parse_stored_grants",
    "path_match",
    "resolve_root",
    "secret_allowed",
    "secret_grantable",
    "token_allows_host",
    "token_allows_repo",
    "token_allows_secret",
    "token_allows_skill",
    "token_allows_tool",
    "token_credential",
    "token_path_rule",
]
