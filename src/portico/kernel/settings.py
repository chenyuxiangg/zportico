"""配置平面：三个 YAML 文件的唯一写入口。

写配置与写密钥是两件原子性不同的事，所以分开处理：

- 配置（`portico.yaml` / `models.yaml`）：先校验、再备份 `.bak`、原子落盘。
  校验不只看新内容本身，还会用**真实的读取路径**把整份文件复核一遍，
  保证写进去的一定能读回来——写坏了网关起不来，这是不能赌的。
- 密钥（`secrets.yaml`）：0600、原子落盘、**不做备份**。备份会把密钥复制到
  另一个文件里，多一个泄露面。

界面与接口都只能通过这里改配置；别处不允许直接写这三个文件。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from .atomic import atomic_write_text
from .config import KernelConfig, VendorConfig, load_config
from .errors import ConfigError
from .registry import ModelRegistry, RoutingConfig
from .secrets import SecretStore
from .types import Deployment

#: 密钥名的合法形式（与 `secrets.py` 里 `${secret:NAME}` 的解析规则一致）。
SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_REF_RE = re.compile(r"^\$\{secret:([A-Za-z_][A-Za-z0-9_]*)\}$")


class SettingsError(ConfigError):
    """配置写入被拒绝：内容不合法，或原文件本身读不懂。"""


@dataclass(frozen=True)
class WriteResult:
    """一次写入的结果：改了哪个文件、备份在哪。"""

    path: Path
    backup: Path | None
    changed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "backup": str(self.backup) if self.backup else None,
            "changed": self.changed,
        }


class SettingsWriter:
    """`portico.yaml` / `models.yaml` / `secrets.yaml` 的唯一写入口。"""

    def __init__(
        self,
        *,
        config_path: str | Path,
        models_path: str | Path | None,
        secrets: SecretStore,
        secrets_path: str | Path,
        logger: logging.Logger | None = None,
    ) -> None:
        self._config_path = Path(config_path).expanduser()
        self._models_path = Path(models_path).expanduser() if models_path else None
        self._secrets = secrets
        self._secrets_path = Path(secrets_path).expanduser()
        self._logger = logger or logging.getLogger("portico")

    # ---------- 读（脱敏） ----------

    def snapshot(self) -> dict[str, Any]:
        """当前配置。**只给密钥名与是否已配置，绝不回显密钥值。**"""
        config = self._load_config()
        vendors = []
        for vendor in config.vendors:
            entry = vendor.model_dump()
            entry["key_configured"] = self._key_configured(vendor.key)
            vendors.append(entry)

        models: dict[str, Any] = {}
        routing: dict[str, Any] = {}
        if self._models_path is not None and self._models_path.exists():
            registry = ModelRegistry(self._models_path, logger=self._logger)
            try:
                registry.load()
            except ConfigError as exc:
                raise SettingsError(f"模型注册表读不懂：{exc}") from exc
            described = registry.describe()
            models = described.get("aliases") or {}
            routing = described.get("routing") or {}

        return {
            "config_path": str(self._config_path),
            "models_path": str(self._models_path) if self._models_path else None,
            "secrets_path": str(self._secrets_path),
            "vendors": vendors,
            "models": models,
            "routing": routing,
            "secrets": [{"name": name, "configured": True} for name in self._secrets.names()],
        }

    def _key_configured(self, reference: str) -> bool:
        match = _SECRET_REF_RE.fullmatch((reference or "").strip())
        if match is None:
            return False
        return self._secrets.get(match.group(1)) is not None

    # ---------- 写：厂商表 ----------

    def write_vendors(self, vendors: list[dict[str, Any]]) -> WriteResult:
        """整体替换 `portico.yaml` 的 `vendors` 段。"""
        if not isinstance(vendors, list):
            raise SettingsError("vendors 必须是列表")

        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, item in enumerate(vendors):
            try:
                vendor = VendorConfig.model_validate(item)
            except ValidationError as exc:
                raise SettingsError(f"第 {index + 1} 个厂商的配置非法：{exc}") from exc
            reference = (vendor.key or "").strip()
            if reference and _SECRET_REF_RE.fullmatch(reference) is None:
                raise SettingsError(
                    f"厂商 {vendor.provider} 的 key 必须是 ${{secret:NAME}} 形式或留空，"
                    f"不能直接写明文密钥：{reference}"
                )
            if vendor.provider in seen:
                # 密钥按 provider 归并，同名会互相覆盖：一个厂商只能有一条。
                raise SettingsError(f"厂商 {vendor.provider} 重复了；同一 provider 只能有一条")
            seen.add(vendor.provider)
            cleaned.append(vendor.model_dump())

        raw = self._read_yaml(self._config_path)
        raw["vendors"] = cleaned
        return self._commit_yaml(self._config_path, raw, verify=self._verify_config)

    # ---------- 写：模型注册表 ----------

    def write_models(
        self, models: dict[str, list[dict[str, Any]]], routing: dict[str, Any] | None = None
    ) -> WriteResult:
        """整体替换 `models.yaml` 的别名与（可选的）routing 段。"""
        if self._models_path is None:
            raise SettingsError("没有配置 models_file，无法写入模型注册表")
        if not isinstance(models, dict):
            raise SettingsError("models 必须是「别名 → 部署列表」的映射")

        cleaned: dict[str, list[dict[str, Any]]] = {}
        for alias, items in models.items():
            name = str(alias).strip()
            if not name:
                raise SettingsError("别名不能为空")
            if not isinstance(items, list) or not items:
                raise SettingsError(f"别名 {name} 必须是非空部署列表")
            deployments = []
            for index, item in enumerate(items):
                try:
                    deployment = Deployment.model_validate(item)
                except ValidationError as exc:
                    raise SettingsError(f"别名 {name} 的第 {index + 1} 个部署非法：{exc}") from exc
                deployments.append(deployment.model_dump(exclude_none=True))
            cleaned[name] = deployments

        raw = self._read_yaml(self._models_path)
        raw["models"] = cleaned
        if routing is not None:
            try:
                raw["routing"] = RoutingConfig.model_validate(routing).model_dump()
            except ValidationError as exc:
                raise SettingsError(f"routing 段非法：{exc}") from exc
        return self._commit_yaml(self._models_path, raw, verify=self._verify_models)

    # ---------- 写：密钥 ----------

    def write_secret(self, name: str, value: str) -> WriteResult:
        """写入一个密钥。响应里只有名字，值永不回显。"""
        self._check_secret_name(name)
        if not isinstance(value, str) or not value.strip():
            raise SettingsError("密钥值不能为空；要清掉这个密钥请用删除")
        self._secrets.set(name, value)
        return WriteResult(path=self._secrets_path, backup=None, changed=True)

    def delete_secret(self, name: str) -> WriteResult:
        self._check_secret_name(name)
        delete = getattr(self._secrets, "delete", None)
        if delete is None:
            raise SettingsError("当前的密钥后端不支持删除")
        delete(name)
        return WriteResult(path=self._secrets_path, backup=None, changed=True)

    def _check_secret_name(self, name: str) -> None:
        if not isinstance(name, str) or SECRET_NAME_RE.fullmatch(name) is None:
            raise SettingsError(
                f"密钥名 {name!r} 不合法：只能由字母、数字、下划线组成，且不能以数字开头"
            )

    # ---------- 内部 ----------

    def _load_config(self) -> KernelConfig:
        try:
            return load_config(self._config_path)
        except ConfigError as exc:
            raise SettingsError(f"配置文件读不懂：{exc}") from exc

    @staticmethod
    def _read_yaml(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise SettingsError(f"{path.name} 不是合法 YAML：{exc}") from exc
        if not isinstance(raw, dict):
            raise SettingsError(f"{path.name} 的顶层必须是映射")
        return raw

    def _verify_config(self, path: Path) -> None:
        load_config(path)

    def _verify_models(self, path: Path) -> None:
        ModelRegistry(path, logger=self._logger).load()

    def _commit_yaml(
        self, target: Path, raw: dict[str, Any], *, verify: Callable[[Path], None]
    ) -> WriteResult:
        """校验 → 备份 → 原子落盘。任何一步失败，原文件都保持字节不变。"""
        text = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, default_flow_style=False)
        if not text.endswith("\n"):
            text += "\n"

        staged = target.with_name(target.name + ".staged")
        atomic_write_text(staged, text)
        try:
            verify(staged)
        except Exception as exc:  # noqa: BLE001 - 任何读不回来的情况都要变成可读的错误
            staged.unlink(missing_ok=True)
            raise SettingsError(f"写入被拒绝（校验未通过，原文件未改动）：{exc}") from exc

        backup: Path | None = None
        if target.exists():
            backup = target.with_name(target.name + ".bak")
            shutil.copy2(target, backup)
        os.replace(staged, target)
        self._logger.info("配置已写入 %s（备份：%s）", target, backup or "无")
        return WriteResult(path=target, backup=backup, changed=True)
