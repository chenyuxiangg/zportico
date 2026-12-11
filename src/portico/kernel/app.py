"""ASGI 应用装配。"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from .. import __version__
from .auth import AuthMiddleware
from .config import KernelConfig, load_config
from .kernel import Kernel


def create_app(
    config: KernelConfig | None = None,
    *,
    config_path: str | Path | None = None,
    kernel: Kernel | None = None,
) -> FastAPI:
    kernel = kernel or Kernel(config or load_config(config_path), config_path=config_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await kernel.startup(app)
        try:
            yield
        finally:
            await kernel.shutdown()

    app = FastAPI(
        title="Portico",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    app.state.kernel = kernel
    # 密码由 PORTICO_AUTH_PASSWORD 提供；未设置时中间件直接放行。
    app.add_middleware(AuthMiddleware)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, Any]:
        states: dict[str, int] = {}
        for info in kernel.plugin_infos():
            states[info["state"]] = states.get(info["state"], 0) + 1
        return {"status": "ok", "version": __version__, "started": kernel.started, "plugins": states}

    return app
