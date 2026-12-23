"""auth.worktoken：服务端工作令牌、绑定、授权解析与审计。

它是唯一写令牌/绑定的地方，也是 `access_control` 能力的实现。工具插件只拿
`AccessDecision`，不直接读令牌表；令牌也不是给模型持有的 bearer 字符串。
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import os
import re
import secrets as _secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from authz_grants import (
    GrantError,
    Grants,
    grant_summary,
    normalize_grants,
    parse_stored_grants,
    resolve_root,
    secret_allowed,
    token_allows_host,
    token_allows_repo,
    token_allows_secret,
    token_allows_skill,
    token_allows_tool,
    token_credential,
    token_path_rule,
)
from authz_store import WorkTokenStore, new_token_id, utcnow_iso
from credential_verify import VerifyError, verify_credential
from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.access import (
    ACCESS_CONTROL_CAPABILITY,
    AccessDecision,
    RepoCredential,
)
from portico.kernel.auth import auth_enabled, is_authenticated
from portico.kernel.errors import Conflict, InvalidRequest, NotFound, PermissionDenied
from portico.kernel.fs import is_sensitive_path
from portico.kernel.storage import migrate
from portico.kernel.tooling import ToolSpec
from portico.sdk import PluginBase

PREFIX = "/api/v1"
PLUGIN_ID = "auth.worktoken"
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
#: 提问不是资源能力：令牌没写它也应允许，否则 agent 连问题都问不出来。
_ALWAYS_ALLOWED_TOOLS = {"ask_user"}

#: 凭证名前缀 → 平台。只用于界面分组与图标，安全判断仍走白名单。
_SECRET_PLATFORMS = (
    ("github_pat", "github"),
    ("github_ssh", "github"),
    ("github", "github"),
    ("gitlab_pat", "gitlab"),
    ("gitlab_ssh", "gitlab"),
    ("gitlab", "gitlab"),
)

#: 允许界面登记的凭证名前缀。安全边界：部署密钥（`ZHIPUAI_API_KEY` 这类）不匹配，
#: 因此永远进不了登记表、也不会被令牌引用；新增平台时把前缀加在这里。
_CREDENTIAL_PREFIXES = (
    "github_pat_",
    "github_ssh_",
    "github_key_",
    "gitlab_pat_",
    "gitlab_ssh_",
    "gitlab_key_",
    "api_key_",
)


def _secret_platform(name: str) -> str:
    lowered = name.lower()
    for prefix, platform in _SECRET_PLATFORMS:
        if lowered.startswith(prefix):
            return platform
    return "generic"


def _secret_kind(name: str) -> str:
    lowered = name.lower()
    if "ssh" in lowered or "private_key" in lowered:
        return "ssh"
    if "pat" in lowered or "token" in lowered or "key" in lowered:
        return "pat"
    return "api_key"


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: 与 api.v1 共用同一个 SQLite 文件；迁移表按插件 id 隔离。
    #: 空 = 跟随 api.v1 的 db_name（同一 SQLite 文件）。
    db_name: str = ""
    mode: Literal["off", "bound", "enforced"] = "bound"
    grantable_roots: list[str] = Field(default_factory=list)
    grantable_secrets: list[str] = Field(default_factory=list)
    allowed_repo_hosts: list[str] = Field(default_factory=lambda: ["github.com"])
    allow_global_git_token: bool = False
    allow_host_ssh: bool = False
    high_risk_tools: list[str] = Field(default_factory=lambda: ["bash", "job_start"])
    max_tokens_per_session: int = Field(default=8, ge=1, le=64)
    max_tokens_per_project: int = Field(default=16, ge=1, le=128)
    audit_retention_days: int = Field(default=90, ge=0, le=3650)
    enforced_allowlist: list[str] = Field(default_factory=list)
    admin_token_env: str = "PORTICO_AUTHZ_ADMIN_TOKEN"
    #: 部署显式标记为只读的目录：令牌不能对它们申请 rw（$workspace/$project 不受影响）。
    readonly_roots: list[str] = Field(default_factory=list)
    #: 目录的显示名（界面目录选择器用），键是 allowed_roots 里的原始写法。
    root_labels: dict[str, str] = Field(default_factory=dict)


@dataclass(frozen=True)
class EffectiveAccess:
    session_id: str
    root_session_id: str
    mode: str
    project_id: str | None
    workspace: str | None
    tokens: tuple[dict[str, Any], ...] = ()
    grants: tuple[Grants, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def has_tokens(self) -> bool:
        return bool(self.tokens)

    @property
    def token_ids(self) -> tuple[str, ...]:
        return tuple(str(token["id"]) for token in self.tokens)

    @property
    def token_names(self) -> tuple[str, ...]:
        return tuple(str(token["name"]) for token in self.tokens)


def _host_name(host_header: str) -> str:
    host = (host_header or "").strip()
    if host.startswith("["):
        return host.split("]", 1)[0].lstrip("[").lower()
    return host.rsplit(":", 1)[0].lower() if ":" in host else host.lower()


def _require_local_origin(request: Request, *, admin_env: str) -> None:
    host = request.headers.get("host") or ""
    name = _host_name(host)
    if not (auth_enabled() and is_authenticated(request)):
        if name not in _LOOPBACK_HOSTS and not name.startswith("127."):
            raise PermissionDenied("写工作令牌只允许通过本机回环地址访问")
        expected = os.environ.get(admin_env, "").strip()
        if expected:
            supplied = request.headers.get("x-portico-admin", "").strip()
            if not supplied or not _secrets.compare_digest(supplied, expected):
                raise PermissionDenied("缺少或错误的管理凭证")
    origin = request.headers.get("origin")
    if origin:
        expected_origin = f"{request.url.scheme}://{host}"
        if origin.rstrip("/") != expected_origin.rstrip("/"):
            raise PermissionDenied(f"跨站请求被拒绝：Origin {origin} 与 Host {host} 不一致")


class TokenCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    grants: dict[str, Any] = Field(default_factory=dict)
    #: 新建默认禁用：先建令牌、核对权限，再显式启用。
    enabled: bool = False
    expires_at: str | None = None


class TokenUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    grants: dict[str, Any] | None = None
    enabled: bool | None = None
    expires_at: str | None = None
    expected_version: int | None = None


class BindIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_ids: list[str] = Field(default_factory=list)
    inherit_project: bool | None = None


class CredentialIn(BaseModel):
    """登记一把已经写进 secrets.yaml 的凭证（只登记元数据，值不进来）。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    platform: Literal["github", "gitlab", "generic"] = "generic"
    kind: Literal["pat", "ssh", "api_key"] = "api_key"
    label: str = ""


class CredentialVerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    remote: str | None = None


class AccessCheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_type: Literal["tool", "path", "repo", "host", "secret", "skill"]
    resource: str
    action: str = "read"
    branch: str = ""


class WorkTokenService:
    def __init__(self, store: WorkTokenStore, config: Config, ctx: Any) -> None:
        self._store = store
        self._config = config
        self._ctx = ctx

    # ---------- 上限与全局配置 ----------

    def _agent(self) -> Any:
        try:
            return self._ctx.runtime.config.agent
        except Exception:  # noqa: BLE001
            return None

    def _allowed_roots(self) -> list[Path]:
        roots: list[Path] = []
        raw = getattr(self._agent(), "allowed_roots", []) or []
        for item in raw:
            with contextlib.suppress(OSError):
                roots.append(Path(str(item)).expanduser().resolve())
        return roots

    def grantable_roots(self) -> list[str]:
        return [str(item) for item in self._allowed_roots()]

    def _readonly_roots(self) -> list[Path]:
        roots: list[Path] = []
        for item in self._config.readonly_roots:
            with contextlib.suppress(OSError):
                roots.append(Path(str(item)).expanduser().resolve())
        return roots

    def root_options(self) -> list[dict[str, Any]]:
        """目录选择器的数据：路径 + 是否可写 + 显示名。

        `writable` 只是部署侧建议（容器/bwrap 的只读绑定与宿主权限口径不同），
        真正写不写得动仍以运行时为准；显式标进 `readonly_roots` 的目录会在保存时
        硬拒 rw，这条不依赖推测。
        """
        readonly = self._readonly_roots()
        out: list[dict[str, Any]] = []
        for root in self._allowed_roots():
            declared_readonly = any(
                root == item or item in root.parents for item in readonly
            )
            writable = os.access(root, os.W_OK) and not declared_readonly
            label = ""
            for raw, text in self._config.root_labels.items():
                with contextlib.suppress(OSError):
                    if Path(str(raw)).expanduser().resolve() == root:
                        label = str(text)
                        break
            out.append(
                {
                    "path": str(root),
                    "writable": bool(writable),
                    # 显式只读（保存时硬拒 rw）与「只是探测到不可写」要分开：
                    # 后者在容器/bwrap 下可能是误判，只作提示。
                    "readonly": bool(declared_readonly),
                    "label": label or root.name or str(root),
                    "source": "allowed_roots",
                }
            )
        return out

    def grantable_secrets(self) -> list[str]:
        return [str(item) for item in self._config.grantable_secrets if str(item).strip()]

    def allowed_repo_hosts(self) -> list[str]:
        return [str(item).strip().lower() for item in self._config.allowed_repo_hosts if str(item).strip()]

    @property
    def allow_global_git_token(self) -> bool:
        return bool(self._config.allow_global_git_token)

    @property
    def allow_host_ssh(self) -> bool:
        return bool(self._config.allow_host_ssh)

    def registered_tools(self) -> list[str]:
        """当前工具表里的工具名（界面据此渲染可点选清单）。

        工具运行时没起来时返回空列表，前端退回内置分组；不能因此让编辑器打不开。
        """
        try:
            runtime = self._ctx.capabilities.get("tool_runtime")
            specs = runtime.list_tools(None) if runtime is not None else []
        except Exception:  # noqa: BLE001 - 读工具表失败不该挡住配置界面
            return []
        return sorted({str(spec.name) for spec in specs})

    def configured_secrets(self) -> list[str]:
        """部署白名单范围内**已经填过值**的凭证名（值不出内核）。"""
        with contextlib.suppress(Exception):
            return sorted(self._ctx.secrets.names())
        return []

    def registered_secrets(self) -> set[str]:
        """界面登记过的凭证名（值在 secrets.yaml，名字在 work_credentials）。"""
        with contextlib.suppress(Exception):
            return self._store.credential_names()
        return set()

    def secret_allowed_name(self, name: str) -> bool:
        return secret_allowed(name, self.grantable_secrets(), self.registered_secrets())

    def _credential_view(self, row: dict[str, Any], configured: set[str]) -> dict[str, Any]:
        name = str(row["name"])
        verified = row.get("last_verify_ok")
        return {
            "name": name,
            "pattern": name,
            "platform": str(row.get("platform") or "generic"),
            "kind": str(row.get("kind") or "api_key"),
            "label": str(row.get("label") or ""),
            "configured": name in configured,
            "registered": True,
            "last_verified_at": row.get("last_verified_at"),
            "last_verify_ok": None if verified is None else bool(verified),
            "last_verify_detail": str(row.get("last_verify_detail") or ""),
        }

    def list_credentials(self) -> list[dict[str, Any]]:
        """凭证清单：界面登记过的 + 部署白名单（老配置/运维托管）里已配置的。

        值永远不会出现在返回里；平台/类型来自登记记录，没登记的按名字前缀推断。
        """
        configured = set(self.configured_secrets())
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for row in self._store.list_credentials():
            item = self._credential_view(row, configured)
            seen.add(str(item["name"]))
            out.append(item)
        for pattern in self.grantable_secrets():
            # 通配项（`github_pat_*`）只列出已存在的密钥；精确项即使没填也列出来，
            # 运维才知道「这个槽位存在但还空着」。
            names = (
                [name for name in sorted(configured) if fnmatch.fnmatchcase(name, pattern)]
                if "*" in pattern
                else [pattern]
            )
            for name in names:
                if name in seen:
                    continue
                out.append(
                    {
                        "name": name,
                        "pattern": pattern,
                        "platform": _secret_platform(name),
                        "kind": _secret_kind(name),
                        "label": "",
                        "configured": name in configured,
                        "registered": False,
                        "last_verified_at": None,
                        "last_verify_ok": None,
                        "last_verify_detail": "",
                    }
                )
                seen.add(name)
        return out

    #: 兼容旧调用点（options 路由曾用这个名字）。
    def credential_options(self) -> list[dict[str, Any]]:
        return self.list_credentials()

    def register_credential(
        self, *, name: str, platform: str = "generic", kind: str = "api_key", label: str = ""
    ) -> dict[str, Any]:
        """登记一把已写入 secrets.yaml 的凭证，使其可被令牌引用。"""
        name = (name or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", name):
            raise InvalidRequest("凭证名只允许字母、数字、下划线、点和短横，长度 1–128")
        if not any(name.startswith(prefix) for prefix in _CREDENTIAL_PREFIXES):
            raise InvalidRequest(
                "凭证名要以平台前缀开头（github_pat_ / github_ssh_ / github_key_ / "
                "gitlab_pat_ / gitlab_ssh_ / gitlab_key_ / api_key_）；"
                "部署密钥不能登记成令牌凭证"
            )
        if platform not in ("github", "gitlab", "generic"):
            raise InvalidRequest(f"未知凭证平台：{platform}")
        if kind not in ("pat", "ssh", "api_key"):
            raise InvalidRequest(f"未知凭证类型：{kind}")
        if name not in set(self.configured_secrets()):
            raise InvalidRequest(f"凭证 {name} 还没有值；先写入 secrets.yaml 再登记")
        row = self._store.upsert_credential(
            name=name,
            platform=platform,
            kind=kind,
            label=(label or "").strip()[:200],
        )
        return self._credential_view(row, set(self.configured_secrets()))

    async def verify_credential(self, name: str, remote: str | None = None) -> dict[str, Any]:
        """只读探测一把已登记凭证；结果落库供界面显示「上次验证」。"""
        row = self._store.get_credential(name)
        if row is None:
            raise NotFound(f"凭证未登记：{name}")
        try:
            secret = self._ctx.secrets.require(name)
        except Exception as exc:  # noqa: BLE001 - 未配置/未声明统一按「还没值」
            raise InvalidRequest(f"凭证 {name} 还没有值") from exc
        remote = (remote or "").strip() or None
        if remote:
            host = remote.split("/", 1)[0].lower()
            if not any(fnmatch.fnmatchcase(host, item) for item in self.allowed_repo_hosts()):
                raise InvalidRequest(f"仓库 host 不在允许范围：{host}")
        try:
            result = await asyncio.to_thread(
                verify_credential,
                platform=str(row.get("platform") or "generic"),
                kind=str(row.get("kind") or "api_key"),
                secret=secret,
                remote=remote,
            )
        except VerifyError as exc:
            raise InvalidRequest(str(exc)) from exc
        self._store.record_verify(
            name, ok=bool(result.get("ok")), detail=str(result.get("detail") or "")
        )
        result["name"] = name
        return result

    def delete_credential(self, name: str, *, delete_secret: bool = False) -> None:
        """解除登记；仍被令牌引用时拒绝，避免让令牌指向不存在的凭证。"""
        if self._store.get_credential(name) is None:
            raise NotFound(f"凭证未登记：{name}")
        referencing = self._store.tokens_referencing_secret(name)
        if referencing:
            raise Conflict(f"凭证仍被令牌引用：{'、'.join(referencing)}")
        self._store.delete_credential(name)
        if delete_secret:
            with contextlib.suppress(Exception):
                self._ctx.secrets.delete(name)

    def _validate_grants(self, raw: dict[str, Any]) -> dict[str, Any]:
        try:
            grants = normalize_grants(
                raw,
                allowed_roots=self._allowed_roots(),
                grantable_secrets=self.grantable_secrets(),
                allowed_repo_hosts=self.allowed_repo_hosts(),
                registered_secrets=self.registered_secrets(),
                readonly_roots=self._readonly_roots(),
            )
        except GrantError as exc:
            raise InvalidRequest(str(exc)) from exc
        return grants.model_dump(mode="json")

    # ---------- 令牌 CRUD ----------

    def create_token(self, body: TokenCreate) -> dict[str, Any]:
        name = body.name.strip()
        if not name or len(name) > 64:
            raise InvalidRequest("令牌名必须为 1–64 个字符")
        grants = self._validate_grants(body.grants)
        if body.expires_at is not None and not body.expires_at.strip():
            raise InvalidRequest("expires_at 不能为空串")
        try:
            return self._store.create(
                name=name,
                description=body.description.strip()[:500],
                grants=grants,
                enabled=body.enabled,
                expires_at=body.expires_at,
            )
        except Exception as exc:  # sqlite uniqueness
            if "UNIQUE" in str(exc).upper():
                raise InvalidRequest(f"令牌名已存在：{name}") from exc
            raise

    def update_token(self, token_id: str, body: TokenUpdate) -> dict[str, Any]:
        grants = self._validate_grants(body.grants) if body.grants is not None else None
        if body.name is not None:
            name = body.name.strip()
            if not name or len(name) > 64:
                raise InvalidRequest("令牌名必须为 1–64 个字符")
            body = body.model_copy(update={"name": name})
        try:
            updated, error = self._store.update(
            token_id,
            name=(body.name.strip() if body.name is not None else None),
            description=(body.description.strip()[:500] if body.description is not None else None),
            grants=grants,
            enabled=body.enabled,
            expires_at=body.expires_at,
            set_expires="expires_at" in body.model_fields_set,
                expected_version=body.expected_version,
            )
        except Exception as exc:  # sqlite uniqueness
            if "UNIQUE" in str(exc).upper():
                raise InvalidRequest(f"令牌名已存在：{body.name}") from exc
            raise
        if updated is None:
            raise NotFound(f"未知工作令牌：{token_id}")
        if error == "version_conflict":
            raise InvalidRequest("令牌已被其它操作修改，请刷新后重试")
        return updated

    def bind_session(
        self, session_id: str, token_ids: list[str], inherit_project: bool | None
    ) -> dict[str, Any]:
        info = self._store.session_info(session_id)
        if info is None or str(info["id"]) != session_id:
            raise NotFound(f"未知会话：{session_id}")
        self._validate_token_ids(token_ids, limit=self._config.max_tokens_per_session)
        self._store.set_bindings("session", session_id, token_ids)
        if inherit_project is not None:
            self._store.set_inherit_project(session_id, inherit_project)
        self._audit_binding(session_id, "session", session_id, token_ids)
        return self.session_bindings(session_id)

    def bind_project(self, project_id: str, token_ids: list[str]) -> dict[str, Any]:
        if self._store.project_info(project_id) is None:
            raise NotFound(f"未知项目：{project_id}")
        self._validate_token_ids(token_ids, limit=self._config.max_tokens_per_project)
        self._store.set_bindings("project", project_id, token_ids)
        self._audit_binding(project_id, "project", project_id, token_ids)
        return self.project_bindings(project_id)

    def validate_token_ids(self, token_ids: list[str], *, limit: int) -> None:
        self._validate_token_ids(token_ids, limit=limit)

    def purge_scope(self, scope_type: str, scope_id: str) -> None:
        self._store.purge_scope(scope_type, scope_id)

    def session_exists(self, session_id: str) -> bool:
        info = self._store.session_info(session_id)
        return info is not None and str(info.get("id")) == session_id

    def _validate_token_ids(self, token_ids: list[str], *, limit: int) -> None:
        ids = list(dict.fromkeys(token_ids))
        if len(ids) > limit:
            raise InvalidRequest(f"最多绑定 {limit} 张令牌")
        for token_id in ids:
            if self._store.get(token_id) is None:
                raise InvalidRequest(f"未知工作令牌：{token_id}")

    def _audit_binding(self, scope_id: str, scope_type: str, target: str, token_ids: list[str]) -> None:
        self._store.audit(
            session_id=target if scope_type == "session" else "",
            root_session_id=target if scope_type == "session" else "",
            resource_type="binding",
            resource=f"{scope_type}:{scope_id}",
            action="bind",
            decision="allow",
            reason="用户更新绑定",
            token_ids=token_ids,
        )

    def _token_summary(self, token: dict[str, Any]) -> dict[str, Any]:
        bindings = self._store.bindings_for_token(str(token["id"]))
        counts = {"projects": 0, "sessions": 0}
        for binding in bindings:
            if binding["scope_type"] == "project":
                counts["projects"] += 1
            else:
                counts["sessions"] += 1
        try:
            grants = parse_stored_grants(token.get("grants"))
            summary = grant_summary(grants)
        except Exception:  # noqa: BLE001
            summary = {}
        return {
            "id": token["id"],
            "name": token["name"],
            "description": token.get("description", ""),
            "enabled": bool(token.get("enabled", False)),
            "expires_at": token.get("expires_at"),
            "created_at": token.get("created_at"),
            "updated_at": token.get("updated_at"),
            "version": token.get("version", 1),
            "summary": summary,
            "bound": counts,
        }

    def list_tokens(self) -> list[dict[str, Any]]:
        return [self._token_summary(token) for token in self._store.list()]

    def get_token(self, token_id: str) -> dict[str, Any]:
        token = self._store.get(token_id)
        if token is None:
            raise NotFound(f"未知工作令牌：{token_id}")
        out = self._token_summary(token)
        out["grants"] = token.get("grants", {})
        return out

    def set_enabled(self, token_id: str, enabled: bool) -> dict[str, Any]:
        token = self._store.set_enabled(token_id, enabled)
        if token is None:
            raise NotFound(f"未知工作令牌：{token_id}")
        return self.get_token(token_id)

    def delete_token(self, token_id: str, *, confirm: str) -> None:
        if confirm != token_id:
            raise InvalidRequest("物理删除必须带 confirm=<token_id>")
        if not self._store.delete(token_id):
            raise NotFound(f"未知工作令牌：{token_id}")

    def duplicate_token(self, token_id: str) -> dict[str, Any]:
        token = self._store.get(token_id)
        if token is None:
            raise NotFound(f"未知工作令牌：{token_id}")
        body = TokenCreate(
            name=f"{token['name']}（副本）",
            description=token.get("description", ""),
            grants=token.get("grants", {}),
            enabled=bool(token.get("enabled", False)),
            expires_at=token.get("expires_at"),
        )
        return self.create_token(body)

    # ---------- 解析 ----------

    def _active_tokens(self, session_id: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[Grants], list[str]]:
        info = self._store.session_info(session_id)
        if info is None:
            return {}, [], [], []
        root = str(info["id"])
        ids = list(self._store.binding_ids("session", root))
        project_id = info.get("project_id")
        if project_id and self._store.inherit_project(root):
            ids.extend(self._store.binding_ids("project", str(project_id)))
        tokens: list[dict[str, Any]] = []
        grants: list[Grants] = []
        warnings: list[str] = []
        now = datetime.now(UTC)
        for token_id in dict.fromkeys(ids):
            token = self._store.get(token_id)
            if token is None:
                warnings.append(f"绑定引用了不存在的令牌 {token_id}，已忽略")
                continue
            if not token.get("enabled", False):
                warnings.append(f"令牌 {token['name']} 已禁用，不生效")
                continue
            expires = token.get("expires_at")
            if expires:
                try:
                    expiry = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
                except ValueError:
                    warnings.append(f"令牌 {token['name']} 的过期时间非法，已忽略")
                    continue
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=UTC)
                if expiry <= now:
                    warnings.append(f"令牌 {token['name']} 已过期，不生效")
                    continue
            try:
                grants.append(parse_stored_grants(token.get("grants")))
                tokens.append(token)
            except Exception:  # noqa: BLE001
                warnings.append(f"令牌 {token['name']} 的授权数据非法，已忽略")
        return info, tokens, grants, warnings

    def effective(self, session_id: str) -> EffectiveAccess:
        info, tokens, grants, warnings = self._active_tokens(session_id)
        root = str(info.get("id") or session_id)
        project_id = info.get("project_id")
        workspace = info.get("workspace")
        if self._config.mode == "off":
            return EffectiveAccess(session_id, root, "legacy", project_id, workspace, (), (), ())
        if not tokens and self._config.mode == "enforced":
            return EffectiveAccess(
                session_id, root, "enforced", project_id, workspace, (), (), tuple(warnings)
            )
        if not tokens:
            return EffectiveAccess(
                session_id, root, "legacy", project_id, workspace, (), (), tuple(warnings)
            )
        return EffectiveAccess(
            session_id,
            root,
            "bound",
            project_id,
            workspace,
            tuple(tokens),
            tuple(grants),
            tuple(warnings),
        )

    def _decision(self, allowed: bool, reason: str, rule: str, access: EffectiveAccess) -> AccessDecision:
        return AccessDecision(
            allowed,
            reason=reason,
            rule=rule,
            token_ids=access.token_ids,
            token_names=access.token_names,
        )

    def _enforced_tool(self, tool: str) -> bool:
        return any(fnmatch.fnmatchcase(tool, pattern) for pattern in self._config.enforced_allowlist)

    def check_tool(self, session_id: str, tool: str) -> AccessDecision:
        if tool in _ALWAYS_ALLOWED_TOOLS:
            return AccessDecision.allow(rule="always_allowed")
        access = self.effective(session_id)
        if tool == "read_text_file" and access.mode != "legacy":
            return self._decision(
                False,
                "旧内置 read_text_file 不适用于工作令牌会话，请改用 read 工具",
                "legacy_builtin",
                access,
            )
        if access.mode == "legacy":
            return self._decision(True, "未绑定令牌，沿用部署默认", "legacy", access)
        if access.mode == "enforced":
            if self._enforced_tool(tool):
                return self._decision(True, "命中 enforced_allowlist", "enforced_allowlist", access)
            return self._decision(False, "会话未绑定工作令牌", "no_token", access)
        for grants in access.grants:
            ok, rule = token_allows_tool(grants, tool)
            if ok:
                return self._decision(True, "令牌授权", f"tool:{rule}", access)
        return self._decision(False, f"没有令牌授权工具 {tool}", "tool", access)

    def filter_tools(self, session_id: str, specs: list[ToolSpec]) -> list[ToolSpec]:
        access = self.effective(session_id)
        if access.mode == "legacy":
            return list(specs)
        if access.mode == "enforced":
            return [
                spec
                for spec in specs
                if spec.name != "read_text_file"
                and (spec.name in _ALWAYS_ALLOWED_TOOLS or self._enforced_tool(spec.name))
            ]
        return [
            spec
            for spec in specs
            if spec.name != "read_text_file"
            and (
                spec.name in _ALWAYS_ALLOWED_TOOLS
                or any(token_allows_tool(g, spec.name)[0] for g in access.grants)
            )
        ]

    def requires_approval(self, session_id: str, tool: str) -> bool:
        if tool not in self._config.high_risk_tools:
            return False
        access = self.effective(session_id)
        return access.mode in ("bound", "enforced")

    def check_path(
        self,
        session_id: str,
        path: str | Path,
        mode: str,
        *,
        workspace: str | Path | None = None,
        project: str | Path | None = None,
    ) -> AccessDecision:
        access = self.effective(session_id)
        if access.mode == "legacy":
            return self._decision(True, "未绑定令牌", "legacy", access)
        ws = str(workspace or access.workspace or "")
        if access.mode == "enforced":
            # enforced 下没有令牌，但 enforced_allowlist 里仍可能有 read 等工具；
            # 它们只能碰工作区，额外目录/仓库/凭证一律没有。
            if not ws:
                return self._decision(False, "会话没有工作区", "workspace", access)
            try:
                resolved = Path(path).expanduser().resolve()
                root = Path(ws).resolve()
            except OSError:
                return self._decision(False, "路径无法解析", "path", access)
            if resolved == root or root in resolved.parents:
                return self._decision(True, "enforced 允许工作区", "enforced_workspace", access)
            return self._decision(False, "enforced 下只能访问工作区", "enforced_workspace", access)
        if not ws:
            return self._decision(False, "会话没有工作区", "workspace", access)
        proj = str(project or "")
        if not proj and access.project_id:
            info = self._store.project_info(str(access.project_id))
            proj = str(info.get("workspace") or "") if info else ""
        candidate = Path(path)
        if not candidate.is_absolute():
            candidate = Path(ws) / candidate
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            return self._decision(False, "路径无法解析", "path", access)
        if not access.workspace and not access.project_id:
            return self._decision(False, "会话没有工作区", "workspace", access)
        # 敏感文件硬拒绝：令牌不能把 .env/.ssh 暴露给模型。
        try:
            rel = resolved.relative_to(Path(ws).resolve())
            if is_sensitive_path(rel):
                return self._decision(False, "敏感文件默认拒绝", "sensitive", access)
        except ValueError:
            if is_sensitive_path(resolved):
                return self._decision(False, "敏感文件默认拒绝", "sensitive", access)
        write = mode == "write"
        if write and any(
            resolved == item or item in resolved.parents for item in self._readonly_roots()
        ):
            return self._decision(False, "该目录被部署方标记为只读", "readonly", access)
        for index, grants in enumerate(access.grants):
            ok, rule = token_path_rule(grants, resolved, workspace=ws, project=proj or None, write=write)
            if ok:
                return self._decision(True, "令牌授权", f"token[{index}]:{rule}", access)
        return self._decision(False, f"路径不在任何令牌授权范围内：{resolved}", "path", access)

    def path_guard(self, session_id: str, *, workspace: str | Path, project: str | Path | None = None):
        def check(path: Path, write: bool) -> None:
            decision = self.check_path(
                session_id, path, "write" if write else "read", workspace=workspace, project=project
            )
            if not decision.allowed:
                raise PermissionDenied(decision.reason)

        return check

    def fs_roots(
        self, session_id: str, *, workspace: str | Path, project: str | Path | None = None
    ) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
        access = self.effective(session_id)
        if access.mode != "bound":
            return (), ()
        ws = Path(workspace).expanduser().resolve()
        proj = Path(project).expanduser().resolve() if project else None
        if proj is None and access.project_id:
            info = self._store.project_info(str(access.project_id))
            if info and info.get("workspace"):
                proj = Path(str(info["workspace"])).expanduser().resolve()
        reads: list[Path] = []
        writes: list[Path] = []
        for grants in access.grants:
            for item in grants.fs:
                root = resolve_root(item, workspace=str(ws), project=str(proj) if proj else None)
                if root is None or root == ws:
                    continue
                if root not in reads:
                    reads.append(root)
                if item.mode == "rw" and root not in writes:
                    writes.append(root)
        return tuple(reads), tuple(writes)

    def check_repo(self, session_id: str, remote: str, action: str, branch: str = "") -> AccessDecision:
        access = self.effective(session_id)
        if access.mode == "legacy":
            return self._decision(True, "未绑定令牌", "legacy", access)
        if access.mode == "enforced":
            return self._decision(False, "会话未绑定工作令牌", "no_token", access)
        try:
            from authz_grants import normalize_remote

            normalized = normalize_remote(remote)
        except GrantError:
            return self._decision(False, f"无法识别的仓库地址：{remote}", "repo", access)
        for index, grants in enumerate(access.grants):
            ok, rule = token_allows_repo(grants, normalized, action, branch)
            if ok:
                return self._decision(True, "令牌授权", f"token[{index}]:{rule}", access)
        return self._decision(False, f"没有令牌授权 {action} {normalized}", "repo", access)

    def repo_credential(
        self, session_id: str, remote: str, action: str, branch: str = ""
    ) -> RepoCredential | None:
        access = self.effective(session_id)
        if access.mode != "bound":
            return None
        try:
            from authz_grants import normalize_remote

            normalized = normalize_remote(remote)
        except GrantError:
            return None
        for grants in access.grants:
            name = token_credential(grants, normalized, action, branch)
            if name:
                value = self.resolve_secret(session_id, name)
                if value:
                    return RepoCredential(name=name, value=value)
        return None

    def check_host(self, session_id: str, host: str) -> AccessDecision:
        access = self.effective(session_id)
        if access.mode == "legacy":
            return self._decision(True, "未绑定令牌", "legacy", access)
        if access.mode == "enforced":
            return self._decision(False, "会话未绑定工作令牌", "no_token", access)
        if getattr(self._agent(), "sandbox_network", True) is False:
            return self._decision(False, "部署已关闭出网", "global_network", access)
        for index, grants in enumerate(access.grants):
            ok, rule = token_allows_host(grants, host)
            if ok:
                return self._decision(True, "令牌授权", f"token[{index}]:{rule}", access)
        return self._decision(False, f"域名不在令牌网络白名单：{host}", "host", access)

    def check_secret(self, session_id: str, name: str) -> AccessDecision:
        access = self.effective(session_id)
        if access.mode == "legacy":
            return self._decision(True, "未绑定令牌", "legacy", access)
        if access.mode == "enforced":
            return self._decision(False, "会话未绑定工作令牌", "no_token", access)
        if not self.secret_allowed_name(name):
            return self._decision(False, "凭证未登记且不在部署白名单", "secret_ceiling", access)
        for index, grants in enumerate(access.grants):
            if token_allows_secret(grants, name):
                return self._decision(True, "令牌授权", f"token[{index}]:secret", access)
        return self._decision(False, f"没有令牌授权凭证 {name}", "secret", access)

    def check_skill(self, session_id: str, name: str) -> AccessDecision:
        access = self.effective(session_id)
        if access.mode == "legacy":
            return self._decision(True, "未绑定令牌", "legacy", access)
        if access.mode == "enforced":
            return self._decision(False, "会话未绑定工作令牌", "no_token", access)
        for index, grants in enumerate(access.grants):
            if token_allows_skill(grants, name):
                return self._decision(True, "令牌授权", f"token[{index}]:skill", access)
        return self._decision(False, f"没有令牌授权技能 {name}", "skill", access)

    def audit_decision(
        self,
        session_id: str,
        *,
        resource_type: str,
        resource: str,
        action: str,
        decision: AccessDecision,
        request_id: str = "",
        call_id: str = "",
    ) -> None:
        access = self.effective(session_id)
        self._store.audit(
            session_id=session_id,
            root_session_id=access.root_session_id,
            resource_type=resource_type,
            resource=resource,
            action=action,
            decision="allow" if decision.allowed else "deny",
            reason=decision.reason,
            rule=decision.rule,
            token_ids=decision.token_ids,
            request_id=request_id,
            call_id=call_id,
        )

    def resolve_secret(self, session_id: str, name: str) -> str | None:
        if not self.check_secret(session_id, name).allowed:
            return None
        try:
            return self._ctx.secrets.require(name)
        except Exception:  # noqa: BLE001 - 未配置/未声明都按「没有凭证」
            return None

    # ---------- 绑定视图 ----------

    def _bound_tokens(self, scope_type: str, scope_id: str) -> list[dict[str, Any]]:
        out = []
        for token_id in self._store.binding_ids(scope_type, scope_id):
            token = self._store.get(token_id)
            if token is not None:
                out.append(self._token_summary(token))
        return out

    def session_bindings(self, session_id: str) -> dict[str, Any]:
        info = self._store.session_info(session_id)
        if info is None or str(info["id"]) != session_id:
            raise NotFound(f"未知会话：{session_id}")
        direct = self._bound_tokens("session", session_id)
        inherited: list[dict[str, Any]] = []
        if info.get("project_id") and self._store.inherit_project(session_id):
            inherited = [
                {**token, "project_id": info["project_id"]}
                for token in self._bound_tokens("project", str(info["project_id"]))
            ]
        access = self.effective(session_id)
        effective = [self._token_summary(token) for token in access.tokens]
        return {
            "direct": direct,
            "inherited": inherited,
            "effective": effective,
            "inherit_project": self._store.inherit_project(session_id),
            "warnings": list(access.warnings),
        }

    def project_bindings(self, project_id: str) -> dict[str, Any]:
        if self._store.project_info(project_id) is None:
            raise NotFound(f"未知项目：{project_id}")
        direct = self._bound_tokens("project", project_id)
        return {"direct": direct, "effective": direct, "warnings": []}

    def access_payload(self, session_id: str) -> dict[str, Any]:
        access = self.effective(session_id)
        tokens = [self._token_summary(token) for token in access.tokens]
        tools: list[str] = []
        fs: list[dict[str, Any]] = []
        repos: list[dict[str, Any]] = []
        hosts: list[str] = []
        secrets: list[str] = []
        skills: list[str] = []
        network_mode = "none"
        for grants in access.grants:
            for pattern in grants.tools.allow:
                if pattern not in tools:
                    tools.append(pattern)
            for item in grants.fs:
                fs.append(item.model_dump(mode="json"))
            for item in grants.repos:
                repos.append(item.model_dump(mode="json"))
            for host in grants.network.hosts:
                if host not in hosts:
                    hosts.append(host)
            if grants.network.mode == "any":
                network_mode = "any"
            elif grants.network.mode == "allowlist" and network_mode == "none":
                network_mode = "allowlist"
            for name in grants.secrets:
                if name not in secrets:
                    secrets.append(name)
            for repo in grants.repos:
                if repo.credential_secret and repo.credential_secret not in secrets:
                    secrets.append(repo.credential_secret)
            for name in grants.skills:
                if name not in skills:
                    skills.append(name)
        return {
            "mode": access.mode,
            "session_id": access.session_id,
            "root_session_id": access.root_session_id,
            "tokens": tokens,
            "effective": {
                "tools": tools,
                "fs": fs,
                "repos": repos,
                "network": {"mode": network_mode, "hosts": hosts},
                "secrets": secrets,
                "skills": skills,
            },
            "warnings": list(access.warnings),
        }


