"""内核：把各个子系统装配在一起，并对外提供调度入口。

内核不认识"模型""知识""记忆"，只认识插件、钩子、能力与事件。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pluggy

from .capabilities import CapabilityRegistry
from .catalog import KEEP_LIST_FILENAME, ModelCatalog
from .config import KernelConfig, load_config
from .errors import Conflict
from .events import EventBus
from .hooks import HookPipeline, KernelHooks
from .pipeline import ChatPipeline, ConcurrencyGate
from .plugins import PluginManager
from .prompt_registry import SystemPromptRegistry
from .registry import ModelRegistry
from .secrets import build_secret_store
from .settings import SettingsWriter
from .storage import StorageFactory
from .types import CanonicalRequest, CanonicalResponse, RequestContext, StreamEvent

_SECRET_REF_RE = re.compile(r"\$\{secret:([A-Za-z_][A-Za-z0-9_]*)\}")


def build_logger(level: str = "INFO") -> logging.Logger:
    logger = logging.getLogger("portico")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(level.upper())
    return logger


class Kernel:
    def __init__(
        self,
        config: KernelConfig,
        *,
        config_path: str | Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        # 配置平面要写回同一个文件，所以得记住它是从哪读来的。
        self.config_path = Path(config_path).expanduser() if config_path else None
        self.logger = logger or build_logger(config.log_level)
        self.events = EventBus(self.logger)
        self.system_prompt = SystemPromptRegistry()
        self.capabilities = CapabilityRegistry(config.capabilities, logger=self.logger)
        self.pm = pluggy.PluginManager("portico")
        self.pm.add_hookspecs(KernelHooks)
        self.hooks = HookPipeline(
            self.pm,
            logger=self.logger,
            fail_threshold=config.breaker_fail_threshold,
            on_trip=self._on_trip,
            timeouts=config.hook_timeouts,
        )
        self.storage = StorageFactory(config)
        self.secrets = build_secret_store(config, logger=self.logger)
        self.registry = ModelRegistry(config.models_file, logger=self.logger)
        self.gate = ConcurrencyGate(config.concurrency)
        self.plugins = PluginManager(
            config,
            pm=self.pm,
            hooks=self.hooks,
            capabilities=self.capabilities,
            events=self.events,
            storage=self.storage,
            secrets=self.secrets,
            runtime=self,
            logger=self.logger,
        )
        self.hooks.bind(is_active=self.plugins.is_active)
        self.pipeline = ChatPipeline(self)
        self.catalog = ModelCatalog(
            logger=self.logger,
            chat_only=config.catalog.chat_only,
            keep_list_path=self._keep_list_path(config),
        )
        self._install_default_prompt_sections()
        self._vendor_keys: dict[str, str] = {}
        self._settings: SettingsWriter | None = None
        self.app: Any | None = None
        self.started = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._mounted: dict[str, list[Any]] = {}

    def _install_default_prompt_sections(self) -> None:
        import datetime as _dt

        from .prompt import (
            BEHAVIOR_RULES,
            HARNESS_IDENTITY,
            ORDER_HARNESS_SOURCE,
            ORDER_IDENTITY,
            ORDER_PERSONA,
            ORDER_PORTICO_DEV,
            ORDER_WEB_SURFACE,
            PORTICO_DEV_CONTEXT,
            behavior_rule_applies,
            build_persona_block,
            is_portico_workspace,
        )

        registry = self.system_prompt
        registry.section(
            name="harness:identity", order=ORDER_IDENTITY, text=HARNESS_IDENTITY, source="portico.prompt"
        )
        registry.section(
            name="deployment:persona-prefix",
            order=ORDER_PERSONA,
            text=build_persona_block().text,
            source="portico.prompt",
        )
        for rule in BEHAVIOR_RULES:
            registry.section(
                name=rule.name,
                order=rule.order,
                text=rule.text,
                source="portico.prompt",
                when=lambda ctx, rule=rule: behavior_rule_applies(
                    rule,
                    None if not ctx.get("tools_known") else ctx.get("tool_names", set()),
                ),
                # 工具集未知（调用方没传 ctx）时不声明宣传：没有依据的清单会让一致性
                # 闸门把本来能跑的请求判成 ToolSetInconsistent。
                advertises=lambda ctx, rule=rule: (
                    list(rule.advertises) if ctx.get("tools_known") else []
                ),
            )
        registry.section(
            name="harness:source",
            order=ORDER_HARNESS_SOURCE,
            text="Runtime paths and workspace policy are supplied in this request's runtime context.",
            source="portico.prompt",
        )
        registry.section(
            name="web:surface",
            order=ORDER_WEB_SURFACE,
            text="The current surface is a web chat UI; use tools and report results in concise Markdown.",
            source="portico.prompt",
        )
        registry.section(
            name="portico:web-dev",
            order=ORDER_PORTICO_DEV,
            text=PORTICO_DEV_CONTEXT,
            source="portico.prompt",
            when=lambda ctx: is_portico_workspace(ctx.get("workspace")),
        )
        registry.variable("workspace", lambda ctx: ctx.get("workspace"))
        registry.variable("provider", lambda ctx: ctx.get("provider"))
        registry.variable("model", lambda ctx: ctx.get("model"))
        registry.variable("date", lambda ctx: _dt.datetime.now().strftime("%Y-%m-%d"))

    # ---------- 生命周期 ----------

    async def startup(self, app: Any | None = None) -> None:
        """启动内核。重复调用是幂等的：只绑定应用，不重复发现与加载插件。"""
        if app is not None:
            self.attach_app(app)
        if self.started:
            return
        self.storage.ensure_dirs()
        self.registry.load(self.config.models_file)
        self.registry.set_vendors(self.config.vendors)
        self._check_approval_mode()
        self.plugins.discover()
        self.plugins.validate()
        await self.plugins.start_all()
        await self.refresh_catalog()
        self.started = True

    def _check_approval_mode(self) -> None:
        """审批模式是 auto 时明确告警。

        auto 意味着 bash / write / edit / git_* 一律不经人工确认直接执行。
        宿主原生部署下这就是「直接在真实机器上动手」，而它和容器里的差别只有一行
        配置 —— 静默降级比报错更危险，所以启动时必须喊出来。
        """
        mode = self.config.agent.approval_mode
        if mode not in ("auto", "never"):
            return
        self.logger.warning(
            "agent.approval_mode=%s：所有工具（含 bash / write / edit / git_commit / git_push）"
            "都不会弹人工确认，直接执行。宿主部署下请改回 manual（设置页或 config 的 agent 段）。",
            mode,
        )

    # ---------- 模型目录 ----------

    def _resolve_vendor_keys(self) -> dict[str, str]:
        """厂商表里的 ${secret:NAME} 解析成明文；没配的厂商就跳过。"""
        keys: dict[str, str] = {}
        for vendor in self.config.vendors:
            reference = (vendor.key or "").strip()
            if not reference:
                continue
            match = _SECRET_REF_RE.fullmatch(reference)
            if match is None:
                continue
            value = self.secrets.get(match.group(1))
            if value:
                keys[vendor.provider] = value
        return keys

    def vendor_keys(self) -> dict[str, str]:
        """厂商密钥（已解析）。`portico models probe` 与目录发现共用同一条路径。"""
        return self._resolve_vendor_keys()

    @staticmethod
    def _keep_list_path(config: KernelConfig) -> Path | None:
        """实测可用清单的位置：默认与 models.yaml 同目录。"""
        configured = (config.catalog.keep_list or "").strip()
        models_file = (
            Path(config.models_file).expanduser()
            if config.models_file is not None
            else None
        )
        if configured:
            candidate = Path(configured).expanduser()
            if not candidate.is_absolute():
                base = models_file.parent if models_file is not None else config.base_dir
                candidate = base / candidate
            return candidate
        if models_file is None:
            return None
        return models_file.parent / KEEP_LIST_FILENAME

    async def refresh_catalog(self) -> dict[str, Any]:
        """重新发现各厂商的型号：动态目录的核心动作。"""
        self._vendor_keys = self._resolve_vendor_keys()
        await self.catalog.discover(self.config.vendors, keys=self._vendor_keys)
        return self.catalog_snapshot()

    def catalog_snapshot(self) -> dict[str, Any]:
        """当前目录的快照（已按 chat_only 与实测清单裁剪）。"""
        payload: dict[str, Any] = {
            "vendors": [v.to_dict() for v in self.catalog.vendors]
        }
        info = self.catalog.keep_list_info()
        if info is not None:
            payload["keep_list"] = info
        return payload

    async def shutdown(self) -> None:
        await self.plugins.stop_all()
        await self.drain()
        self.started = False

    def attach_app(self, app: Any) -> None:
        self.app = app

    def track(self, task: asyncio.Task[Any]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        await self.events.drain()

    # ---------- 调度入口（供端点插件使用） ----------

    def stream_chat(self, req: CanonicalRequest, rc: RequestContext) -> AsyncIterator[StreamEvent]:
        """返回语义事件流。

        直接返回管线生成器（不再包一层），这样调用方关闭它时上游请求一定会被取消。
        """
        return self.pipeline.stream(req, rc)

    async def complete_chat(self, req: CanonicalRequest, rc: RequestContext) -> CanonicalResponse:
        return await self.pipeline.complete(req, rc)

    # ---------- 插件管理 ----------

    async def _on_trip(self, plugin_id: str, reason: str) -> None:
        self.logger.error("插件 %s 被熔断：%s", plugin_id, reason)
        await self.events.publish(
            "plugin.error", {"plugin_id": plugin_id, "error": reason, "phase": "circuit_breaker"}
        )
        try:
            await self.plugins.disable(plugin_id, force=True, reason=f"熔断：{reason}")
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("熔断后停用插件 %s 失败：%s", plugin_id, exc)

    async def enable_plugin(self, plugin_id: str) -> dict[str, Any]:
        record = await self.plugins.start(plugin_id)
        if record.state.value != "active":
            raise Conflict(f"插件 {plugin_id} 启动失败：{record.error}")
        return self._info(record)

    async def disable_plugin(self, plugin_id: str, *, force: bool = False) -> dict[str, Any]:
        record = await self.plugins.disable(plugin_id, force=force)
        return self._info(record)

    async def reload_plugin(self, plugin_id: str) -> dict[str, Any]:
        """重载插件：停用后重新启用，重跑 setup。

        setup 里会重新解析密钥，所以改完密钥文件不用重启网关，重载一次即可生效。
        依赖该插件的其它插件会被级联停用，重载后不会自动恢复。
        """
        await self.plugins.disable(plugin_id, force=True, reason="重载")
        record = await self.plugins.start(plugin_id)
        if record.state.value != "active":
            raise Conflict(f"插件 {plugin_id} 重载失败：{record.error}")
        return self._info(record)

    def reload_models(self) -> dict[str, Any]:
        """重读模型注册表：改完 models.yaml 不用重启网关。"""
        self.registry.reload()
        return self.registry.describe()

    # ---------- 配置平面 ----------

    def settings(self) -> SettingsWriter:
        """三个 YAML（+ budgets.yaml）的唯一写入口（懒建）。"""
        if self._settings is None:
            path = self.config_path or os.environ.get("PORTICO_CONFIG") or Path(
                "~/.portico/portico.yaml"
            )
            self._settings = SettingsWriter(
                config_path=path,
                models_path=self.config.models_file,
                secrets=self.secrets,
                secrets_path=self.config.base_dir / "secrets.yaml",
                budgets_path=self.config.budgets_path
                or Path(path).expanduser().parent / "budgets.yaml",
                logger=self.logger,
            )
        return self._settings

    async def apply_settings(self) -> dict[str, Any]:
        """让刚写进磁盘的配置生效。

        内核侧立即生效：厂商表、模型注册表、模型目录。
        `llm.litellm` 在 setup 时解析一次密钥与厂商表，所以要重载它；
        有插件硬依赖它时不重载（那会级联停用别人），只在结果里报告出来。
        """
        fresh = load_config(self.config_path) if self.config_path else load_config()
        self.config.vendors = fresh.vendors
        # agent 段在插件 setup 时被读取（沙箱开关 / skills 目录 / helper 路径），也一并换新
        self.config.agent = fresh.agent
        # 插件段同理：设置页写的 plugins.<id>.config 要让插件重新读到（见 reload 列表）
        self.config.plugins = fresh.plugins
        # 价目表覆盖写在 budgets.yaml：它的位置可能刚被配置改过，跟着换新
        self.config.budgets_file = fresh.budgets_file
        # 配置文件位置决定 budgets.yaml 的默认落点（同目录），也要跟着换
        if fresh.source_path is not None:
            self.config.source_path = fresh.source_path
        # 写入器缓存了 budgets 路径：配置变了就重建，别把价写回旧文件
        self._settings = None
        self.registry.load(self.config.models_file)
        await self.refresh_catalog()

        reloaded: list[str] = []
        skipped: list[str] = []
        # 读 agent 配置的插件：工具执行器（沙箱/helper）与技能（目录）；
        # meter.sqlite 在 setup 时解析价目表与币种，改价后必须重载才会生效。
        for plugin_id in ("llm.litellm", "tools.code", "skills.ade", "tools.web", "meter.sqlite"):
            if not self.plugins.is_active(plugin_id):
                continue
            if self.plugins.hard_dependents(plugin_id):
                skipped.append(f"{plugin_id}：有插件硬依赖它，重载会级联停用，请重启网关")
                continue
            try:
                await self.reload_plugin(plugin_id)
                reloaded.append(plugin_id)
            except Exception as exc:  # noqa: BLE001 - 生效失败要如实报告，不能打断写入结果
                skipped.append(f"{plugin_id}：{exc}")
        return {
            "vendors": len(self.config.vendors),
            "aliases": self.registry.aliases(),
            "reloaded": reloaded,
            "skipped": skipped,
        }

    def _info(self, record: Any) -> dict[str, Any]:
        return next(i for i in self.plugins.infos() if i["id"] == record.manifest.id)

    def plugin_infos(self) -> list[dict[str, Any]]:
        return self.plugins.infos()

    # ---------- 端点挂载 ----------

    def _require_app(self) -> Any:
        if self.app is None:
            raise RuntimeError("内核尚未绑定 ASGI 应用")
        return self.app

    def mount_endpoint(self, plugin_id: str, prefix: str, router: Any) -> None:
        app = self._require_app()
        before = len(app.router.routes)
        app.include_router(router, prefix=prefix)
        self._mounted.setdefault(plugin_id, []).extend(app.router.routes[before:])

    def mount_asgi(self, plugin_id: str, path: str, asgi_app: Any, *, name: str | None = None) -> None:
        app = self._require_app()
        before = len(app.router.routes)
        app.mount(path, app=asgi_app, name=name)
        self._mounted.setdefault(plugin_id, []).extend(app.router.routes[before:])

    def unmount_endpoint(self, plugin_id: str) -> None:
        added = self._mounted.pop(plugin_id, [])
        if not added or self.app is None:
            return
        self.app.router.routes = [r for r in self.app.router.routes if not any(r is x for x in added)]
