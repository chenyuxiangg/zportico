"""进程内事件总线。

需要"某件事发生之后做点什么"的能力一律订阅事件，而不是插件之间互相持有引用，
这样关掉任何一个订阅者都不会让别的插件报错。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass
from fnmatch import fnmatch
from typing import Any


@dataclass
class Subscription:
    pattern: str
    handler: Callable[..., Any]
    plugin_id: str | None = None


class EventBus:
    def __init__(self, logger: logging.Logger | None = None) -> None:
        self._subs: list[Subscription] = []
        self._logger = logger or logging.getLogger("portico")
        self._tasks: set[asyncio.Task[Any]] = set()

    def subscribe(self, pattern: str, handler: Callable[..., Any], *, plugin_id: str | None = None) -> Subscription:
        sub = Subscription(pattern=pattern, handler=handler, plugin_id=plugin_id)
        self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        if sub in self._subs:
            self._subs.remove(sub)

    def unsubscribe_plugin(self, plugin_id: str) -> None:
        self._subs = [s for s in self._subs if s.plugin_id != plugin_id]

    def subscribers(self, name: str) -> list[Subscription]:
        return [s for s in self._subs if s.pattern == "*" or fnmatch(name, s.pattern)]

    async def publish(self, name: str, payload: dict[str, Any] | None = None) -> None:
        """并发通知所有订阅者；订阅者抛错只记日志，不影响发布者。"""
        data = payload or {}
        subs = self.subscribers(name)
        if not subs:
            return
        results = await asyncio.gather(*(self._call(s, name, data) for s in subs), return_exceptions=True)
        for sub, result in zip(subs, results, strict=True):
            if isinstance(result, BaseException):
                self._logger.warning("事件 %s 的订阅者 %s 抛错：%s", name, sub.plugin_id or sub.handler, result)

    def publish_nowait(self, name: str, payload: dict[str, Any] | None = None) -> None:
        task = asyncio.create_task(self.publish(name, payload))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    @staticmethod
    async def _call(sub: Subscription, name: str, payload: dict[str, Any]) -> Any:
        result = sub.handler(name, payload)
        if inspect.isawaitable(result):
            return await result
        return result
