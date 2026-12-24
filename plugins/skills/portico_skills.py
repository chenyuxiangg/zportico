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

import io
import logging
import re
import shutil
import sqlite3
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict

from portico.kernel.access import ACCESS_CONTROL_CAPABILITY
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


#: 上传技能的限额：单个 zip / SKILL.md 的字节数与解压后的总字节数。
UPLOAD_MAX_BYTES = 5 * 1024 * 1024
UNPACKED_MAX_BYTES = 20 * 1024 * 1024
#: 一个技能目录里最多多少个文件（技能是文档，不该有大包）。
MAX_FILES_PER_SKILL = 200
#: 一个 zip 里最多多少条目（多技能包也够用；再多是 zip 炸弹的前兆）。
MAX_ZIP_ENTRIES = 2000


def _zip_members(archive: zipfile.ZipFile) -> list[tuple[zipfile.ZipInfo, tuple[str, ...]]]:
    """把 zip 成员名规整成安全的分段路径；危险条目直接抛弃。

    拒绝：绝对路径、`..`、反斜杠、盘符、符号链接之外的怪名。zip slip 是这类
    「上传后解压」功能的经典坑，所以先在内存里算好目标相对路径再落盘。
    """
    out: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
    for info in archive.infolist():
        if info.is_dir():
            continue
        raw = info.filename.replace("\\", "/")
        if raw.startswith("/") or ":" in raw.split("/")[0]:
            continue
        parts = tuple(part for part in raw.split("/") if part not in ("", "."))
        if not parts or any(part == ".." for part in parts):
            continue
        out.append((info, parts))
    return out


