"""skills：SKILL.md 技能系统（ADE M5）。

格式与发现规则照设计 §3.4（兼容 DSH / ui-skills 生态）：

- 单层 ``<name>/SKILL.md``，不递归；YAML frontmatter 里 ``name`` 必须 kebab-case、
  ``description`` ≤1024 字，可选 ``license``；正文是不可信指令，只按需加载。
- 发现优先级：``<worktree>/.ade/skills`` → ``~/.ade/skills`` → 配置的
  ``agent.skills_dirs`` → 插件自带 ``bundled/skills``；同名以先出现者为准。
- 系统提示词只注入目录（``name: description``，≤4096 字）；正文由 ``skill`` 工具
  按需加载（≤32 KiB，超长保留首尾）。

启停状态存插件自己的 SQLite（默认启用，只记覆盖），因为设置页要能持久化而
配置写入器目前只管三个 YAML。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict

from portico.kernel.storage import migrate
from portico.kernel.tooling import SKILLS_CAPABILITY, TOOL_PROVIDER_CAPABILITY, ToolResult, ToolSpec
from portico.sdk import CanonicalRequest, PluginBase, hook

LOGGER = logging.getLogger("portico.plugin.skills")

PLUGIN_ID = "skills.ade"

#: kebab-case：小写字母/数字，用 - 分隔。
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DESCRIPTION_MAX_CHARS = 1024
CATALOG_MAX_CHARS = 4096
BODY_MAX_CHARS = 32_768


class Config(BaseModel):
    """插件配置（`plugins.skills.config`）。"""

    model_config = ConfigDict(extra="forbid")

    db_name: str = "skills.db"
    #: 用户级技能目录（默认 ~/.ade/skills）。
    user_dir: str = "~/.ade/skills"
    #: 自带技能目录；留空取插件目录下的 bundled/skills。
    bundled_dir: str = ""
    catalog_max_chars: int = CATALOG_MAX_CHARS
    body_max_chars: int = BODY_MAX_CHARS


@dataclass
class Skill:
    name: str
    description: str
    source: str  # workspace / user / config / bundled
    path: Path
    enabled: bool = True
    license: str = ""
    body: str = field(default="", repr=False)


class SkillError(ValueError):
    """技能加载失败；消息回灌给模型或界面。"""


def parse_skill(path: Path, *, source: str) -> Skill | None:
    """解析一个 SKILL.md；frontmatter 非法或必填缺失时返回 None（调用方记日志）。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    front: dict[str, Any] = {}
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            try:
                loaded = yaml.safe_load(parts[1]) or {}
            except yaml.YAMLError:
                return None
            if isinstance(loaded, dict):
                front = loaded
            body = parts[2]
    raw_name = front.get("name")
    description = str(front.get("description") or "").strip()
    if not isinstance(raw_name, str) or not _NAME_RE.match(raw_name):
        return None
    if raw_name != path.parent.name:
        return None
    name = raw_name
    if not description or len(description) > DESCRIPTION_MAX_CHARS:
        return None
    return Skill(
        name=name,
        description=description,
        source=source,
        path=path,
        license=str(front.get("license") or ""),
        body=body.strip(),
    )


def truncate_body(body: str, max_chars: int) -> str:
    """正文超长保留首尾（中间放截断标记），保证模型既看到开头也看到结尾。"""
    if len(body) <= max_chars:
        return body
    head = int(max_chars * 0.75)
    tail = max_chars - head
    return f"{body[:head]}\n…[技能正文已截断，共 {len(body)} 字符]…\n{body[-tail:]}"


