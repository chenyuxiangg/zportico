"""插件 SDK：`PluginBase` 与 `@hook` 装饰器。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class HookSpec:
    name: str
    priority: int | None = None
    fail: str | None = None
    timeout_ms: int | None = None


def hook(
    name: str,
    *,
    priority: int | None = None,
    fail: str | None = None,
    timeout_ms: int | None = None,
) -> Callable[..., Any]:
    """标记一个方法为钩子实现。

    `priority` / `fail` / `timeout_ms` 可在清单 `[hooks]` 段覆盖；
    清单声明的钩子集合必须与代码里标记的集合一致。
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        fn.__portico_hook__ = HookSpec(name=name, priority=priority, fail=fail, timeout_ms=timeout_ms)
        return fn

    return decorator


class PluginBase:
    """插件入口基类。

    清单里的 `entry = "模块名:Plugin"` 指向它的子类。
    """

    config_model: type[Any] | None = None

    async def setup(self, ctx: Any) -> None:
        """获取依赖、注册能力、订阅事件。失败则该插件置为 failed。"""

    async def teardown(self) -> None:
        """释放连接、定时器与后台任务。内核随后注销能力、路由与订阅。"""
