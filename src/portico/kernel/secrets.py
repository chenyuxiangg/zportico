"""密钥存储与按清单授权的读取代理。

配置文件里只写 `${secret:NAME}`；插件只能读取清单里声明过的密钥名。
M0 使用 0600 权限的本地文件后端，age 加密 / 系统钥匙串计划在 M5 替换。
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Protocol

import yaml

from .atomic import atomic_write_text
from .errors import ConfigError, PermissionDenied

_SECRET_RE = re.compile(r"\$\{secret:([A-Za-z_][A-Za-z0-9_]*)\}")


class SecretNotConfigured(PermissionDenied):
    """密钥名在清单里声明了，但存储里没有这个密钥的值。

    与「清单没声明这个密钥名」区分开：前者是用户还没填，属于可跳过的状态；
    后者是清单写错了，必须让插件启动失败，不能悄悄放过。
    """


class SecretStore(Protocol):
    def get(self, name: str) -> str | None: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...

    def names(self) -> list[str]: ...


class FileSecretStore:
    def __init__(self, path: Path, *, logger: logging.Logger | None = None) -> None:
        self.path = path
        self._logger = logger or logging.getLogger("portico")
        self._cache: dict[str, str] | None = None
        self._stamp: tuple[int, int] | None = None

    def _file_stamp(self) -> tuple[int, int] | None:
        """文件指纹（mtime + 大小）：文件被改过就能被发现。"""
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _load(self) -> dict[str, str]:
        # 密钥文件改了要能立刻看到，不能一直吃启动时的缓存：
        # 指纹变了就重读，这样重载插件就能用上新填的密钥。
        stamp = self._file_stamp()
        if self._cache is None or stamp != self._stamp:
            if self.path.exists():
                if self.path.stat().st_mode & 0o077:
                    self._logger.warning("密钥文件 %s 的权限过宽，应为 0600", self.path)
                try:
                    raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
                except yaml.YAMLError as exc:
                    # 直接把 YAML 的原始异常抛给用户没用，要说清是哪个文件坏了
                    raise ConfigError(f"密钥文件 {self.path} 不是合法 YAML：{exc}") from exc
                if not isinstance(raw, dict):
                    raise ConfigError(f"密钥文件 {self.path} 的顶层必须是映射")
                # 只写键名或写成空串，等于「这个密钥没配」：
                # 不能把 None 转成字符串 "None"，否则它会被当成真密钥发到厂商。
                self._cache = {
                    str(k): str(v) for k, v in raw.items() if v is not None and str(v).strip() != ""
                }
            else:
                self._cache = {}
            self._stamp = stamp
        return self._cache

    def get(self, name: str) -> str | None:
        return self._load().get(name)

    def set(self, name: str, value: str) -> None:
        data = dict(self._load())
        data[name] = value
        # 原子写 + 0600：写崩了不能把其它密钥一起弄丢，也不能有一瞬间是 0644。
        atomic_write_text(
            self.path, yaml.safe_dump(data, allow_unicode=True), mode=0o600
        )
        self._cache = data
        self._stamp = self._file_stamp()

    def delete(self, name: str) -> None:
        data = dict(self._load())
        if name not in data:
            return
        data.pop(name)
        atomic_write_text(
            self.path, yaml.safe_dump(data, allow_unicode=True), mode=0o600
        )
        self._cache = data
        self._stamp = self._file_stamp()

    def names(self) -> list[str]:
        return sorted(self._load())


class EnvSecretStore:
    """仅用于本地调试：必须显式配置 `secrets_backend: env` 才启用。"""

    def get(self, name: str) -> str | None:
        return os.environ.get(name)

    def set(self, name: str, value: str) -> None:
        os.environ[name] = value

    def delete(self, name: str) -> None:
        os.environ.pop(name, None)

    def names(self) -> list[str]:
        return sorted(k for k in os.environ if k.isupper())


class ScopedSecrets:
    def __init__(
        self,
        store: SecretStore,
        allowed: set[str],
        *,
        plugin_id: str,
        logger: logging.Logger | None = None,
    ) -> None:
        self._store = store
        self._allowed = set(allowed)
        self._plugin_id = plugin_id
        self._logger = logger or logging.getLogger("portico")

    def get(self, name: str) -> str | None:
        # 清单里允许写通配（例如 `github_pat*`）：插件仍然只能读自己声明的
        # 名字，但要支持「同一前缀下多把凭证」而不用改清单。
        if not any(fnmatchcase(name, pattern) for pattern in self._allowed):
            self._logger.warning("插件 %s 读取了未声明的密钥 %s", self._plugin_id, name)
            raise PermissionDenied(f"插件 {self._plugin_id} 未声明密钥 {name}")
        return self._store.get(name)

    def require(self, name: str) -> str:
        value = self.get(name)
        if value is None:
            raise SecretNotConfigured(f"密钥 {name} 未配置")
        return value

    def resolve(self, text: str) -> str:
        """把 `${secret:NAME}` 替换为明文；未声明的名字直接拒绝。"""
        return _SECRET_RE.sub(lambda m: self.require(m.group(1)), text)

    def names(self) -> list[str]:
        """自己声明范围内**已配置**的密钥名（只给名字，值永不出口）。

        界面要显示「哪把凭证填好了」，但又不能看到值：这个方法给的就是
        `secrets.yaml` 里已有、且命中本插件声明模式的那些名字。
        """
        with contextlib.suppress(Exception):
            return [
                name
                for name in self._store.names()
                if any(fnmatchcase(name, pattern) for pattern in self._allowed)
            ]
        return []

    def delete(self, name: str) -> None:
        """删除自己声明范围内的一把密钥；越界名字按未声明处理。"""
        if not any(fnmatchcase(name, pattern) for pattern in self._allowed):
            raise PermissionDenied(f"插件 {self._plugin_id} 未声明密钥 {name}")
        self._store.delete(name)


def build_secret_store(config: Any, *, logger: logging.Logger | None = None) -> SecretStore:
    if config.secrets_backend == "env":
        return EnvSecretStore()
    return FileSecretStore(config.base_dir / "secrets.yaml", logger=logger)
