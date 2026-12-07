"""钩子规格与执行管道。

Pluggy 负责钩子的发现与签名校验；执行顺序（优先级）、超时、失败策略与熔断
由 `HookPipeline` 统一控制，钩子返回值一律 await。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pluggy

from .errors import GatewayError, PluginError
from .types import CanonicalRequest, Deployment, RequestContext, StreamEvent

hookspec = pluggy.HookspecMarker("portico")
hookimpl = pluggy.HookimplMarker("portico")

DEFAULT_PRIORITY = 100


class _Drop:
    """`on_stream_event` 返回它表示丢弃该事件。"""

    _instance: _Drop | None = None

    def __new__(cls) -> _Drop:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "DROP"


DROP = _Drop()


@dataclass(frozen=True)
class HookMeta:
    default_timeout_ms: int | None = None
    default_fail: str = "open"  # open | closed
    firstresult: bool = False
    transform_arg: str | None = None  # 允许改写的参数名


HOOK_METAS: dict[str, HookMeta] = {
    "on_startup": HookMeta(default_timeout_ms=30000, default_fail="closed"),
    "on_shutdown": HookMeta(default_timeout_ms=10000, default_fail="open"),
    "on_request": HookMeta(default_timeout_ms=2000, default_fail="open"),
    "on_llm_pre": HookMeta(default_timeout_ms=300, default_fail="open", transform_arg="req"),
    "on_route": HookMeta(default_timeout_ms=200, default_fail="open", firstresult=True),
    "on_stream_event": HookMeta(default_timeout_ms=100, default_fail="open", transform_arg="ev"),
    "on_llm_post": HookMeta(default_timeout_ms=2000, default_fail="open"),
    "on_error": HookMeta(default_timeout_ms=1000, default_fail="open"),
}


class KernelHooks:
    """内核钩子规格。"""

    @hookspec
    async def on_startup(self) -> None: ...

    @hookspec
    async def on_shutdown(self) -> None: ...

    @hookspec
    async def on_request(self, rc: RequestContext) -> None: ...

    @hookspec
    async def on_llm_pre(self, req: CanonicalRequest) -> CanonicalRequest | None: ...

    @hookspec(firstresult=True)
    async def on_route(self, req: CanonicalRequest, candidates: list[Deployment]) -> Deployment | None: ...

    @hookspec
    async def on_stream_event(self, req: CanonicalRequest, ev: StreamEvent) -> StreamEvent | None: ...

    @hookspec
    async def on_llm_post(self, req: CanonicalRequest, resp: Any) -> None: ...

    @hookspec
    async def on_error(self, rc: RequestContext, err: GatewayError) -> None: ...


@dataclass
class HookImpl:
    plugin_id: str
    name: str
    fn: Callable[..., Awaitable[Any]]
    priority: int = DEFAULT_PRIORITY
    fail: str = "open"
    timeout_ms: int | None = None


def _make_hookimpl(impl: HookImpl) -> Callable[..., Any]:
    async def method(**kwargs: Any) -> Any:
        return await impl.fn(**kwargs)

    method.__name__ = impl.name
    method.__qualname__ = f"HookRelay.{impl.name}"
    # 让 Pluggy 按插件方法的真实签名做校验（参数名必须与钩子规格一致）
    method.__signature__ = inspect.signature(impl.fn)  # type: ignore[attr-defined]
    method.__portico_impl__ = impl  # type: ignore[attr-defined]
    hookimpl(method)
    return method


class HookRelay:
    """把一个插件实现的钩子方法包装成 Pluggy 可注册的 hookimpl。"""

    def __init__(self, plugin_id: str, impls: dict[str, HookImpl]) -> None:
        self.plugin_id = plugin_id
        for name, impl in impls.items():
            setattr(self, name, _make_hookimpl(impl))


class HookPipeline:
    """按优先级串行执行钩子，统一处理超时、失败策略与熔断。"""

    def __init__(
        self,
        pm: pluggy.PluginManager,
        *,
        logger: logging.Logger,
        fail_threshold: int = 5,
        on_trip: Callable[[str, str], Awaitable[None]] | None = None,
        timeouts: dict[str, int] | None = None,
    ) -> None:
        self._pm = pm
        self._logger = logger
        self._fail_threshold = fail_threshold
        self._on_trip = on_trip
        self._timeouts = timeouts or {}
        self._failures: dict[str, int] = {}
        self._is_active: Callable[[str], bool] = lambda _pid: True

    def bind(self, *, is_active: Callable[[str], bool]) -> None:
        self._is_active = is_active

    def impls(self, name: str) -> list[HookImpl]:
        caller = getattr(self._pm.hook, name, None)
        if caller is None:
            return []
        out: list[HookImpl] = []
        for hook_impl in caller.get_hookimpls():
            impl = getattr(hook_impl.function, "__portico_impl__", None)
            if isinstance(impl, HookImpl):
                out.append(impl)
        out.sort(key=lambda i: (i.priority, i.plugin_id))
        return out

    async def _invoke(self, impl: HookImpl, kwargs: dict[str, Any]) -> Any:
        coro = impl.fn(**kwargs)
        timeout = impl.timeout_ms if impl.timeout_ms is not None else self._timeouts.get(impl.name)
        if timeout:
            return await asyncio.wait_for(coro, timeout / 1000)
        return await coro

    async def _on_failure(self, impl: HookImpl, exc: Exception) -> None:
        count = self._failures.get(impl.plugin_id, 0) + 1
        self._failures[impl.plugin_id] = count
        self._logger.warning("插件 %s 的钩子 %s 失败：%s", impl.plugin_id, impl.name, exc)
        # fail-closed 的插件（鉴权、预算）不参与自动熔断，否则熔断后等于放行
        if impl.fail == "closed" or count < self._fail_threshold or self._on_trip is None:
            return
        self._failures[impl.plugin_id] = 0
        await self._on_trip(impl.plugin_id, f"连续失败 {count} 次（最近一次：{impl.name}: {exc}）")

    @staticmethod
    def _as_gateway_error(impl: HookImpl, exc: Exception) -> GatewayError:
        if isinstance(exc, GatewayError):
            return exc
        return PluginError(f"插件 {impl.plugin_id} 的 {impl.name} 钩子失败：{exc}")

    async def serial(self, name: str, **kwargs: Any) -> list[Any]:
        """按优先级串行执行全部实现；fail-open 的异常被吞掉并计数。"""
        results: list[Any] = []
        for impl in self.impls(name):
            if not self._is_active(impl.plugin_id):
                continue
            try:
                results.append(await self._invoke(impl, kwargs))
                self._failures.pop(impl.plugin_id, None)
            except Exception as exc:  # noqa: BLE001
                await self._on_failure(impl, exc)
                if impl.fail == "closed":
                    raise self._as_gateway_error(impl, exc) from exc
        return results

    async def transform(self, name: str, value: Any, **kwargs: Any) -> Any:
        """串行改写某个参数：返回新值则替换，返回 None 保持不变，返回 DROP 丢弃。"""
        arg = HOOK_METAS[name].transform_arg
        if arg is None:
            raise ValueError(f"钩子 {name} 不是可改写钩子")
        for impl in self.impls(name):
            if not self._is_active(impl.plugin_id):
                continue
            call = {**kwargs, arg: value}
            try:
                result = await self._invoke(impl, call)
                self._failures.pop(impl.plugin_id, None)
            except Exception as exc:  # noqa: BLE001
                await self._on_failure(impl, exc)
                if impl.fail == "closed":
                    raise self._as_gateway_error(impl, exc) from exc
                continue
            if result is DROP:
                return DROP
            if result is not None:
                value = result
        return value

    async def first_result(self, name: str, **kwargs: Any) -> Any | None:
        """first-result：按优先级取第一个非 None 的返回值。"""
        for impl in self.impls(name):
            if not self._is_active(impl.plugin_id):
                continue
            try:
                result = await self._invoke(impl, kwargs)
                self._failures.pop(impl.plugin_id, None)
            except Exception as exc:  # noqa: BLE001
                await self._on_failure(impl, exc)
                if impl.fail == "closed":
                    raise self._as_gateway_error(impl, exc) from exc
                continue
            if result is not None:
                return result
        return None

    async def call_plugin(self, plugin_id: str, name: str, **kwargs: Any) -> Any:
        """只调用某个插件自己的钩子（on_startup / on_shutdown），异常原样抛出。"""
        for impl in self.impls(name):
            if impl.plugin_id == plugin_id:
                return await self._invoke(impl, kwargs)
        return None
