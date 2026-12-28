"""项目共享环境清单：`<repo>/.portico/env.toml` 的解析、校验与指纹。

清单是**数据不是代码**：适配器（adapters.py）负责在缺省情况下生成等价内容，
这里只负责把项目写下来的东西读成结构、挡住越界写法（绝对路径 / URL / `..`）。

设计约定见 `docs/shared-env.md`：

- 工具链只能写「名字 + 版本」，由宿主解析；清单里不允许出现路径或 URL；
- 软链的 `target` 相对 worktree、`source` 相对环境区，两段都不得越界；
- 步骤的 `run` / `smoke` 是 shell 片段，占位符在 attach/build 时展开。
"""

from __future__ import annotations

import hashlib
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MANIFEST_REL = ".portico/env.toml"

#: 清单里允许出现的占位符（展开时缺失的占位符保持原样，交给人看出错）。
PLACEHOLDERS: tuple[str, ...] = ("env", "repo", "worktree", "gen", "python", "node", "cmake")


class EnvError(RuntimeError):
    """环境区的可预期错误：清单非法、工具链缺失、步骤失败。"""


@dataclass(frozen=True)
class LinkSpec:
    """一条「worktree 内路径 → 环境区内路径」的软链。"""

    target: str
    source: str
    optional: bool = True


@dataclass(frozen=True)
class StepSpec:
    """一次准备步骤：在环境区里跑命令，产物落代际目录。"""

    name: str
    run: str
    cwd: str = "{worktree}"
    fingerprint: tuple[str, ...] = ()
    smoke: str = ""
    timeout_s: float = 900.0
    network: bool | None = None


@dataclass(frozen=True)
class Manifest:
    """一份合并后的清单（项目文件 + 缺省值）。"""

    toolchains: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    path_prepend: tuple[str, ...] = ()
    links: tuple[LinkSpec, ...] = ()
    steps: tuple[StepSpec, ...] = ()
    origin: str = "default"

    def with_toolchains(self, extra: dict[str, str]) -> Manifest:
        merged = {**extra, **{k: v for k, v in self.toolchains.items() if v}}
        return Manifest(
            toolchains=merged,
            env=self.env,
            path_prepend=self.path_prepend,
            links=self.links,
            steps=self.steps,
            origin=self.origin,
        )


EMPTY = Manifest()


def manifest_path(repo: Path) -> Path:
    return Path(repo) / MANIFEST_REL


def _fail(text: str) -> None:
    raise EnvError(text)


def _safe_rel(text: Any, *, what: str, allow_glob: bool = False) -> str:
    raw = str(text or "").strip()
    if not raw:
        _fail(f"{what} 不能为空")
    if "://" in raw:
        _fail(f"{what} 不接受 URL：{raw}")
    path = Path(raw)
    if path.is_absolute():
        _fail(f"{what} 必须是相对路径：{raw}")
    if ".." in path.parts:
        _fail(f"{what} 不允许包含 `..`：{raw}")
    if not allow_glob and any(ch in raw for ch in "*?["):
        _fail(f"{what} 不接受通配符：{raw}")
    return raw