class SkillStore:
    """启停覆盖。同步方法，调用点不得在事务中 await。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def overrides(self) -> dict[str, bool]:
        rows = self._conn.execute("SELECT name, enabled FROM skill_settings").fetchall()
        return {row["name"]: bool(row["enabled"]) for row in rows}

    def set_enabled(self, name: str, enabled: bool) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO skill_settings (name, enabled, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(name) DO UPDATE SET enabled = excluded.enabled,"
                " updated_at = excluded.updated_at",
                (name, 1 if enabled else 0, datetime.now(UTC).isoformat()),
            )


class SkillService:
    """技能的发现、目录注入与按需加载；同时是 `skill` 工具的提供者。"""

    plugin_id = PLUGIN_ID

    def __init__(
        self,
        config: Config,
        store: SkillStore,
        *,
        bundled_dir: Path,
        extra_dirs: list[Path] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._cfg = config
        self._store = store
        self._bundled = bundled_dir
        self._extra = list(extra_dirs or [])
        self._logger = logger or LOGGER

    # ---------- 发现 ----------

    def _roots(self, workspace: str | None) -> list[tuple[str, Path]]:
        roots: list[tuple[str, Path]] = []
        if workspace:
            roots.append(("workspace", Path(workspace) / ".ade" / "skills"))
        roots.append(("user", Path(self._cfg.user_dir).expanduser()))
        roots.extend(("config", path) for path in self._extra)
        roots.append(("bundled", self._bundled))
        return roots

    def discover(self, workspace: str | None) -> list[Skill]:
        """按优先级发现技能；同名只取第一个（工作区覆盖用户覆盖自带）。"""
        overrides = self._store.overrides()
        by_name: dict[str, Skill] = {}
        for source, root in self._roots(workspace):
            if not root.is_dir():
                continue
            for entry in sorted(root.iterdir()):
                skill_md = entry / "SKILL.md"
                if not entry.is_dir() or not skill_md.is_file():
                    continue
                skill = parse_skill(skill_md, source=source)
                if skill is None:
                    self._logger.warning("跳过无法解析的技能：%s", skill_md)
                    continue
                if skill.name in by_name:
                    continue
                skill.enabled = overrides.get(skill.name, True)
                by_name[skill.name] = skill
        return [by_name[name] for name in sorted(by_name)]

    # ---------- 目录 / 加载 / 启停 ----------

    def list(self, workspace: str | None = None) -> list[dict[str, Any]]:
        return [
            {
                "name": skill.name,
                "description": skill.description,
                "source": skill.source,
                "path": str(skill.path),
                "enabled": skill.enabled,
                "license": skill.license,
            }
            for skill in self.discover(workspace)
        ]

    def catalog(self, workspace: str | None = None) -> str:
        """系统提示词里的技能目录：只给名字与一句描述，超长截断。"""
        lines = []
        for skill in self.discover(workspace):
            if not skill.enabled:
                continue
            lines.append(f"- {skill.name}: {skill.description}")
        if not lines:
            return ""
        text = "\n".join(lines)
        limit = max(1, self._cfg.catalog_max_chars)
        if len(text) > limit:
            text = text[:limit] + "\n…（技能目录已截断，用 skill 工具按名加载）"
        return text

    def load(self, name: str, workspace: str | None = None) -> Skill:
        """按名加载正文；未知或已停用都明确报错。"""
        if not _NAME_RE.match(name):
            raise SkillError(f"技能名非法：{name}")
        for skill in self.discover(workspace):
            if skill.name != name:
                continue
            if not skill.enabled:
                raise SkillError(f"技能 {name} 已被停用。")
            skill.body = truncate_body(skill.body, max(1024, self._cfg.body_max_chars))
            return skill
        raise SkillError(f"未知技能：{name}（用目录里的名字，或先检查技能是否已安装）")

    def set_enabled(self, name: str, enabled: bool, workspace: str | None = None) -> dict[str, Any]:
        if not _NAME_RE.match(name):
            raise SkillError(f"技能名非法：{name}")
        if not any(skill.name == name for skill in self.discover(workspace)):
            raise SkillError(f"未知技能：{name}")
        self._store.set_enabled(name, enabled)
        return {"name": name, "enabled": enabled}

    # ---------- tool_provider：skill 工具 ----------

    def tools(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                name="skill",
                description=(
                    "按名字加载一个技能的完整正文（SKILL.md）。系统提示词里只列了技能目录；"
                    "需要具体步骤/规范时再调用它。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "技能名（目录里的 kebab-case 名）",
                        }
                    },
                    "required": ["name"],
                    "additionalProperties": False,
                },
                requires_approval=False,
                timeout_s=10.0,
                provider=PLUGIN_ID,
            )
        ]

    async def execute(self, name: str, arguments: dict[str, Any], *, context: Any = None) -> Any:
        if name != "skill":
            raise KeyError(f"未知工具：{name}")
        workspace = (context or {}).get("workspace")
        skill_name = str(arguments.get("name") or "").strip()
        try:
            skill = self.load(skill_name, str(workspace) if workspace else None)
        except SkillError as exc:
            raise ValueError(f"[skill_error] {exc}") from exc
        body = f"# 技能 {skill.name}\n\n来源：{skill.source} · {skill.path}\n\n{skill.body}"
        return ToolResult(
            value=body,
            meta={
                "name": skill.name,
                "source": skill.source,
                "path": str(skill.path),
                "chars": len(body),
            },
        )


class Plugin(PluginBase):
    """skills 插件：技能目录注入 + `skill` 工具 + 技能设置面。"""

    config_model = Config

    def __init__(self) -> None:
        self._ctx: Any = None
        self._conn: sqlite3.Connection | None = None
        self._service: SkillService | None = None

    async def setup(self, ctx: Any) -> None:
        self._ctx = ctx
        bundled = (
            Path(ctx.config.bundled_dir).expanduser()
            if ctx.config.bundled_dir
            else (Path(__file__).parent / "bundled" / "skills")
        )
        agent = getattr(ctx.runtime.config, "agent", None)
        extra = [Path(p).expanduser() for p in getattr(agent, "skills_dirs", []) or []]
        conn = ctx.storage.sqlite(name=ctx.config.db_name)
        try:
            migrate(conn, ctx.plugin_id, Path(__file__).parent / "migrations")
        except Exception:
            conn.close()
            raise
        self._conn = conn
        self._service = SkillService(
            ctx.config,
            SkillStore(conn),
            bundled_dir=bundled,
            extra_dirs=extra,
            logger=ctx.logger,
        )
        ctx.capabilities.provide(SKILLS_CAPABILITY, self._service, priority=10)
        ctx.capabilities.provide(TOOL_PROVIDER_CAPABILITY, self._service, priority=30)

    @hook("on_llm_pre")
    async def inject_catalog(self, req: CanonicalRequest) -> CanonicalRequest | None:
        """把技能目录作为系统块注入；工作区没有 .ade/skills 时也注入自带技能。"""
        service = self._service
        if service is None:
            return None
        workspace = req.metadata.get("workspace")
        try:
            catalog = service.catalog(str(workspace) if workspace else None)
        except Exception as exc:  # noqa: BLE001 - 技能目录问题不能弄坏整轮
            LOGGER.warning("技能目录注入失败：%s", exc)
            return None
        if not catalog:
            return None
        text = "以下技能可用（按需用 skill 工具加载正文，不要凭空假设内容）：\n" + catalog
        return req.with_system_block("skills", text, order=50, source="portico.skills")

    async def teardown(self) -> None:
        self._service = None
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None


__all__ = [
    "CATALOG_MAX_CHARS",
    "DESCRIPTION_MAX_CHARS",
    "SKILLS_CAPABILITY",
    "Config",
    "Plugin",
    "Skill",
    "SkillError",
    "SkillService",
    "SkillStore",
    "parse_skill",
    "truncate_body",
]