class Plugin(PluginBase):
    config_model = Config

    def __init__(self) -> None:
        self._ctx: Any = None
        self._conn: Any = None
        self._service: WorkTokenService | None = None

    async def setup(self, ctx: Any) -> None:
        self._ctx = ctx
        api_cfg: dict[str, Any] = {}
        try:
            api_cfg = ctx.runtime.config.plugin_config("api.v1")
        except Exception:  # noqa: BLE001
            api_cfg = {}
        db_name = ctx.config.db_name or str(api_cfg.get("db_name") or "api_v1.db")
        conn = ctx.storage.sqlite(name=db_name)
        try:
            migrate(conn, ctx.plugin_id, Path(__file__).parent / "migrations")
        except Exception:
            conn.close()
            raise
        self._conn = conn
        store = WorkTokenStore(conn)
        # 会话/项目可能先于本插件被删除：启动时做一次悬空绑定对账。
        with contextlib.suppress(Exception):
            store.purge_dangling(
                session_ids=store.all_session_ids(), project_ids=store.all_project_ids()
            )
        with contextlib.suppress(Exception):
            store.prune_audit(keep_days=ctx.config.audit_retention_days)
        self._service = WorkTokenService(store, ctx.config, ctx)
        ctx.capabilities.provide(ACCESS_CONTROL_CAPABILITY, self._service, priority=10)
        router = self._build_router(self._service, ctx.config)
        ctx.runtime.mount_endpoint(ctx.plugin_id, PREFIX, router)

    def _require_write(self, request: Request) -> None:
        assert self._ctx is not None
        _require_local_origin(request, admin_env=self._ctx.config.admin_token_env)

    def _build_router(self, service: WorkTokenService, config: Config) -> APIRouter:
        # 复用 api.v1 的统一错误体；否则 PermissionDenied/InvalidRequest 会以
        # 未处理异常的形式穿过 ASGI，客户端拿不到 {error:{...}}。
        from portico_api_v1 import UniformErrorRoute

        router = APIRouter(route_class=UniformErrorRoute)

        @router.get("/work-tokens", summary="工作令牌列表")
        async def list_tokens(request: Request) -> dict[str, Any]:
            del request
            return {"items": service.list_tokens()}

        @router.get("/work-tokens/options", summary="工作令牌编辑器选项")
        async def token_options(request: Request) -> dict[str, Any]:
            del request
            return {
                "grantable_roots": service.grantable_roots(),
                "grantable_secrets": service.grantable_secrets(),
                "allowed_repo_hosts": service.allowed_repo_hosts(),
                "high_risk_tools": list(config.high_risk_tools),
                "mode": config.mode,
                # 界面据此渲染「工具」分组与「凭证」下拉，不再前端硬编码。
                "tools": service.registered_tools(),
                "credentials": service.credential_options(),
                # 目录选择器：可写建议 + 显示名，避免用户猜 ro/rw。
                "roots": service.root_options(),
            }

        @router.get("/work-credentials", summary="可被令牌引用的凭证登记表")
        async def list_credentials(request: Request) -> dict[str, Any]:
            del request
            return {"items": service.list_credentials()}

        @router.post("/work-credentials", status_code=201, summary="登记一把已写入的凭证")
        async def register_credential(
            request: Request, body: CredentialIn
        ) -> dict[str, Any]:
            self._require_write(request)
            return service.register_credential(
                name=body.name,
                platform=body.platform,
                kind=body.kind,
                label=body.label,
            )

        @router.delete("/work-credentials/{name}", status_code=204, summary="解除凭证登记")
        async def delete_credential(
            request: Request,
            name: str,
            delete_secret: bool = Query(default=False, description="是否同时删掉 secrets.yaml 里的值"),
        ) -> None:
            self._require_write(request)
            service.delete_credential(name, delete_secret=delete_secret)

        @router.post("/work-credentials/{name}/verify", summary="只读探测凭证")
        async def verify_credential_endpoint(
            request: Request, name: str, body: CredentialVerifyIn | None = None
        ) -> dict[str, Any]:
            self._require_write(request)
            return await service.verify_credential(name, body.remote if body else None)

        @router.post("/work-tokens", status_code=201, summary="新建工作令牌")
        async def create_token(request: Request, body: TokenCreate) -> dict[str, Any]:
            self._require_write(request)
            return service.get_token(service.create_token(body)["id"])

        @router.get("/work-tokens/{token_id}", summary="工作令牌详情")
        async def get_token(request: Request, token_id: str) -> dict[str, Any]:
            del request
            return service.get_token(token_id)

        @router.put("/work-tokens/{token_id}", summary="更新工作令牌")
        async def update_token(
            request: Request, token_id: str, body: TokenUpdate
        ) -> dict[str, Any]:
            self._require_write(request)
            service.update_token(token_id, body)
            return service.get_token(token_id)

        @router.post("/work-tokens/{token_id}/disable", summary="禁用工作令牌")
        async def disable_token(request: Request, token_id: str) -> dict[str, Any]:
            self._require_write(request)
            return service.set_enabled(token_id, False)

        @router.post("/work-tokens/{token_id}/enable", summary="启用工作令牌")
        async def enable_token(request: Request, token_id: str) -> dict[str, Any]:
            self._require_write(request)
            return service.set_enabled(token_id, True)

        @router.post("/work-tokens/{token_id}/duplicate", summary="复制工作令牌")
        async def duplicate_token(request: Request, token_id: str) -> dict[str, Any]:
            self._require_write(request)
            return service.duplicate_token(token_id)

        @router.delete("/work-tokens/{token_id}", status_code=204, summary="物理删除工作令牌")
        async def delete_token(
            request: Request,
            token_id: str,
            confirm: str = Query(default="", description="必须等于 token_id"),
        ) -> None:
            self._require_write(request)
            service.delete_token(token_id, confirm=confirm)

        @router.get("/sessions/{session_id}/work-tokens", summary="会话工作令牌绑定")
        async def session_tokens(request: Request, session_id: str) -> dict[str, Any]:
            del request
            return service.session_bindings(session_id)

        @router.put("/sessions/{session_id}/work-tokens", summary="更新会话工作令牌绑定")
        async def bind_session(
            request: Request, session_id: str, body: BindIn
        ) -> dict[str, Any]:
            self._require_write(request)
            return service.bind_session(session_id, body.token_ids, body.inherit_project)

        @router.get("/projects/{project_id}/work-tokens", summary="项目工作令牌绑定")
        async def project_tokens(request: Request, project_id: str) -> dict[str, Any]:
            del request
            return service.project_bindings(project_id)

        @router.put("/projects/{project_id}/work-tokens", summary="更新项目工作令牌绑定")
        async def bind_project(
            request: Request, project_id: str, body: BindIn
        ) -> dict[str, Any]:
            self._require_write(request)
            return service.bind_project(project_id, body.token_ids)

        @router.get("/sessions/{session_id}/access", summary="会话生效权限")
        async def session_access(request: Request, session_id: str) -> dict[str, Any]:
            del request
            if not service.session_exists(session_id):
                raise NotFound(f"未知会话：{session_id}")
            return service.access_payload(session_id)

        @router.post("/sessions/{session_id}/access/check", summary="预检一次授权")
        async def check_access(
            request: Request, session_id: str, body: AccessCheckIn
        ) -> dict[str, Any]:
            del request
            if not service.session_exists(session_id):
                raise NotFound(f"未知会话：{session_id}")
            if body.resource_type == "tool":
                decision = service.check_tool(session_id, body.resource)
            elif body.resource_type == "path":
                decision = service.check_path(session_id, body.resource, body.action)
            elif body.resource_type == "repo":
                decision = service.check_repo(
                    session_id, body.resource, body.action, body.branch
                )
            elif body.resource_type == "host":
                decision = service.check_host(session_id, body.resource)
            elif body.resource_type == "secret":
                decision = service.check_secret(session_id, body.resource)
            else:
                decision = service.check_skill(session_id, body.resource)
            return decision.as_meta()

        @router.get("/authz/audit", summary="授权审计")
        async def audit(
            request: Request,
            session_id: str | None = None,
            decision: str | None = None,
            limit: int = Query(default=100, ge=1, le=500),
        ) -> dict[str, Any]:
            del request
            if self._service is None:  # pragma: no cover
                return {"items": []}
            return {
                "items": service._store.list_audit(  # noqa: SLF001 - 同插件内部
                    session_id=session_id, decision=decision, limit=limit
                )
            }

        return router

    async def teardown(self) -> None:
        self._service = None
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None


__all__ = ["Config", "EffectiveAccess", "Plugin", "WorkTokenService", "new_token_id", "utcnow_iso"]