def _toolchain_value(name: str, raw: Any) -> str:
    """工具链只允许「版本 / 名字」：宿主负责解析到真实路径。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if "/" in text or "\\" in text or "://" in text or text.startswith("."):
        _fail(f"toolchain.{name} 只能写版本或名字（由宿主解析），不能写路径 / URL：{text}")
    return text


def _parse_step(raw: Any, index: int) -> StepSpec:
    if not isinstance(raw, dict):
        _fail(f"[[step]] 第 {index + 1} 项必须是表")
    name = str(raw.get("name") or "").strip()
    if not name:
        _fail(f"[[step]] 第 {index + 1} 项缺 name")
    if not all(ch.isalnum() or ch in "._:-" for ch in name):
        _fail(f"step.name 只允许字母数字与 . _ : -：{name}")
    run = str(raw.get("run") or "").strip()
    if not run:
        _fail(f"step {name} 缺 run")
    fingerprint = raw.get("fingerprint") or []
    if not isinstance(fingerprint, list):
        _fail(f"step {name} 的 fingerprint 必须是列表")
    prints = tuple(
        _safe_rel(item, what=f"step {name} 的 fingerprint", allow_glob=True) for item in fingerprint
    )
    timeout = float(raw.get("timeout_s") or 900.0)
    if timeout <= 0 or timeout > 24 * 3600:
        _fail(f"step {name} 的 timeout_s 不合理：{timeout}")
    network = raw.get("network")
    if network is not None and not isinstance(network, bool):
        _fail(f"step {name} 的 network 必须是布尔")
    cwd = str(raw.get("cwd") or "{worktree}").strip()
    if not (cwd == "{worktree}" or cwd == "{env}" or cwd.startswith("{env}/") or cwd.startswith("{gen}")):
        _fail(f"step {name} 的 cwd 只支持 {{worktree}} / {{env}}… / {{gen}}…：{cwd}")
    smoke = str(raw.get("smoke") or "").strip()
    return StepSpec(
        name=name,
        run=run,
        cwd=cwd,
        fingerprint=prints,
        smoke=smoke,
        timeout_s=timeout,
        network=network,
    )


def parse_manifest(text: str) -> Manifest:
    """解析一份 TOML 文本；任何越界写法都抛 `EnvError`。"""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise EnvError(f"{MANIFEST_REL} 不是合法 TOML：{exc}") from exc
    if not isinstance(data, dict):
        _fail(f"{MANIFEST_REL} 顶层必须是表")

    tool_raw = data.get("toolchain") or {}
    if not isinstance(tool_raw, dict):
        _fail("[toolchain] 必须是表")
    toolchains = {
        str(k): _toolchain_value(str(k), v)
        for k, v in tool_raw.items()
        if _toolchain_value(str(k), v)
    }

    env_raw = data.get("env") or {}
    if not isinstance(env_raw, dict):
        _fail("[env] 必须是表")
    env: dict[str, str] = {}
    for key, value in env_raw.items():
        name = str(key).strip()
        if not name or not all(ch.isalnum() or ch == "_" for ch in name):
            _fail(f"[env] 变量名不合法：{key}")
        env[name] = str(value if value is not None else "")

    path_raw = data.get("path") or {}
    if not isinstance(path_raw, dict):
        _fail("[path] 必须是表")
    prepend_raw = path_raw.get("prepend") or []
    if not isinstance(prepend_raw, list):
        _fail("[path].prepend 必须是列表")
    path_prepend = tuple(str(item).strip() for item in prepend_raw if str(item).strip())

    links_raw = data.get("link") or []
    if not isinstance(links_raw, list):
        _fail("[[link]] 必须是表数组")
    links: list[LinkSpec] = []
    for index, raw in enumerate(links_raw):
        if not isinstance(raw, dict):
            _fail(f"[[link]] 第 {index + 1} 项必须是表")
        target = _safe_rel(raw.get("target"), what=f"link[{index}].target")
        source = _safe_rel(raw.get("source"), what=f"link[{index}].source")
        optional = raw.get("optional", True)
        if not isinstance(optional, bool):
            _fail(f"link[{index}].optional 必须是布尔")
        links.append(LinkSpec(target=target, source=source, optional=optional))

    steps_raw = data.get("step") or []
    if not isinstance(steps_raw, list):
        _fail("[[step]] 必须是表数组")
    steps = tuple(_parse_step(raw, index) for index, raw in enumerate(steps_raw))
    names = [step.name for step in steps]
    if len(set(names)) != len(names):
        _fail("step.name 不能重复")

    return Manifest(
        toolchains=toolchains,
        env=env,
        path_prepend=path_prepend,
        links=tuple(links),
        steps=steps,
        origin="repo",
    )


def load_manifest(repo: Path, *, logger: Any = None) -> Manifest:
    """读项目清单；没有清单返回空清单，非法清单记警告并退回空清单（不阻断会话）。"""
    path = manifest_path(repo)
    if not path.is_file():
        return EMPTY
    try:
        return parse_manifest(path.read_text(encoding="utf-8"))
    except (OSError, EnvError) as exc:
        if logger is not None:
            logger.warning("项目环境清单不可用（%s）：%s，退回自动探测", path, exc)
        return EMPTY


def fingerprint(repo: Path, patterns: Iterable[str]) -> str:
    """按文件内容算指纹；缺失的文件计入指纹（补上文件会触发重建）。"""
    digest = hashlib.sha256()
    for pattern in patterns:
        base = Path(repo) / pattern
        if any(ch in pattern for ch in "*?["):
            files = sorted(p for p in repo.glob(pattern) if p.is_file())
        else:
            files = [base] if base.is_file() else []
        if not files:
            digest.update(f"{pattern}\0missing\0".encode())
            continue
        for file in files:
            try:
                rel = file.relative_to(repo).as_posix()
            except ValueError:  # pragma: no cover - glob 不会越界
                rel = file.as_posix()
            digest.update(rel.encode("utf-8") + b"\0")
            try:
                digest.update(hashlib.sha256(file.read_bytes()).digest())
            except OSError:
                digest.update(b"unreadable\0")
    return digest.hexdigest()[:16]


def expand(template: str, mapping: dict[str, Any]) -> str:
    """展开 `{env}` / `{worktree}` / `{gen}` 等占位符；未知占位符原样保留。"""
    out = str(template)
    for key, value in mapping.items():
        out = out.replace("{" + key + "}", str(value))
    return out


def step_fingerprint(repo: Path, step: StepSpec) -> str:
    """步骤指纹 = 声明文件内容 + 命令文本（改命令也要重建）。"""
    digest = hashlib.sha256()
    digest.update(step.run.encode("utf-8") + b"\0")
    digest.update(step.smoke.encode("utf-8") + b"\0")
    if step.fingerprint:
        digest.update(fingerprint(repo, step.fingerprint).encode("ascii"))
    return digest.hexdigest()[:16]


__all__ = [
    "EMPTY",
    "EnvError",
    "LinkSpec",
    "MANIFEST_REL",
    "Manifest",
    "StepSpec",
    "expand",
    "fingerprint",
    "load_manifest",
    "manifest_path",
    "parse_manifest",
    "step_fingerprint",
]