def _frontmatter_name(blob: bytes) -> str:
    """从 SKILL.md 的 frontmatter 里取 `name`（单文件上传时用来定目录名）。"""
    try:
        text = blob.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    if not text.startswith("---"):
        return ""
    parts = text.split("---", 2)
    if len(parts) < 3:
        return ""
    try:
        loaded = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        return ""
    if not isinstance(loaded, dict):
        return ""
    raw = loaded.get("name")
    return raw.strip() if isinstance(raw, str) else ""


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

    def forget(self, name: str) -> None:
        """技能被删除后清掉它的启停覆盖，免得同名技能重新上传时带着旧状态。"""
        with self._conn:
            self._conn.execute("DELETE FROM skill_settings WHERE name = ?", (name,))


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
        access: Any = None,
    ) -> None:
        self._cfg = config
        self._store = store
        self._bundled = bundled_dir
        self._extra = list(extra_dirs or [])
        self._logger = logger or LOGGER
        self._access = access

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
                # 只有上传到用户目录的才能删/换；工作区与自带技能是只读资产。
                "removable": skill.source == "user",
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

    # ---------- 安装 / 删除（设置页上传） ----------

    @property
    def user_dir(self) -> Path:
        """用户级技能目录：上传落在这里（`agent.skills_dirs` 之外，重启后仍在）。"""
        return Path(self._cfg.user_dir).expanduser()

    def install(self, filename: str, data: bytes, *, overwrite: bool = False) -> dict[str, Any]:
        """安装一个技能：接受 `<name>.zip` 或单个 `SKILL.md`。

        zip 里可以有 `<name>/SKILL.md` 前缀（打包整个目录），也可以让 SKILL.md
        位于根——两种都按「SKILL.md 所在层级」切开，一个 zip 装多个技能也行。
        解析失败则整批不落盘：先写临时目录、校验通过再换名，避免留下半个技能。
        """
        if not data:
            raise SkillError("上传内容为空")
        if len(data) > UPLOAD_MAX_BYTES:
            raise SkillError(f"上传内容超过 {UPLOAD_MAX_BYTES // 1024 // 1024} MB 上限")
        staging_name = f".upload-{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}"
        staging = self.user_dir / staging_name
        staging.mkdir(parents=True, exist_ok=True)
        try:
            if filename.lower().endswith(".zip"):
                installed = self._unpack_zip(data, staging)
            else:
                installed = self._install_single(filename, data, staging)
            if not installed:
                raise SkillError("没有找到合法的技能：需要一个带 name/description 的 SKILL.md")
            return self._promote(staging, installed, overwrite=overwrite)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _unpack_zip(self, data: bytes, staging: Path) -> list[str]:
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile as exc:
            raise SkillError(f"不是合法的 zip：{exc}") from exc
        with archive:
            members = _zip_members(archive)
            if len(members) > MAX_ZIP_ENTRIES:
                raise SkillError(f"zip 条目超过 {MAX_ZIP_ENTRIES} 个")
            total = 0
            written: dict[tuple[str, ...], bytes] = {}
            for info, parts in members:
                blob = archive.read(info)
                total += len(blob)
                if total > UNPACKED_MAX_BYTES:
                    raise SkillError(
                        f"解压后超过 {UNPACKED_MAX_BYTES // 1024 // 1024} MB 上限（zip 炸弹？）"
                    )
                written[parts] = blob
            return self._write_skills(written, staging)

    def _install_single(self, filename: str, data: bytes, staging: Path) -> list[str]:
        name = PurePosixPath(filename.replace("\\", "/")).name
        if name.lower() != "skill.md":
            raise SkillError("只接受 .zip 或 SKILL.md；其它文件请打包成 zip")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SkillError("SKILL.md 必须是 UTF-8 文本") from exc
        return self._write_skills({("SKILL.md",): text.encode("utf-8")}, staging)

    def _write_skills(self, files: dict[tuple[str, ...], bytes], staging: Path) -> list[str]:
        """把上传内容铺进 staging，按 SKILL.md 所在层级切出每个技能。

        允许两种包结构：`<name>/SKILL.md`（打包整个目录）与根目录 `SKILL.md`
        （单文件上传）——后者的技能名取 frontmatter 里的 `name`，再套一层目录。
        """
        roots: dict[tuple[str, ...], str] = {}
        for parts, blob in files.items():
            if parts[-1].lower() != "skill.md":
                continue
            folder = parts[:-1]
            if folder:
                name = folder[-1]
            else:
                name = _frontmatter_name(blob)
            if not _NAME_RE.match(name):
                raise SkillError(
                    f"技能名 {name or '(空)'} 非法：目录名或 frontmatter 的 name 必须 kebab-case"
                )
            roots[folder] = name
        if not roots:
            raise SkillError("没有找到任何 SKILL.md")

        placed: dict[str, int] = {}
        for parts, blob in files.items():
            # 归属最深的那个技能根（多技能包里按路径前缀切分）。
            owner = max(
                (root for root in roots if parts[: len(root)] == root),
                key=len,
                default=None,
            )
            if owner is None:
                continue
            name = roots[owner]
            relative = parts[len(owner) :]
            target = staging.joinpath(name, *relative)
            resolved = target.resolve()
            if resolved != staging.resolve() and staging.resolve() not in resolved.parents:
                raise SkillError("上传内容里含有越界路径")
            placed[name] = placed.get(name, 0) + 1
            if placed[name] > MAX_FILES_PER_SKILL:
                raise SkillError(f"单个技能文件数超过 {MAX_FILES_PER_SKILL}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(blob)
        valid: list[str] = []
        for name in sorted(set(roots.values())):
            parsed = parse_skill(staging / name / "SKILL.md", source="user")
            if parsed is None:
                raise SkillError(
                    f"技能 {name} 的 SKILL.md 不合法：frontmatter 的 name 必须与目录同名、"
                    "description 必填且 ≤1024 字"
                )
            valid.append(name)
        return valid

    def _promote(self, staging: Path, names: list[str], *, overwrite: bool) -> dict[str, Any]:
        """把 staging 里校验过的技能搬到用户目录；冲突时整批回滚。"""
        self.user_dir.mkdir(parents=True, exist_ok=True)
        conflicts = [name for name in names if (self.user_dir / name).exists()]
        if conflicts and not overwrite:
            raise SkillError(
                "已存在同名技能：" + "、".join(conflicts) + "（勾选「覆盖」后重试）"
            )
        moved: list[Path] = []
        backups: list[tuple[Path, Path]] = []
        replaced: list[str] = []
        try:
            for name in names:
                target = self.user_dir / name
                if target.exists():
                    backup = self.user_dir / f".backup-{name}"
                    shutil.rmtree(backup, ignore_errors=True)
                    target.rename(backup)
                    backups.append((target, backup))
                    replaced.append(name)
                shutil.move(str(staging / name), str(target))
                moved.append(target)
        except Exception:
            for target in moved:
                shutil.rmtree(target, ignore_errors=True)
            for target, backup in backups:
                if backup.exists():
                    backup.rename(target)
            raise
        for _target, backup in backups:
            shutil.rmtree(backup, ignore_errors=True)
        return {
            "installed": names,
            "replaced": replaced,
            "dir": str(self.user_dir),
        }

    def delete(self, name: str, workspace: str | None = None) -> dict[str, Any]:
        """删除一个用户目录里的技能；工作区/自带技能只读，拒绝。"""
        if not _NAME_RE.match(name):
            raise SkillError(f"技能名非法：{name}")
        target = self.user_dir / name
        source = next((s.source for s in self.discover(workspace) if s.name == name), None)
        if source is None:
            raise SkillError(f"未知技能：{name}")
        if source != "user" or not target.is_dir():
            raise SkillError(f"技能 {name} 来自 {source}，只能删除上传到 ~/.ade/skills 的技能")
        shutil.rmtree(target)
        self._store.forget(name)
        return {"name": name, "deleted": True}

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
        getter = self._access
        if getter is not None:
            try:
                service = getter()
                if service is not None:
                    decision = service.check_skill(
                        str((context or {}).get("session_id") or ""), skill_name
                    )
                    if not decision.allowed:
                        raise ValueError(f"[permission_denied] {decision.reason}")
            except ValueError:
                raise
            except Exception as exc:  # noqa: BLE001 - 授权失败 fail-closed
                raise ValueError(f"[permission_denied] 授权服务不可用：{exc}") from exc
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
            access=lambda: ctx.capabilities.get(ACCESS_CONTROL_CAPABILITY),
        )
        ctx.capabilities.provide(SKILLS_CAPABILITY, self._service, priority=10)
        ctx.capabilities.provide(TOOL_PROVIDER_CAPABILITY, self._service, priority=30)

    @hook("on_llm_pre")
    async def inject_catalog(self, req: CanonicalRequest) -> CanonicalRequest | None:
        """把技能目录作为系统块注入；工作区没有 .ade/skills 时也注入自带技能。

        这一轮的工具集里没有 `skill` 就不注入：目录块的正文写着「按需用 skill 工具
        加载正文」，工具不在时它就是在教模型调一个不存在的工具（工作令牌把 skill
        排除掉时线上真实发生过）。判据用 `req.tools` 而不是再查一次访问控制——与
        请求同源，不会出现「提示词按授权算、请求按另一份算」。
        """
        service = self._service
        if service is None:
            return None
        if not any(getattr(tool, "name", "") == "skill" for tool in req.tools):
            return None
        workspace = req.metadata.get("workspace")
        try:
            catalog = service.catalog(str(workspace) if workspace else None)
        except Exception as exc:  # noqa: BLE001 - 技能目录问题不能弄坏整轮
            LOGGER.warning("技能目录注入失败：%s", exc)
            return None
        if not catalog:
            return None
        text = (
            "以下技能可用。用户点名技能，或任务明显匹配一个/多个技能时，先用 skill 工具"
            "加载全部相关技能的正文，再行动；目录只是摘要，不要按摘要直接行动，也不要凭空"
            "假设内容：\n"
            + catalog
        )
        return req.with_system_block(
            "skills", text, order=50, source="portico.skills", advertises=["skill"]
        )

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
