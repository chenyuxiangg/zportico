"""web.static：同源托管前端构建产物。

产物目录由内核配置 `web.dist` 决定（默认 `web/dist`，相对仓库根）。
目录存在时把静态资源挂到 `/`，前端与 API 同源，不需要 CORS；
目录不存在时只记一条告警：插件照常 active，API 仍然可用。

挂载顺序：内核按插件 id 排序启动，`api.v1` 排在 `web.static` 之前，
它的路由先注册，因此不会被 `/` 的静态挂载遮住。
"""
from __future__ import annotations

import posixpath
from pathlib import Path
from typing import Any

from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles

from portico.sdk import PluginBase


class SPAFallback:
    """在 StaticFiles 之上补一层 SPA 回退。

    StaticFiles 的 html=True 只覆盖目录路径（`/` → index.html）；
    前端路由（`/sessions/abc`）这种深链接会 404，这里在 404 时回退到 index.html。
    带扩展名的路径（静态资源）不回退，避免把缺失的资源伪装成 HTML。
    """

    def __init__(self, static: StaticFiles, index: str = "index.html") -> None:
        self.static = static
        self.index = index

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.static(scope, receive, send)
            return
        try:
            await self.static(scope, receive, send)
        except HTTPException as exc:
            if exc.status_code != 404 or scope.get("method") not in ("GET", "HEAD"):
                raise
            if "." in posixpath.basename(scope.get("path", "")):
                raise
            response = await self.static.get_response(self.index, scope)
            await response(scope, receive, send)


class Plugin(PluginBase):
    """把 web/dist 挂到根路径。"""

    def __init__(self) -> None:
        super().__init__()
        self.dist: Path | None = None
        self.mounted = False
        self.asgi_app: SPAFallback | None = None

    async def setup(self, ctx: Any) -> None:
        config = ctx.runtime.config
        dist = Path(config.root_path(config.web.dist))
        self.dist = dist

        # 能力先注册：清单声明了 endpoint，setup 里必须真的注册，
        # 否则内核会把插件判为启动失败。dist 不在时也要保持 active（API 仍可用）。
        ctx.capabilities.provide("endpoint", self)

        if not dist.is_dir():
            ctx.logger.warning("没有找到前端产物目录 %s，跳过静态托管（API 不受影响）", dist)
            return

        static = StaticFiles(directory=dist, html=True)
        app = SPAFallback(static)
        ctx.runtime.mount_asgi(ctx.plugin_id, "/", app, name="web")
        self.asgi_app = app
        self.mounted = True
        ctx.logger.info("前端产物已挂载到 /：%s", dist)
