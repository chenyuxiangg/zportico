"""tools.web：web_search 多后端、web_fetch 的协议/SSRF/大小边界。"""

from __future__ import annotations

import json

import httpx
import pytest

from plugins.tools_web.portico_tools_web import Config, WebTools


def _tools(handler, **cfg) -> WebTools:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return WebTools(Config(**cfg), http=client)


class _Secrets:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def get(self, name: str) -> str | None:
        return self._values.get(name)


def test_tool_specs() -> None:
    tools = _tools(lambda request: httpx.Response(200, text=""))
    names = [spec.name for spec in tools.tools()]
    assert names == ["web_search", "web_fetch"]
    assert all(spec.requires_approval is False for spec in tools.tools())


async def test_fetch_rejects_non_http_scheme() -> None:
    tools = _tools(lambda request: httpx.Response(200, text=""))
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("web_fetch", {"url": "file:///etc/passwd"})
    assert "web_invalid_url" in str(excinfo.value)


async def test_fetch_rejects_embedded_credentials() -> None:
    tools = _tools(lambda request: httpx.Response(200, text=""))
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("web_fetch", {"url": "https://user:pass@example.com/"})
    assert "web_invalid_url" in str(excinfo.value)


async def test_fetch_blocks_loopback_by_default() -> None:
    tools = _tools(lambda request: httpx.Response(200, text="secret"))
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("web_fetch", {"url": "http://127.0.0.1:8787/api/v1/health"})
    assert "web_blocked_url" in str(excinfo.value)


async def test_fetch_blocks_private_dns(monkeypatch) -> None:
    import plugins.tools_web.portico_tools_web as module

    monkeypatch.setattr(
        module,
        "socket",
        type("S", (), {"getaddrinfo": staticmethod(lambda *a, **k: [(2, 1, 6, "", ("10.0.0.5", 80))]), "SOCK_STREAM": 1}),
    )
    tools = _tools(lambda request: httpx.Response(200, text="internal"))
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("web_fetch", {"url": "http://intranet.example/"})
    assert "web_blocked_url" in str(excinfo.value)


async def test_fetch_html_to_text() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://example.com/page"
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text="<html><body><h1>Title</h1><script>evil()</script><p>Hello <b>world</b></p></body></html>",
        )

    tools = _tools(handler, allow_private_hosts=True)
    result = await tools.execute("web_fetch", {"url": "https://example.com/page"})
    assert "外部不可信数据" in result.value
    assert "Title" in result.value
    assert "Hello world" in result.value
    assert "evil()" not in result.value
    assert result.meta["status_code"] == 200
    assert result.meta["truncated"] is False


async def test_fetch_rejects_binary() -> None:
    tools = _tools(
        lambda request: httpx.Response(
            200, headers={"content-type": "image/png"}, content=b"\x89PNG"
        ),
        allow_private_hosts=True,
    )
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("web_fetch", {"url": "https://example.com/a.png"})
    assert "web_unsupported_content_type" in str(excinfo.value)


async def test_fetch_truncates_to_byte_limit() -> None:
    payload = b"x" * 20_000
    tools = _tools(
        lambda request: httpx.Response(
            200, headers={"content-type": "text/plain"}, content=payload
        ),
        allow_private_hosts=True,
        max_fetch_bytes=16_384,
    )
    result = await tools.execute("web_fetch", {"url": "https://example.com/big"})
    assert result.meta["truncated"] is True


async def test_fetch_rejects_cross_origin_redirect() -> None:
    tools = _tools(
        lambda request: httpx.Response(302, headers={"location": "https://b.example/x"}),
        allow_private_hosts=True,
    )
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("web_fetch", {"url": "https://a.example/x"})
    assert "web_redirect_blocked" in str(excinfo.value)


async def test_fetch_follows_same_origin_redirect() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://a.example/start":
            return httpx.Response(302, headers={"location": "/final"})
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="done")

    tools = _tools(handler, allow_private_hosts=True)
    result = await tools.execute("web_fetch", {"url": "https://a.example/start"})
    assert result.meta["url"] == "https://a.example/final"
    assert "done" in result.value


async def test_search_explicit_provider_requires_key() -> None:
    tools = _tools(lambda request: httpx.Response(200, json={}), search_provider="tavily")
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("web_search", {"queries": ["hello"]})
    assert "web_search_unconfigured" in str(excinfo.value)


async def test_search_tavily_merges_and_dedupes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.tavily.com"
        return httpx.Response(
            200,
            json={
                "results": [
                    {"url": "https://a.example/1", "title": "A1", "content": "a1"},
                    {"url": "https://dup.example/1", "title": "Dup", "content": "dup"},
                ]
            },
        )

    tools = WebTools(
        Config(search_provider="tavily", max_results=3),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        secrets=_Secrets({"tavily_api_key": "k"}),
    )
    result = await tools.execute("web_search", {"queries": ["one", "two"]})
    assert result.meta["provider"] == "tavily"
    # 两个查询返回同一批 URL，去重后只剩 2 条
    assert result.meta["sources"] == 2
    assert result.meta["urls"] == ["https://a.example/1", "https://dup.example/1"]
    assert "外部不可信数据" in result.value


