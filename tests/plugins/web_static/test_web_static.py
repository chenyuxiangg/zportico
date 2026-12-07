from __future__ import annotations

from pathlib import Path

import httpx

from portico.kernel.app import create_app
from portico.kernel.harness import PluginHarness
from portico.kernel.plugins import PluginState

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "web_static"

INDEX_HTML = "<!doctype html><html><head><title>Portico</title></head><body><h1>前端</h1></body></html>"


def _harness(tmp_path: Path) -> PluginHarness:
    """根目录指向临时目录，web.dist 用相对路径 web/dist 落在临时目录里。"""
    return PluginHarness(root=tmp_path, config_overrides={"web": {"dist": "web/dist"}})


def _make_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "web" / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    assets = dist / "assets"
    assets.mkdir(exist_ok=True)
    (assets / "index.js").write_text("console.log('portico')", encoding="utf-8")
    return dist


async def test_dist_is_mounted_at_root(tmp_path):
    _make_dist(tmp_path)
    h = _harness(tmp_path)
    h.register_fakes()
    app = create_app(kernel=h.kernel)

    async with app.router.lifespan_context(app):
        record = await h.load(PLUGIN_DIR)
        assert record.state is PluginState.ACTIVE

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.get("/")
            assert res.status_code == 200
            assert "前端" in res.text

            asset = await client.get("/assets/index.js")
            assert asset.status_code == 200
            assert "portico" in asset.text
    await h.stop()


async def test_spa_fallback_for_deep_links(tmp_path):
    _make_dist(tmp_path)
    h = _harness(tmp_path)
    h.register_fakes()
    app = create_app(kernel=h.kernel)

    async with app.router.lifespan_context(app):
        await h.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.get("/sessions/abc")
            assert res.status_code == 200
            assert "前端" in res.text

            # 静态资源缺失时不回退成 HTML
            missing = await client.get("/assets/nope.js")
            assert missing.status_code == 404
    await h.stop()


async def test_missing_dist_keeps_plugin_active(tmp_path):
    """产物目录不存在时插件照常 active，API 仍然可用。"""
    h = _harness(tmp_path)
    h.register_fakes()
    app = create_app(kernel=h.kernel)

    async with app.router.lifespan_context(app):
        record = await h.load(PLUGIN_DIR)
        assert record.state is PluginState.ACTIVE
        assert record.error is None

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health = await client.get("/healthz")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            # 没有静态资源，根路径 404
            assert (await client.get("/")).status_code == 404
    await h.stop()


async def test_disabling_plugin_removes_static_mount(tmp_path):
    """停用插件后静态资源消失，主链路（/healthz）不受影响。"""
    _make_dist(tmp_path)
    h = _harness(tmp_path)
    h.register_fakes()
    app = create_app(kernel=h.kernel)

    async with app.router.lifespan_context(app):
        await h.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/")).status_code == 200

            await h.kernel.disable_plugin("web.static")
            assert (await client.get("/")).status_code == 404
            assert (await client.get("/healthz")).status_code == 200
    await h.stop()


async def test_endpoint_capability_is_registered(tmp_path):
    _make_dist(tmp_path)
    h = _harness(tmp_path)
    h.register_fakes()
    app = create_app(kernel=h.kernel)

    async with app.router.lifespan_context(app):
        await h.load(PLUGIN_DIR)
        impl = h.kernel.capabilities.get_from("web.static", "endpoint")
        assert impl is not None
        assert impl.mounted is True
        assert impl.dist is not None and impl.dist.is_dir()
    await h.stop()
