"""按清单授权的文件系统代理：插件只能访问声明过的目录范围。"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path

from .errors import InvalidRequest, PermissionDenied

# 敏感文件默认跳过（沿用 zgraph 口径，见 docs/zgraph-assessment.md §3.1）：
# 这些名字出现在路径的任何一段都算命中，读与写都拒绝，除非显式放开。
SENSITIVE_DIR_NAMES = {".git", "node_modules", ".ssh"}
_SENSITIVE_SUFFIX_RE = re.compile(r"(\.env|\.pem|\.key|\.p12|id_rsa|id_ed25519|\.kdbx)")


def is_sensitive_path(path: str | Path) -> bool:
    """路径的任何一段命中敏感名单：.env*、*.pem、id_rsa*、.git/、node_modules/ 等。"""
    parts = Path(path).parts
    return any(
        part in SENSITIVE_DIR_NAMES
        or part.startswith("id_rsa")
        or part.startswith("id_ed25519")
        or part == ".env"
        or part.startswith(".env.")
        or bool(_SENSITIVE_SUFFIX_RE.search(part))
        for part in parts
        if part not in (".", "..") and part != "/"
    )


class ScopedFS:
    def __init__(
        self, *, data_dir: Path, read: list[Path], write: list[Path], plugin_id: str
    ) -> None:
        self._data_dir = data_dir.expanduser().resolve()
        self._read = [self._norm(r) for r in read]
        self._write = [self._norm(r) for r in write]
        self._plugin_id = plugin_id

    def _norm(self, path: Path) -> Path:
        path = Path(path).expanduser()
        return path.resolve() if path.is_absolute() else (self._data_dir / path).resolve()

    def _check(self, path: str | Path, mode: str) -> Path:
        target = self._norm(Path(path))
        roots = self._read if mode == "read" else self._write
        if not any(target == root or root in target.parents for root in roots):
            raise PermissionDenied(f"插件 {self._plugin_id} 无权{mode} {target}")
        return target

    def exists(self, path: str | Path) -> bool:
        return self._check(path, "read").exists()

    def read_text(self, path: str | Path) -> str:
        return self._check(path, "read").read_text(encoding="utf-8")

    def read_bytes(self, path: str | Path) -> bytes:
        return self._check(path, "read").read_bytes()

    def list_dir(self, path: str | Path) -> list[Path]:
        return sorted(self._check(path, "read").iterdir())

    def write_text(self, path: str | Path, data: str) -> Path:
        target = self._check(path, "write")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(data, encoding="utf-8")
        return target

    def write_bytes(self, path: str | Path, data: bytes) -> Path:
        target = self._check(path, "write")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def mkdir(self, path: str | Path) -> Path:
        target = self._check(path, "write")
        target.mkdir(parents=True, exist_ok=True)
        return target


class WorkspaceFS:
    """会话工作区的路径围栏（ADE，zgraph `jail.rs` 语义的 Python 移植）。

    解析顺序照抄 zgraph：先词法拒绝 `..`，再 `realpath` 解析符号链接，
    然后做组件级前缀校验，最后按读/写拒绝敏感文件与特殊文件。
    与 zgraph 一致的闭集错误：`path_escape` / `not_regular_file` / `sensitive`。

    **额外授权根**（`extra_read` / `extra_write`）：项目级配置可以在工作区之外
    再授权若干路径，语义与围栏一致——只读根只允许读，可写根隐含可读。它们
    不是「绕过围栏」，而是把围栏变成「工作区 + 若干带权限的根」的并集：
    `..` 照样拒绝，敏感文件照样拒绝，符号链接照样按 realpath 判定，
    写入仍然拒绝穿过符号链接。部署方给的 `allowed_roots` 是这些根的硬上限，
    这一层不重复校验归属（那是策略层的职责），只保证围栏本身不裂。
    """

    def __init__(
        self,
        root: str | Path,
        *,
        extra_read: Sequence[str | Path] | None = None,
        extra_write: Sequence[str | Path] | None = None,
        guard: Callable[[Path, bool], None] | None = None,
    ) -> None:
        self._root = Path(root).expanduser().resolve()
        if not self._root.is_dir():
            raise InvalidRequest(f"工作区不是目录：{self._root}")
        #: 额外可写根（隐含可读）。
        self._write_roots = self._norm_roots(extra_write)
        #: 额外只读根（含可写根，读判定统一查这一份）。
        self._read_roots = self._norm_roots([*(extra_read or ()), *(extra_write or ())])
        #: 授权层的最后一道检查（工作令牌）：围栏解析出真实路径后调用。
        self._guard = guard

    def _norm_roots(self, roots: Sequence[str | Path] | None) -> tuple[Path, ...]:
        """额外根一律取 realpath：符号链接指到别处时按真实位置算归属。"""
        out: list[Path] = []
        for raw in roots or ():
            text = str(raw).strip()
            if not text:
                continue
            path = Path(text).expanduser().resolve()
            if path == self._root or path in out:
                continue  # 工作区本身与重复项都不必单列
            out.append(path)
        return tuple(out)

    @property
    def root(self) -> Path:
        return self._root

    @property
    def extra_roots(self) -> tuple[Path, ...]:
        """额外可读根（界面与日志用）。"""
        return self._read_roots

    @property
    def extra_write_roots(self) -> tuple[Path, ...]:
        """额外可写根（只含显式授权可写的那些，用于把权限交给外部 jail）。"""
        return self._write_roots

    def _roots_for(self, write: bool) -> tuple[Path, ...]:
        base = (self._root, *self._write_roots) if write else (self._root, *self._read_roots)
        return base

    def _within(self, path: Path, write: bool) -> bool:
        return any(path == root or root in path.parents for root in self._roots_for(write))

    # ---------- 路径解析 ----------

    def resolve(
        self,
        path: str | Path,
        *,
        write: bool = False,
        allow_sensitive: bool = False,
    ) -> Path:
        """把工具传入的相对/绝对路径解析成围栏内的真实路径。

        抛 `InvalidRequest`（词法非法）或 `PermissionDenied`（越界/敏感/特殊文件）。

        相对路径始终相对**工作区**解析（不会相对某个额外根），避免同一串相对路径
        因为授权了别的目录而指向不同位置。
        """
        if isinstance(path, Path):
            raw = str(path)
        elif isinstance(path, str):
            raw = path
        else:
            raise InvalidRequest(f"路径类型非法：{type(path).__name__}")
        raw = raw.strip()
        if not raw:
            raise InvalidRequest("路径为空")
        candidate = Path(raw).expanduser()
        # 词法层：`..` 一律拒绝，不给「解析完还在里面」的侥幸机会。
        if ".." in candidate.parts:
            raise PermissionDenied(f"路径越界（含 ..）：{raw}", code="path_escape")
        if candidate.is_absolute():
            target = candidate
        else:
            target = self._root / candidate
        # realpath：解析任何一级已存在的符号链接；不存在部分按字面拼。
        resolved = target.resolve()
        if not self._within(resolved, write):
            raise PermissionDenied(f"路径越界：{raw}", code="path_escape")
        if not allow_sensitive:
            # 敏感名单按「相对租根的那一段」判：额外根内部的 .git/.env 一样拒绝。
            anchor = self._anchor_for(resolved)
            rel = resolved.relative_to(anchor) if resolved != anchor else Path(".")
            if is_sensitive_path(rel):
                raise PermissionDenied(
                    f"敏感文件默认拒绝（可用 allow_sensitive 放开）：{raw}", code="sensitive"
                )
        if write:
            if resolved.exists() and not resolved.is_file():
                raise PermissionDenied(f"目标不是普通文件：{raw}", code="not_regular_file")
            # 目标不存在时，看最近一级已存在的祖先：不能穿过符号链接写出去。
            anchor = self._anchor_for(resolved)
            probe = resolved.parent
            while not probe.exists() and probe != anchor:
                probe = probe.parent
            if probe != anchor and probe.resolve() != probe:
                raise PermissionDenied(f"写入路径穿过符号链接：{raw}", code="path_escape")
        if self._guard is not None:
            self._guard(resolved, write)
        return resolved

    def _anchor_for(self, resolved: Path) -> Path:
        """`resolved` 归属于哪个根（最深的那个）：敏感判定与写探测都以它为准。

        注意不能拿「比工作区更深」当条件：额外根与工作区常常同层
        （`…/workspace` 与 `…/shared-docs`），那样会错误地退回工作区，
        后面 `relative_to` 直接抛 ValueError。
        """
        anchors = [self._root, *self._read_roots, *self._write_roots]
        containing = [
            root for root in anchors if resolved == root or root in resolved.parents
        ]
        if not containing:
            return self._root  # 调用方已先做过越界判定，这里只是兜底
        return max(containing, key=lambda root: len(root.parts))

    # ---------- 只读 ----------

    def exists(self, path: str | Path) -> bool:
        return self.resolve(path).exists()

    def is_dir(self, path: str | Path) -> bool:
        return self.resolve(path).is_dir()

    def read_text(self, path: str | Path, *, allow_sensitive: bool = False) -> str:
        target = self.resolve(path, allow_sensitive=allow_sensitive)
        if not target.is_file():
            raise InvalidRequest(f"目标不是文件：{path}")
        return target.read_text(encoding="utf-8")

    def read_bytes(self, path: str | Path, *, allow_sensitive: bool = False) -> bytes:
        target = self.resolve(path, allow_sensitive=allow_sensitive)
        if not target.is_file():
            raise InvalidRequest(f"目标不是文件：{path}")
        return target.read_bytes()

    def list_dir(self, path: str | Path) -> list[Path]:
        target = self.resolve(path)
        if not target.is_dir():
            raise InvalidRequest(f"目标不是目录：{path}")
        return sorted(target.iterdir())

    # ---------- 写入 ----------

    def write_text(self, path: str | Path, data: str, *, allow_sensitive: bool = False) -> Path:
        """原子写：先写同目录临时文件再 rename，不留半截文件。"""
        target = self.resolve(path, write=True, allow_sensitive=allow_sensitive)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.portico-tmp")
        tmp.write_text(data, encoding="utf-8")
        os.replace(tmp, target)
        return target

    def mkdir(self, path: str | Path) -> Path:
        target = self.resolve(path, write=True)
        target.mkdir(parents=True, exist_ok=True)
        return target
