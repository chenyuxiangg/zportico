"""按清单授权的文件系统代理：插件只能访问声明过的目录范围。"""
from __future__ import annotations

from pathlib import Path

from .errors import PermissionDenied


class ScopedFS:
    def __init__(self, *, data_dir: Path, read: list[Path], write: list[Path], plugin_id: str) -> None:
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
