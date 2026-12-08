"""契约测试：用内核夹具加载插件，验证能力注册与端到端链路。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import litellm as litellm_module
import pytest

from portico.kernel.config import VendorConfig
from portico.kernel.harness import PluginHarness
from portico.kernel.plugins import PluginState, load_manifest
from portico.sdk import CanonicalRequest, ContentPart, Deployment, Item, RequestContext

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "llm_litellm"

MODELS_YAML = """
models:
  smart:
    - { provider: openai, model: gpt-4o-mini, priority: 1 }
routing:
  default: smart
"""


def write_models(tmp_path: Path) -> Path:
    path = tmp_path / "models.yaml"
    path.write_text(MODELS_YAML, encoding="utf-8")
    return path


def make_req(**kwargs: Any) -> CanonicalRequest:
    data: dict[str, Any] = {
        "id": "req_kernel",
        "trace_id": "trace_kernel",
        "model": "smart",
        "items": [Item(type="message", role="user", content=[ContentPart(type="text", text="你好")])],
    }
    data.update(kwargs)
    return CanonicalRequest(**data)


def make_rc() -> RequestContext:
    return RequestContext(request_id="req_kernel", trace_id="trace_kernel")


class FakeStream:
    """假的 litellm 流对象。"""

    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        self._chunks = list(chunks)
        self.closed = False

    def __aiter__(self) -> FakeStream:
        return self

    async def __anext__(self) -> dict[str, Any]:
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)

    async def aclose(self) -> None:
        self.closed = True


async def load_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **config: Any
) -> PluginHarness:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-secret-store")
    harness = PluginHarness(
        root=tmp_path,
        config_overrides={
            "secrets_backend": "env",
            "models_file": write_models(tmp_path),
        },
    )
    await harness.start()
    record = await harness.load(PLUGIN_DIR, config=config or None)
    assert record.state is PluginState.ACTIVE, record.error
    return harness


async def test_plugin_registers_llm_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await load_plugin(tmp_path, monkeypatch)
    try:
        impl = harness.kernel.capabilities.get_from("llm.litellm", "llm_provider")
        assert impl is not None
        assert impl.name == "litellm"

        caps = await impl.caps("gpt-4o")
        assert caps.streaming is True
        assert caps.context_window == 128000
    finally:
        await harness.stop()


async def test_secret_is_resolved_from_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await load_plugin(
        tmp_path, monkeypatch, api_keys={"openai": "${secret:OPENAI_API_KEY}"}
    )
    try:
        impl = harness.kernel.capabilities.get_from("llm.litellm", "llm_provider")
        req = make_req()
        req.deployment = Deployment(provider="openai", model="gpt-4o-mini")
        built = impl.build_kwargs(req, stream=False)
        assert built["api_key"] == "sk-from-secret-store"
    finally:
        await harness.stop()


async def test_missing_secret_skips_that_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """某个厂商的密钥没配时，插件要照常起来，只是这个厂商没有密钥可用。

    多厂商共存时，不能因为其中一个还没填密钥就让整个 llm.litellm 启动失败。
    """
    monkeypatch.delenv("MINIMAX_API_KEY", raising=False)
    harness = await load_plugin(
        tmp_path,
        monkeypatch,
        api_keys={
            "openai": "${secret:OPENAI_API_KEY}",
            "minimax": "${secret:MINIMAX_API_KEY}",
        },
    )
    try:
        impl = harness.kernel.capabilities.get_from("llm.litellm", "llm_provider")
        assert impl is not None
        # 配了密钥的厂商照常拿到密钥
        req = make_req()
        req.deployment = Deployment(provider="openai", model="gpt-4o-mini")
        assert impl.build_kwargs(req, stream=False)["api_key"] == "sk-from-secret-store"
        # 没配密钥的厂商不带 api_key，请求会在厂商侧报认证错误，而不是启动失败
        other = make_req()
        other.deployment = Deployment(provider="minimax", model="MiniMax-M3")
        assert "api_key" not in impl.build_kwargs(other, stream=False)
    finally:
        await harness.stop()


async def test_reload_plugin_picks_up_changed_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """改完密钥文件后重载插件，新密钥立刻生效，不必重启网关。"""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    secrets = data_dir / "secrets.yaml"
    secrets.write_text("OPENAI_API_KEY: sk-first-key\n", encoding="utf-8")
    harness = PluginHarness(
        root=tmp_path,
        data_dir=data_dir,
        config_overrides={
            "secrets_backend": "file",
            "models_file": write_models(tmp_path),
        },
    )
    await harness.start()
    try:
        record = await harness.load(
            PLUGIN_DIR, config={"api_keys": {"openai": "${secret:OPENAI_API_KEY}"}}
        )
        assert record.state is PluginState.ACTIVE
        req = make_req()
        req.deployment = Deployment(provider="openai", model="gpt-4o-mini")
        impl = harness.kernel.capabilities.get_from("llm.litellm", "llm_provider")
        assert impl.build_kwargs(req, stream=False)["api_key"] == "sk-first-key"

        # 改了密钥文件，重载后应该用新的那把
        secrets.write_text("OPENAI_API_KEY: sk-second-longer-key\n", encoding="utf-8")
        info = await harness.kernel.reload_plugin("llm.litellm")
        assert info["state"] == "active"
        reloaded = harness.kernel.capabilities.get_from("llm.litellm", "llm_provider")
        assert reloaded.build_kwargs(req, stream=False)["api_key"] == "sk-second-longer-key"
    finally:
        await harness.stop()


async def test_api_keys_come_from_the_vendor_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """厂商表是密钥的唯一事实来源：插件要能直接读到里面的密钥。"""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "secrets.yaml").write_text("OPENAI_API_KEY: sk-from-vendor-table\n", encoding="utf-8")
    harness = PluginHarness(
        root=tmp_path,
        data_dir=data_dir,
        config_overrides={
            "secrets_backend": "file",
            "models_file": write_models(tmp_path),
        },
    )
    # 内核配置里的厂商表
    harness.kernel.config.vendors = [
        VendorConfig(
            provider="openai",
            base_url="https://api.openai.com/v1",
            key="${secret:OPENAI_API_KEY}",
        )
    ]
    await harness.start()
    try:
        record = await harness.load(PLUGIN_DIR, config={})
        assert record.state is PluginState.ACTIVE
        req = make_req()
        req.deployment = Deployment(provider="openai", model="gpt-4o-mini")
        impl = harness.kernel.capabilities.get_from("llm.litellm", "llm_provider")
        assert impl.build_kwargs(req, stream=False)["api_key"] == "sk-from-vendor-table"
    finally:
        await harness.stop()


async def test_embed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness = await load_plugin(tmp_path, monkeypatch)
    try:
        impl = harness.kernel.capabilities.get_from("llm.litellm", "llm_provider")

        async def fake_aembedding(**kwargs: Any) -> dict[str, Any]:
            assert kwargs["model"] == "openai/text-embedding-3-small"
            assert kwargs["input"] == ["a", "b"]
            return {"data": [{"embedding": [0.1, 0.2]}, {"embedding": [0.3, 0.4]}]}

        monkeypatch.setattr(litellm_module, "aembedding", fake_aembedding)
        vectors = await impl.embed(["a", "b"], "openai/text-embedding-3-small")
        assert vectors == [[0.1, 0.2], [0.3, 0.4]]
    finally:
        await harness.stop()


async def test_end_to_end_stream_through_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await load_plugin(tmp_path, monkeypatch)
    try:
        impl = harness.kernel.capabilities.get_from("llm.litellm", "llm_provider")
        # 把内核的 llm_provider 换成真实适配器（优先级高于夹具里的假实现）。
        harness.provide("llm_provider", impl, plugin_id="llm.litellm", priority=2000)

        chunks = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "你好"}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1}},
        ]

        async def fake_acompletion(**kwargs: Any) -> Any:
            assert kwargs["model"] == "openai/gpt-4o-mini"
            return FakeStream(chunks)

        monkeypatch.setattr(litellm_module, "acompletion", fake_acompletion)

        events = [event async for event in harness.kernel.stream_chat(make_req(), make_rc())]
        assert [event.type for event in events] == ["start", "text.delta", "usage", "end"]
        assert events[0].provider == "openai"
        assert events[0].model == "openai/gpt-4o-mini"
        assert events[1].text == "你好"
        assert events[0].seq == 1 and events[1].seq == 2
        assert events[0].request_id == "req_kernel"
    finally:
        await harness.stop()


async def test_end_to_end_complete_through_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await load_plugin(tmp_path, monkeypatch)
    try:
        impl = harness.kernel.capabilities.get_from("llm.litellm", "llm_provider")
        harness.provide("llm_provider", impl, plugin_id="llm.litellm", priority=2000)

        async def fake_acompletion(**kwargs: Any) -> Any:
            return {
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "你好"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            }

        monkeypatch.setattr(litellm_module, "acompletion", fake_acompletion)

        response = await harness.kernel.complete_chat(make_req(), make_rc())
        assert response.status == "completed"
        assert response.provider == "openai"
        assert response.model == "gpt-4o-mini"
        assert response.items[0].text() == "你好"
        assert response.usage.input_tokens == 3
    finally:
        await harness.stop()


async def test_disabling_plugin_keeps_main_chain_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await load_plugin(tmp_path, monkeypatch)
    try:
        await harness.kernel.disable_plugin("llm.litellm")
        assert harness.kernel.capabilities.get_from("llm.litellm", "llm_provider") is None

        events = [event async for event in harness.kernel.stream_chat(make_req(), make_rc())]
        assert [event.type for event in events] == ["start", "text.delta", "usage", "end"]
        assert events[1].text == "你好"
    finally:
        await harness.stop()


async def test_embed_with_bare_model_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await load_plugin(tmp_path, monkeypatch)
    try:
        impl = harness.kernel.capabilities.get_from("llm.litellm", "llm_provider")

        async def fake_aembedding(**kwargs: Any) -> dict[str, Any]:
            assert kwargs["model"] == "text-embedding-3-small"
            return {"data": [{"embedding": [1.0]}]}

        monkeypatch.setattr(litellm_module, "aembedding", fake_aembedding)
        assert await impl.embed(["a"], "text-embedding-3-small") == [[1.0]]
    finally:
        await harness.stop()


async def test_plugin_registers_with_default_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = await load_plugin(tmp_path, monkeypatch)
    try:
        bindings = harness.kernel.capabilities.providers("llm_provider")
        mine = [b for b in bindings if b.plugin_id == "llm.litellm"]
        assert mine and mine[0].priority == 10
    finally:
        await harness.stop()


def test_manifest_declares_vendor_secrets_and_egress() -> None:
    """清单必须放行各厂商的密钥名与出网域名。

    密钥白名单是插件清单里写死的：少声明一个名字，插件 setup 阶段就会以
    「未声明密钥」失败，网关起得来但没有可用的模型厂商。
    """
    manifest = load_manifest(PLUGIN_DIR / "plugin.toml")
    # MiniMax：国内站与国际站
    assert "MINIMAX_API_KEY" in manifest.secrets
    assert "api.minimax.cn" in manifest.egress
    assert "api.minimax.io" in manifest.egress
    # 智谱 GLM：开放平台国内站与国际站
    assert "ZHIPUAI_API_KEY" in manifest.secrets
    assert "ZAI_API_KEY" in manifest.secrets
    assert "open.bigmodel.cn" in manifest.egress
    assert "api.z.ai" in manifest.egress