async def test_search_auto_falls_back_to_duckduckgo() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "html.duckduckgo.com"
        body = (
            '<a rel="nofollow" class="result__a" '
            'href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa&amp;rut=x">Example A</a>'
            '<div class="result__snippet">Snippet <b>A</b></div>'
        )
        return httpx.Response(200, headers={"content-type": "text/html"}, text=body)

    tools = _tools(handler)
    result = await tools.execute("web_search", {"queries": ["example"]})
    assert result.meta["provider"] == "duckduckgo"
    assert result.meta["urls"] == ["https://example.com/a"]
    assert "Example A" in result.value


async def test_search_rejects_too_many_queries() -> None:
    tools = _tools(lambda request: httpx.Response(200, json={}), max_queries=2)
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("web_search", {"queries": ["a", "b", "c"]})
    assert "invalid_args" in str(excinfo.value)


async def test_plugin_registers_and_blocks_loopback(tmp_path) -> None:
    """插件走真实 kernel harness：工具注册成功，SSRF 拦截在运行时生效。"""
    from pathlib import Path

    from portico.kernel.harness import PluginHarness
    from portico.kernel.tooling import ToolCall

    repo = Path(__file__).resolve().parents[3]
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(repo / "plugins" / "tool_runtime")
        await harness.load(repo / "plugins" / "tools_web")
        runtime = harness.kernel.capabilities.require("tool_runtime")
        names = {spec.name for spec in runtime.list_tools()}
        assert {"web_search", "web_fetch"} <= names
        result = await runtime.execute(
            ToolCall(
                call_id="c1",
                name="web_fetch",
                arguments={"url": "http://127.0.0.1:8787/api/v1/health"},
            ),
            session_id="s1",
            context={"session_id": "s1"},
        )
        assert result.status == "error"
        assert "web_blocked_url" in result.output
    finally:
        await harness.stop()


async def test_fetch_follows_same_site_redirect() -> None:
    """裸域 → www / http→https 这类同站跳转要放行（volcengine.com → www.volcengine.com）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://volcengine.com/pricing":
            return httpx.Response(301, headers={"location": "https://www.volcengine.com/pricing?product=ark"})
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="price")

    tools = _tools(handler, allow_private_hosts=True)
    result = await tools.execute("web_fetch", {"url": "https://volcengine.com/pricing"})
    assert "price" in result.value
    assert result.meta["url"] == "https://www.volcengine.com/pricing?product=ark"


async def test_search_fails_fast_after_backend_timeout() -> None:
    """同一后端超时后，短时间内再调用直接报错，不再每次等满超时。"""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectTimeout("boom", request=request)

    tools = _tools(handler, allow_private_hosts=True, timeout_s=0.5)
    with pytest.raises(ValueError) as first:
        await tools.execute("web_search", {"queries": ["hello"]})
    assert "web_search_unavailable" in str(first.value)

    with pytest.raises(ValueError) as second:
        await tools.execute("web_search", {"queries": ["hello again"]})
    assert "web_search_unavailable" in str(second.value)
    # 第二次没有再打网络：只有第一次真正请求过
    assert calls["n"] == 1
    # 错误里要给出替代方案，模型才不会反复重试
    assert "web_fetch" in str(second.value)


async def test_search_deepseek_api_matches_dsh_contract() -> None:
    """DeepSeek Search API：POST {base}/search，body 与 DSH 一致，Bearer 鉴权。"""
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "results": [
                    {"url": "https://a.example/1", "title": "A", "snippet": "s1"},
                    {"url": "https://b.example/2", "title": "B", "snippet": "s2", "summary": "sum"},
                ]
            },
        )

    tools = WebTools(
        Config(search_provider="deepseek", max_results=2),
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        secrets=_Secrets({"deepseek_api_key": "sk-test"}),
    )
    result = await tools.execute("web_search", {"queries": ["火山方舟 价格"]})

    assert seen["url"] == "https://api.deepseek.com/v1/tools/search"
    assert seen["auth"] == "Bearer sk-test"
    # 每次查询至少取 3 条（合并后再按 max_results 截断），与其它后端同一规则
    assert seen["body"] == {"query": "火山方舟 价格", "count": 3, "need_content": False}
    assert result.meta["provider"] == "deepseek"
    assert "https://a.example/1" in result.value
    assert "sum" in result.value  # summary 优先当摘要


async def test_search_deepseek_requires_key() -> None:
    tools = WebTools(
        Config(search_provider="deepseek"),
        http=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))),
    )
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("web_search", {"queries": ["x"]})
    assert "web_search_unconfigured" in str(excinfo.value)
    assert "deepseek_api_key" in str(excinfo.value)


async def test_auto_prefers_deepseek_when_key_present(monkeypatch) -> None:
    """auto 顺序：SearXNG → Tavily → DeepSeek → Brave → Serper → DuckDuckGo。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    tools = WebTools(
        Config(search_provider="auto"),
        http=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"results": [{"url": "https://x.example", "title": "T", "snippet": "s"}]})
            )
        ),
    )
    result = await tools.execute("web_search", {"queries": ["x"]})
    assert result.meta["provider"] == "deepseek"
