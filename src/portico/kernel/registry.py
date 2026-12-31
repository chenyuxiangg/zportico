"""模型注册表：别名 → 部署列表。

数据来自 `~/.portico/models.yaml`；改别名指向的模型就是"切换模型"，
不需要改代码，也不需要重启。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError

from .catalog import normalize_model_id
from .errors import ConfigError
from .model_caps import (
    ModelCapability,
    lookup_capability,
    merge_capabilities,
    parse_override,
)
from .types import Deployment, ModelCaps


class FailoverConfig(BaseModel):
    max_attempts: int = 1
    backoff: list[float] = Field(default_factory=lambda: [0.5, 1.0, 2.0])
    circuit_breaker: dict[str, Any] = Field(default_factory=dict)


class RoutingConfig(BaseModel):
    default: str | None = None
    rules: list[dict[str, Any]] = Field(default_factory=list)
    failover: FailoverConfig = Field(default_factory=FailoverConfig)


class ModelRegistry:
    def __init__(self, path: Path | None = None, *, logger: logging.Logger | None = None) -> None:
        self._path = Path(path).expanduser() if path else None
        self._logger = logger or logging.getLogger("portico")
        self._aliases: dict[str, list[Deployment]] = {}
        self._routing = RoutingConfig()
        self._vendor_base_urls: dict[str, str] = {}
        #: `provider/model` → 上下文窗口（models.yaml 顶层的 `context_windows`）。
        self._context_windows: dict[str, int] = {}
        #: `provider/model` → 能力覆盖（models.yaml 顶层的 `model_caps`）。
        self._model_caps: dict[str, ModelCapability] = {}

    def set_vendors(self, vendors: list[Any]) -> None:
        """记下各厂商的端点。

        目录里动态发现出来的型号不一定在 models.yaml 里，但用户仍然可以直接选
        它（provider/model）；解析时要从这里拿端点，否则会退回 LiteLLM 的默认
        域名，国内账号就会打到国际站去。
        """
        self._vendor_base_urls = {
            vendor.provider: vendor.base_url for vendor in vendors if vendor.base_url
        }

    def load(self, path: Path | None = None) -> None:
        if path is not None:
            self._path = Path(path).expanduser()
        if self._path is None or not self._path.exists():
            self._aliases, self._routing, self._context_windows = {}, RoutingConfig(), {}
            self._model_caps = {}
            return
        try:
            raw = yaml.safe_load(self._path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"模型注册表 {self._path} 不是合法 YAML：{exc}") from exc
        aliases: dict[str, list[Deployment]] = {}
        for alias, items in (raw.get("models") or {}).items():
            if not isinstance(items, list) or not items:
                raise ConfigError(f"模型注册表：别名 {alias} 必须是非空部署列表")
            try:
                aliases[str(alias)] = [Deployment.model_validate(item) for item in items]
            except ValidationError as exc:
                raise ConfigError(f"模型注册表：别名 {alias} 的部署非法：{exc}") from exc
        try:
            routing = RoutingConfig.model_validate(raw.get("routing") or {})
        except ValidationError as exc:
            raise ConfigError(f"模型注册表：routing 段非法：{exc}") from exc
        windows: dict[str, int] = {}
        for key, value in (raw.get("context_windows") or {}).items():
            try:
                window = int(value)
            except (TypeError, ValueError) as exc:
                raise ConfigError(
                    f"模型注册表：context_windows[{key}] 必须是整数 token 数"
                ) from exc
            if window <= 0:
                raise ConfigError(f"模型注册表：context_windows[{key}] 必须大于 0")
            windows[str(key)] = window
        caps: dict[str, ModelCapability] = {}
        for key, value in (raw.get("model_caps") or {}).items():
            name = str(key).strip()
            if not name or "/" not in name:
                raise ConfigError(
                    f"模型注册表：model_caps 的键必须是 provider/model（收到：{key!r}）"
                )
            try:
                caps[name] = parse_override(name, value)
            except ValueError as exc:
                raise ConfigError(f"模型注册表：{exc}") from exc
        self._aliases, self._routing, self._context_windows = aliases, routing, windows
        self._model_caps = caps

    def reload(self) -> None:
        self.load()

    def aliases(self) -> list[str]:
        return sorted(self._aliases)

    def deployments(self, alias: str) -> list[Deployment]:
        return sorted(self._aliases.get(alias, []), key=lambda d: d.priority)

    def all_deployments(self) -> list[Deployment]:
        return [d for alias in self.aliases() for d in self.deployments(alias)]

    def context_windows(self) -> dict[str, int]:
        return dict(self._context_windows)

    def model_caps(self) -> dict[str, ModelCapability]:
        return dict(self._model_caps)

    def _window_for(self, deployment: Deployment) -> int | None:
        """`context_windows` 段里的窗口（去掉快照后缀再找一次）。"""
        window = self._context_windows.get(deployment.key)
        if window is None:
            normalized = normalize_model_id(deployment.model)
            if normalized != deployment.model:
                window = self._context_windows.get(f"{deployment.provider}/{normalized}")
        return window

    def _override_for(self, deployment: Deployment) -> ModelCapability | None:
        """`model_caps` 段里对这个部署的覆盖（去掉快照后缀再找一次）。"""
        override = self._model_caps.get(deployment.key)
        if override is None:
            normalized = normalize_model_id(deployment.model)
            if normalized != deployment.model:
                override = self._model_caps.get(f"{deployment.provider}/{normalized}")
        return override

    def _with_capabilities(self, deployment: Deployment) -> Deployment:
        """给部署补上能力数据。

        优先级：部署自己写的 `caps` > `models.yaml` 的 `model_caps` 段 >
        `context_windows` 段（只管窗口）> 网关内置的静态表。

        显式配置永远压过内置表：用户登记过的窗口不该被内置值盖掉。

        静态表里没有的型号，能力就是空的——请求里带档位会被明确拒绝，
        不会悄悄发过去让厂商自己忽略。
        """
        caps = deployment.caps or ModelCaps()
        explicit = ModelCapability(
            context_window=caps.context_window,
            compaction_window=caps.compaction_window,
            degradation_token=caps.degradation_token,
            max_output_tokens=caps.max_output_tokens,
            reasoning_efforts=tuple(caps.reasoning_efforts),
            default_reasoning_effort=caps.default_reasoning_effort,
            thinking=caps.thinking,
            source=caps.capability_source or "",
        )
        capability = merge_capabilities(
            explicit,
            self._override_for(deployment),
            ModelCapability(context_window=self._window_for(deployment)),
            lookup_capability(deployment.provider, deployment.model),
        )
        updates: dict[str, Any] = {}

        def put(field: str, value: Any) -> None:
            if value is None or value == getattr(caps, field):
                return
            updates[field] = value

        put("context_window", capability.context_window)
        put("compaction_window", capability.compaction_window)
        put("degradation_token", capability.degradation_token)
        put("max_output_tokens", capability.max_output_tokens)
        put("reasoning_efforts", list(capability.reasoning_efforts))
        put("default_reasoning_effort", capability.default_reasoning_effort)
        put("thinking", capability.thinking)
        put("capability_source", capability.source or None)
        if not caps.reasoning and (capability.reasoning_efforts or capability.thinking in ("always", "optional")):
            updates["reasoning"] = True
        if not updates:
            return deployment
        merged = caps.model_copy(update=updates)
        return deployment.model_copy(update={"caps": merged})

    def routing(self) -> RoutingConfig:
        return self._routing

    def resolve(self, model: str | None) -> list[Deployment]:
        """把请求里的 `model` 解析成候选部署：别名、`provider/model` 或裸模型名。"""
        name = (model or "").strip() or self._routing.default or ""
        if not name:
            return []
        if name in self._aliases:
            return [self._with_capabilities(d) for d in self.deployments(name) if d.enabled]
        if "/" in name:
            provider, model_name = name.split("/", 1)
            for deployment in self.all_deployments():
                if deployment.key == name:
                    return [self._with_capabilities(deployment)] if deployment.enabled else []
            # 目录里发现、但没写进 models.yaml 的型号：按厂商表补上端点
            return [
                self._with_capabilities(
                    Deployment(
                        provider=provider,
                        model=model_name,
                        priority=0,
                        base_url=self._vendor_base_urls.get(provider),
                    )
                )
            ]
        return [self._with_capabilities(d) for d in self.all_deployments() if d.model == name and d.enabled]

    def describe(self) -> dict[str, Any]:
        return {
            "aliases": {
                alias: [self._with_capabilities(d).model_dump() for d in self.deployments(alias)]
                for alias in self.aliases()
            },
            "routing": self._routing.model_dump(),
            "context_windows": dict(self._context_windows),
            "model_caps": {
                key: {
                    "context_window": cap.context_window,
                    "compaction_window": cap.compaction_window,
                    "degradation_token": cap.degradation_token,
                    "max_output_tokens": cap.max_output_tokens,
                    "reasoning_efforts": list(cap.reasoning_efforts),
                    "default_reasoning_effort": cap.default_reasoning_effort,
                    "thinking": cap.thinking,
                }
                for key, cap in self._model_caps.items()
            },
        }
