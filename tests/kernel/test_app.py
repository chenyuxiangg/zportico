from __future__ import annotations

import httpx
from helpers import write_plugin

from portico.kernel.app import create_app

ENDPOINT_CODE = """
from fastapi import APIRouter

from portico.sdk import PluginBase


class Plugin(PluginBase):
    async def setup(self, ctx):
        router = APIRouter()

        @router.get("/ping")
        async def ping():
            return {"pong": True}

        ctx.runtime.mount_endpoint(ctx.plugin_id, "/api/v1", router)
"""


async def test_endpoint_routes_mount_and_unmount(make_harness, plugins_dir):
    write_plugin(plugins_dir, "demo.api", code=ENDPOINT_CODE)
    h = make_harness()
    h.register_fakes()
    app = create_app(kernel=h.kernel)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health = (await client.get("/healthz")).json()
            assert health["status"] == "ok"
            assert health["plugins"]["active"] == 1
            assert (await client.get("/api/v1/ping")).json() == {"pong": True}

            await h.kernel.disable_plugin("demo.api")
            assert (await client.get("/api/v1/ping")).status_code == 404

            await h.kernel.enable_plugin("demo.api")
            assert (await client.get("/api/v1/ping")).json() == {"pong": True}
    await h.stop()
