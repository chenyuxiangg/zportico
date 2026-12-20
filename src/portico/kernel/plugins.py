"""插件管理器：发现、校验、拓扑排序、启停。

生命周期：discovered → validated → loaded → started → active ⇄ disabled ｜ failed

能力级启停不需要重启：停用时内核调用插件的 `teardown`，并注销它登记的
能力、钩子、路由与事件订阅；连接、定时器与后台任务由插件自己的 teardown 释放。
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import inspect
import logging
import re
import sys
import tomllib
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import pluggy
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .capabilities import CapabilityRegistry
from .context import PluginContext, ScopedCapabilities, ScopedEvents
from .errors import Conflict, ManifestError, NotFound, PluginLoadError
from .events import EventBus
from .fs import ScopedFS
from .hooks import DEFAULT_PRIORITY, HOOK_METAS, HookImpl, HookPipeline, HookRelay, KernelHooks
from .http import build_http_client
from .secrets import ScopedSecrets, SecretStore
from .storage import StorageFactory

KERNEL_API = "1"
_ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$")
_PERM_RE = re.compile(
    r"^(storage:(sqlite|vectors|duckdb)|secrets:read|network:(none|egress)|fs\.(read|write):.+|process:spawn)$"
)


class PluginState(StrEnum):
    DISCOVERED = "discovered"
    VALIDATED = "validated"
    LOADED = "loaded"
    STARTED = "started"
    ACTIVE = "active"
    DISABLED = "disabled"
    FAILED = "failed"


class HookDecl(BaseModel):
    model_config = ConfigDict(extra="forbid")

    priority: int | None = None
    fail: Literal["open", "closed"] | None = None
    timeout_ms: int | None = None


class PluginManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str = ""
    version: str = "0.0.0"
    api: str = "1"
    entry: str
    provides: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    depends: list[str] = Field(default_factory=list)
    optional: list[str] = Field(default_factory=list)
    isolation: Literal["inproc", "subprocess", "remote"] = "inproc"
    permissions: list[str] = Field(default_factory=list)
    secrets: list[str] = Field(default_factory=list)
    egress: list[str] = Field(default_factory=list)
    hooks: dict[str, HookDecl] = Field(default_factory=dict)


def load_manifest(path: Path) -> PluginManifest:
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ManifestError(f"清单 {path} 无法解析：{exc}") from exc
    raw = dict(data.get("plugin") or {})
    raw["hooks"] = data.get("hooks") or {}
    try:
        return PluginManifest.model_validate(raw)
    except ValidationError as exc:
        raise ManifestError(f"清单 {path} 校验失败：{exc}") from exc


@dataclass
class PluginRecord:
    manifest: PluginManifest
    dir: Path
    state: PluginState = PluginState.DISCOVERED
    instance: Any | None = None
    ctx: PluginContext | None = None
    relay: Any | None = None
    provided: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    invalid: bool = False
    setup_done: bool = False


def affected_plugin_ids(
    changed_paths: list[str], infos: list[dict[str, Any]], repo: Path
) -> list[str]:
    """合并后要重载哪些插件：改动文件落在某个已启用插件目录下。

    `changed_paths` 相对仓库根；插件 `source` 是绝对目录，先换算成相对路径
    再比前缀，避免同名前缀误判。
    """
    out: list[str] = []
    for info in infos:
        if info.get("state") != "active":
            continue
        source = info.get("source")
        if not source:
            continue
        try:
            relative = Path(str(source)).resolve().relative_to(repo.resolve())
        except ValueError:
            continue
        prefix = relative.as_posix().rstrip("/") + "/"
        if any(str(path).startswith(prefix) for path in changed_paths):
            out.append(str(info.get("id")))
    return out


class PluginManager:
    def __init__(
        self,
        config: Any,
        *,
        pm: pluggy.PluginManager,
        hooks: HookPipeline,
        capabilities: CapabilityRegistry,
        events: EventBus,
        storage: StorageFactory,
        secrets: SecretStore,
        runtime: Any,
        logger: logging.Logger,
    ) -> None:
        self._config = config
        self._pm = pm
        self._hooks = hooks
        self._capabilities = capabilities
        self._events = events
        self._storage = storage
        self._secrets = secrets
        self._runtime = runtime
        self._logger = logger
        self._records: dict[str, PluginRecord] = {}
        self._order: list[str] = []

    # ---------- 发现与校验 ----------

    def plugin_dirs(self, extra: list[Path] | None = None) -> list[Path]:
        return [self._config.root_path("plugins"), *self._config.plugins_dirs, *(extra or [])]

    def discover(self, extra_dirs: list[Path] | None = None) -> None:
        for base in self.plugin_dirs(extra_dirs):
            base = Path(base).expanduser()
            if not base.is_dir():
                continue
            for manifest_path in sorted(base.glob("*/plugin.toml")):
                try:
                    manifest = load_manifest(manifest_path)
                except ManifestError as exc:
                    self._logger.error("跳过无法读取的清单：%s", exc)
                    continue
                self.add(manifest, manifest_path.parent)

    def add(self, manifest: PluginManifest, directory: Path) -> PluginRecord:
        if manifest.id in self._records:
            raise ManifestError(f"插件 id 重复：{manifest.id}")
        record = PluginRecord(manifest=manifest, dir=Path(directory))
        self._records[manifest.id] = record
        return record

    def records(self) -> list[PluginRecord]:
        return sorted(self._records.values(), key=lambda r: r.manifest.id)

    def get(self, plugin_id: str) -> PluginRecord:
        record = self._records.get(plugin_id)
        if record is None:
            raise NotFound(f"未知插件：{plugin_id}")
        return record

    def is_active(self, plugin_id: str) -> bool:
        record = self._records.get(plugin_id)
        return record is not None and record.state == PluginState.ACTIVE

    def _fail(self, record: PluginRecord, message: str) -> None:
        record.state = PluginState.FAILED
        record.invalid = True
        record.error = message
        self._logger.error("插件 %s 校验失败：%s", record.manifest.id, message)

    def _validate_manifest(self, manifest: PluginManifest) -> None:
        pid = manifest.id
        if manifest.api != KERNEL_API:
            raise ManifestError(
                f"插件 {pid} 声明的内核 API 版本 {manifest.api} 与内核 {KERNEL_API} 不兼容"
            )
        if not _ID_RE.match(pid):
            raise ManifestError(f"插件 id 非法：{pid}（应形如 domain.name）")
        module, _, class_name = manifest.entry.partition(":")
        if not module or not class_name:
            raise ManifestError(f"插件 {pid} 的 entry 必须是 '模块名:类名'")
        if manifest.isolation != "inproc":
            raise ManifestError(
                f"插件 {pid} 的隔离级别 {manifest.isolation} 暂未支持（计划在 M5 补齐）"
            )
        for name in manifest.hooks:
            if name not in HOOK_METAS:
                raise ManifestError(f"插件 {pid} 声明了未知钩子 {name}")
        for perm in manifest.permissions:
            if not _PERM_RE.match(perm):
                raise ManifestError(f"插件 {pid} 的权限声明非法：{perm}")
        if "network:none" in manifest.permissions and "network:egress" in manifest.permissions:
            raise ManifestError(f"插件 {pid} 不能同时声明 network:none 与 network:egress")
        if "network:egress" in manifest.permissions and not manifest.egress:
            raise ManifestError(f"插件 {pid} 声明 network:egress 时必须给出 egress 域名白名单")
        if "secrets:read" in manifest.permissions and not manifest.secrets:
            raise ManifestError(f"插件 {pid} 声明 secrets:read 时必须在 secrets 列出密钥名")

    def validate(self) -> None:
        for record in self._records.values():
            if record.state in (PluginState.ACTIVE, PluginState.STARTED):
                continue  # 已启动的插件不重新校验，避免重复注册钩子
            try:
                self._validate_manifest(record.manifest)
                record.state = PluginState.VALIDATED
            except ManifestError as exc:
                self._fail(record, str(exc))
        self._order = self._build_order()

    def _build_order(self) -> list[str]:
        valid = {pid: rec for pid, rec in self._records.items() if not rec.invalid}
        providers: dict[str, list[str]] = {}
        for pid, rec in valid.items():
            for cap in rec.manifest.provides:
                providers.setdefault(cap, []).append(pid)
        edges: dict[str, set[str]] = {pid: set() for pid in valid}
        for pid, rec in valid.items():
            deps = set(rec.manifest.depends) | {d for d in rec.manifest.optional if d in valid}
            for cap in rec.manifest.requires:
                bound = self._config.capabilities.get(cap)
                if bound:
                    deps.add(bound)
                else:
                    deps.update(providers.get(cap, []))
            deps.discard(pid)
            for dep in deps:
                if dep not in valid:
                    self._fail(rec, f"依赖未知或无效的插件：{dep}")
                    continue
                edges[dep].add(pid)
        indegree = {pid: 0 for pid in valid}
        for dependents in edges.values():
            for pid in dependents:
                indegree[pid] += 1
        ready = sorted(pid for pid, n in indegree.items() if n == 0)
        order: list[str] = []
        while ready:
            pid = ready.pop(0)
            order.append(pid)
            for nxt in sorted(edges[pid]):
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    ready.append(nxt)
                    ready.sort()
        if len(order) != len(valid):
            cycle = sorted(set(valid) - set(order))
            for pid in cycle:
                self._fail(valid[pid], f"插件依赖存在环：{cycle}")
            order.extend(cycle)
        return order

    # ---------- 加载与启动 ----------

    def _import_module(self, record: PluginRecord, module_name: str) -> Any:
        rel = Path(*module_name.split("."))
        for path in (record.dir / f"{rel}.py", record.dir / rel / "__init__.py"):
            if not path.exists():
                continue
            spec = importlib.util.spec_from_file_location(module_name, path)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            if str(record.dir) not in sys.path:
                sys.path.insert(0, str(record.dir))
            try:
                spec.loader.exec_module(module)
            except Exception as exc:
                sys.modules.pop(module_name, None)
                raise PluginLoadError(
                    f"插件 {record.manifest.id} 的入口模块导入失败：{exc}"
                ) from exc
            return module
        try:
            return importlib.import_module(module_name)
        except Exception as exc:
            raise PluginLoadError(f"插件 {record.manifest.id} 的入口模块导入失败：{exc}") from exc

    def _instantiate(self, record: PluginRecord) -> Any:
        module_name, _, class_name = record.manifest.entry.partition(":")
        module = self._import_module(record, module_name)
        cls = getattr(module, class_name, None)
        if cls is None or not inspect.isclass(cls):
            raise PluginLoadError(f"插件 {record.manifest.id} 的入口类 {class_name} 不存在")
        try:
            return cls()
        except Exception as exc:
            raise PluginLoadError(f"插件 {record.manifest.id} 的入口类实例化失败：{exc}") from exc

    def _collect_hooks(self, record: PluginRecord) -> dict[str, HookImpl]:
        manifest = record.manifest
        impls: dict[str, HookImpl] = {}
        for attr in dir(record.instance):
            if attr.startswith("_"):
                continue
            try:
                fn = getattr(record.instance, attr, None)
            except Exception:  # noqa: BLE001  属性访问副作用不应影响加载
                continue
            spec = getattr(fn, "__portico_hook__", None)
            if spec is None:
                continue
            if not inspect.iscoroutinefunction(fn):
                raise ManifestError(f"插件 {manifest.id} 的钩子 {spec.name} 必须是 async 方法")
            meta = HOOK_METAS[spec.name]
            impl = HookImpl(
                plugin_id=manifest.id,
                name=spec.name,
                fn=fn,
                priority=spec.priority if spec.priority is not None else DEFAULT_PRIORITY,
                fail=spec.fail or meta.default_fail,
                timeout_ms=spec.timeout_ms
                if spec.timeout_ms is not None
                else meta.default_timeout_ms,
            )
            decl = manifest.hooks.get(spec.name)
            if decl is not None:
                if decl.priority is not None:
                    impl.priority = decl.priority
                if decl.fail is not None:
                    impl.fail = decl.fail
                if decl.timeout_ms is not None:
                    impl.timeout_ms = decl.timeout_ms
            impls[spec.name] = impl
        declared, implemented = set(manifest.hooks), set(impls)
        if declared != implemented:
            raise ManifestError(
                f"插件 {manifest.id} 的清单钩子 {sorted(declared)} 与代码实现的钩子 {sorted(implemented)} 不一致"
            )
        return impls

    def _build_context(self, record: PluginRecord) -> PluginContext:
        manifest = record.manifest
        raw = self._config.plugin_config(manifest.id)
        model = getattr(record.instance, "config_model", None)
        if model is not None:
            try:
                config: Any = model.model_validate(raw)
            except ValidationError as exc:
                raise PluginLoadError(f"插件 {manifest.id} 的配置非法：{exc}") from exc
        else:
            config = raw
        record.provided = {}
        perms = set(manifest.permissions)
        egress = list(manifest.egress) if "network:egress" in perms else []
        return PluginContext(
            plugin_id=manifest.id,
            config=config,
            capabilities=ScopedCapabilities(self._capabilities, manifest.id, record.provided),
            events=ScopedEvents(self._events, manifest.id),
            http=build_http_client(egress, plugin_id=manifest.id),
            fs=ScopedFS(
                data_dir=self._config.base_dir,
                # 权限形如 `fs.read:<路径>`：路径是第一个冒号之后的全部内容
                # （绝对路径里还会再出现冒号），不能按固定段数切。
                read=[Path(p.split(":", 1)[1]) for p in perms if p.startswith("fs.read:")],
                write=[Path(p.split(":", 1)[1]) for p in perms if p.startswith("fs.write:")],
                plugin_id=manifest.id,
            ),
            storage=self._storage,
            secrets=ScopedSecrets(
                self._secrets,
                set(manifest.secrets) if "secrets:read" in perms else set(),
                plugin_id=manifest.id,
                logger=self._logger,
            ),
            logger=logging.getLogger(f"portico.plugin.{manifest.id}"),
            data_dir=self._config.base_dir,
            runtime=self._runtime,
            system_prompt=getattr(self._runtime, "system_prompt", None),
        )

    def _missing_dependencies(self, record: PluginRecord) -> list[str]:
        missing = [dep for dep in record.manifest.depends if not self.is_active(dep)]
        missing += [
            f"能力 {cap}" for cap in record.manifest.requires if self._capabilities.get(cap) is None
        ]
        return missing

    async def start(self, plugin_id: str) -> PluginRecord:
        record = self.get(plugin_id)
        if record.state in (PluginState.ACTIVE, PluginState.STARTED):
            return record
        try:
            if record.invalid:
                raise PluginLoadError(record.error or "清单校验未通过")
            missing = self._missing_dependencies(record)
            if missing:
                raise PluginLoadError(f"依赖未就绪：{missing}")
            record.state = PluginState.LOADED
            record.instance = self._instantiate(record)
            record.ctx = self._build_context(record)
            await asyncio.wait_for(
                record.instance.setup(record.ctx), timeout=self._config.setup_timeout_s
            )
            record.setup_done = True
            unprovided = [cap for cap in record.manifest.provides if cap not in record.provided]
            if unprovided:
                raise PluginLoadError(f"清单声明的能力没有在 setup 中注册：{unprovided}")
            record.relay = HookRelay(plugin_id, self._collect_hooks(record))
            self._pm.register(record.relay, name=plugin_id)
            record.state = PluginState.STARTED
            await self._hooks.call_plugin(plugin_id, "on_startup")
            record.state = PluginState.ACTIVE
            record.error = None
        except Exception as exc:  # noqa: BLE001
            await self._release(record, teardown=record.setup_done)
            record.state = PluginState.FAILED
            record.error = str(exc)
            self._logger.error("插件 %s 启动失败：%s", plugin_id, exc, exc_info=True)
            await self._events.publish(
                "plugin.error", {"plugin_id": plugin_id, "error": str(exc), "phase": "startup"}
            )
        await self._events.publish(
            "plugin.state_changed", {"plugin_id": plugin_id, "state": record.state.value}
        )
        return record

    async def start_all(self) -> None:
        for plugin_id in self._order:
            record = self._records[plugin_id]
            if record.invalid:
                continue
            if not self._config.plugin_enabled(plugin_id):
                record.state = PluginState.DISABLED
                record.error = "配置中已禁用"
                continue
            await self.start(plugin_id)

    # ---------- 停用与回收 ----------

    async def _release(self, record: PluginRecord, *, teardown: bool) -> None:
        plugin_id = record.manifest.id
        if record.relay is not None:
            try:
                self._pm.unregister(record.relay)
            except Exception:  # noqa: BLE001
                self._logger.debug("插件 %s 的钩子未注册，无需注销", plugin_id)
            record.relay = None
        if teardown and record.instance is not None:
            try:
                await asyncio.wait_for(
                    record.instance.teardown(), timeout=self._config.setup_timeout_s
                )
            except Exception as exc:  # noqa: BLE001
                self._logger.warning("插件 %s 的 teardown 失败：%s", plugin_id, exc)
        self._capabilities.revoke_plugin(plugin_id)
        # 插件注册的提示词 section 属于它自己：停用后要一起摘掉，否则重载时
        # 同名 section 会撞车（setup 里的注册只能失败），旧正文也会一直留在提示词里。
        prompt = getattr(self._runtime, "system_prompt", None)
        if prompt is not None:
            try:
                prompt.drop_source(plugin_id)
            except Exception as exc:  # noqa: BLE001 - 摘 section 失败不该拖垮停用
                self._logger.warning("插件 %s 的提示词 section 清理失败：%s", plugin_id, exc)
        self._events.unsubscribe_plugin(plugin_id)
        try:
            self._runtime.unmount_endpoint(plugin_id)
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("插件 %s 的路由卸载失败：%s", plugin_id, exc)
        if record.ctx is not None:
            try:
                await record.ctx.http.aclose()
            except Exception:  # noqa: BLE001
                pass
        record.instance = None
        record.ctx = None
        record.provided = {}
        record.setup_done = False

    async def stop(self, plugin_id: str, *, reason: str = "disabled") -> PluginRecord:
        record = self.get(plugin_id)
        if record.state not in (PluginState.ACTIVE, PluginState.STARTED):
            return record
        try:
            await self._hooks.call_plugin(plugin_id, "on_shutdown")
        except Exception as exc:  # noqa: BLE001
            self._logger.warning("插件 %s 的 on_shutdown 失败：%s", plugin_id, exc)
        await self._release(record, teardown=True)
        record.state = PluginState.DISABLED
        record.error = None if reason == "disabled" else reason
        await self._events.publish(
            "plugin.state_changed",
            {"plugin_id": plugin_id, "state": record.state.value, "reason": reason},
        )
        return record

    def _hard_dependents(self, plugin_id: str) -> list[str]:
        out: list[str] = []
        for other in self._records.values():
            pid = other.manifest.id
            if pid == plugin_id or other.state != PluginState.ACTIVE:
                continue
            if plugin_id in other.manifest.depends:
                out.append(pid)
                continue
            for cap in other.manifest.requires:
                bound = self._config.capabilities.get(cap)
                providers = [b.plugin_id for b in self._capabilities.providers(cap)]
                if (bound == plugin_id) if bound else (providers == [plugin_id]):
                    out.append(pid)
                    break
        return out

    def hard_dependents(self, plugin_id: str) -> list[str]:
        """哪些插件硬依赖它：depends 里有它，或它独占提供了别人 requires 的能力。"""
        return self._hard_dependents(plugin_id)

    async def disable(
        self, plugin_id: str, *, force: bool = False, reason: str = "disabled"
    ) -> PluginRecord:
        self.get(plugin_id)  # 未知插件直接抛错
        dependents = self._hard_dependents(plugin_id)
        if dependents and not force:
            raise Conflict(f"插件 {plugin_id} 仍被 {dependents} 依赖；使用 force=true 级联停用")
        for dep in dependents:
            await self.disable(dep, force=True, reason=f"依赖的插件 {plugin_id} 已停用")
        return await self.stop(plugin_id, reason=reason)

    async def stop_all(self) -> None:
        for plugin_id in reversed(self._order):
            await self.stop(plugin_id, reason="shutdown")

    # ---------- 查询 ----------

    def infos(self) -> list[dict[str, Any]]:
        return [
            {
                "id": r.manifest.id,
                "name": r.manifest.name or r.manifest.id,
                "version": r.manifest.version,
                "state": r.state.value,
                "error": r.error,
                "provides": sorted(r.provided),
                "requires": r.manifest.requires,
                "depends": r.manifest.depends,
                "optional": r.manifest.optional,
                "hooks": sorted(r.manifest.hooks),
                "isolation": r.manifest.isolation,
                "permissions": r.manifest.permissions,
                "source": str(r.dir),
            }
            for r in self.records()
        ]

    def check(self) -> list[dict[str, Any]]:
        """静态校验：清单、入口导入、钩子签名、依赖与环。不启动插件。"""
        self.validate()
        results: list[dict[str, Any]] = []
        for record in self.records():
            item: dict[str, Any] = {
                "id": record.manifest.id,
                "ok": not record.invalid,
                "error": record.error,
            }
            if item["ok"]:
                try:
                    record.instance = self._instantiate(record)
                    relay = HookRelay(record.manifest.id, self._collect_hooks(record))
                    scratch = pluggy.PluginManager("portico")
                    scratch.add_hookspecs(KernelHooks)
                    scratch.register(relay, name=record.manifest.id)
                except Exception as exc:  # noqa: BLE001
                    item["ok"], item["error"] = False, str(exc)
                finally:
                    record.instance = None
            results.append(item)
        return results
