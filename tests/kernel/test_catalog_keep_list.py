"""模型目录裁剪与实测可用清单：只把「能对话、实测可用」的型号摆给用户。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from portico.kernel.catalog import (
    KEEP_LIST_FILENAME,
    ModelCatalog,
    load_keep_list,
    save_keep_list,
)
from portico.kernel.config import KernelConfig, VendorConfig


def _vendor(provider: str = "zhipu", **kwargs) -> VendorConfig:
    data = {
        "provider": provider,
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "key": "${secret:TEST_KEY}",
    }
    data.update(kwargs)
    return VendorConfig(**data)


def _transport(
    api_ids: list[str],
    chat: dict[str, tuple[int, Any]] | None = None,
    *,
    calls: list[dict[str, Any]] | None = None,
) -> httpx.MockTransport:
    """GET /models 回固定列表；POST /chat/completions 按型号回预设状态。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"data": [{"id": model_id} for model_id in api_ids]},
                request=request,
            )
        body = json.loads(request.content or b"{}")
        if calls is not None:
            calls.append(body)
        status, payload = (chat or {}).get(body.get("model", ""), (200, {}))
        return httpx.Response(status, json=payload, request=request)

    return httpx.MockTransport(handler)


async def test_vendor_without_key_has_no_models() -> None:
    """没密钥的厂商不再拿 LiteLLM 静态表凑数：列出来也调不了。"""
    catalog = ModelCatalog()
    client = httpx.AsyncClient(transport=_transport(["glm-4.7"]))
    vendors = await catalog.discover(
        [_vendor(extra_models=["glm-4v"])], keys={}, client=client
    )
    await client.aclose()

    assert vendors[0].available is False
    assert vendors[0].error == "未配置密钥"
    assert vendors[0].models == []


async def test_vendor_without_key_requirement_still_lists_models() -> None:
    """不要求密钥的厂商（`key` 留空）：目录照常列型号，available 为真。

    与「有 key 引用但解析不到」是两种情况：后者调不了，列出来只是噪音；
    前者本来就不需要密钥，型号该列还是要列（E2E 夹具走的就是这条）。
    """
    catalog = ModelCatalog()
    client = httpx.AsyncClient(transport=_transport([]))
    vendors = await catalog.discover(
        [_vendor(provider="minimax", key="", extra_models=["MiniMax-M4"])],
        keys={},
        client=client,
    )
    await client.aclose()
    assert vendors[0].available is True
    assert vendors[0].error is None
    assert "MiniMax-M4" in {model.model_id for model in vendors[0].models}


async def test_chat_only_hides_non_chat_models() -> None:
    """向量/视频/语音等类别不进选择器；关掉 chat_only 才放出来。"""
    model_map = {
        "zai/glm-4.7": {"mode": "chat"},
        "zai/text-embedding-3": {"mode": "embedding"},
    }
    catalog = ModelCatalog()
    catalog._model_map = model_map  # noqa: SLF001 - 注入静态表，避免依赖 litellm 版本
    client = httpx.AsyncClient(transport=_transport([]))
    vendors = await catalog.discover([_vendor()], keys={"zhipu": "sk-test"}, client=client)
    await client.aclose()
    assert [model.model_id for model in vendors[0].models] == ["glm-4.7"]

    every = ModelCatalog(chat_only=False)
    every._model_map = model_map  # noqa: SLF001
    client = httpx.AsyncClient(transport=_transport([]))
    vendors = await every.discover([_vendor()], keys={"zhipu": "sk-test"}, client=client)
    await client.aclose()
    ids = {model.model_id for model in vendors[0].models}
    assert {"glm-4.7", "text-embedding-3"} <= ids


async def test_keep_list_crops_only_probed_providers(tmp_path: Path) -> None:
    """有清单的厂商只留清单里的型号；清单没提到的厂商保持原样。"""
    path = tmp_path / KEEP_LIST_FILENAME
    save_keep_list(
        path,
        probed_at="2026-12-15T20:00:00+08:00",
        providers={"zhipu": {"glm-4.7"}},
        failed={},
        skipped={},
    )
    catalog = ModelCatalog(keep_list_path=path)
    catalog._model_map = {  # noqa: SLF001
        "zai/glm-4.7": {"mode": "chat"},
        "zai/glm-5": {"mode": "chat"},
    }
    client = httpx.AsyncClient(transport=_transport([]))
    vendors = await catalog.discover([_vendor()], keys={"zhipu": "sk-test"}, client=client)
    await client.aclose()
    assert [model.model_id for model in vendors[0].models] == ["glm-4.7"]
    assert catalog.keep_list_info() is not None
    assert catalog.keep_list_info()["providers"] == {"zhipu": 1}

    other = ModelCatalog(keep_list_path=path)
    other._model_map = {  # noqa: SLF001
        "deepseek/deepseek-chat": {"mode": "chat"},
        "deepseek/deepseek-v3.2": {"mode": "chat"},
    }
    client = httpx.AsyncClient(transport=_transport([]))
    vendors = await other.discover(
        [
            _vendor(
                provider="deepseek",
                base_url="https://api.deepseek.com",
            )
        ],
        keys={"deepseek": "sk-test"},
        client=client,
    )
    await client.aclose()
    assert {model.model_id for model in vendors[0].models} == {
        "deepseek-chat",
        "deepseek-v3.2",
    }


async def test_broken_keep_list_is_ignored(tmp_path: Path) -> None:
    """清单写坏了不能把型号全藏起来：告警后 fail-open。"""
    path = tmp_path / KEEP_LIST_FILENAME
    path.write_text("providers: [1, 2]\nfailed: nope\n", encoding="utf-8")
    assert load_keep_list(path) is not None
    catalog = ModelCatalog(keep_list_path=path)
    catalog._model_map = {"zai/glm-4.7": {"mode": "chat"}}  # noqa: SLF001
    client = httpx.AsyncClient(transport=_transport([]))
    vendors = await catalog.discover([_vendor()], keys={"zhipu": "sk-test"}, client=client)
    await client.aclose()
    assert [model.model_id for model in vendors[0].models] == ["glm-4.7"]


async def test_keep_list_does_not_hide_non_chat_when_chat_only_off(tmp_path: Path) -> None:
    """清单只约束实测过的对话型号；chat_only=false 时非对话类别照常展示。"""
    path = tmp_path / KEEP_LIST_FILENAME
    save_keep_list(path, probed_at="t", providers={"zhipu": set()}, failed={}, skipped={})
    catalog = ModelCatalog(chat_only=False, keep_list_path=path)
    catalog._model_map = {  # noqa: SLF001
        "zai/glm-4.7": {"mode": "chat"},
        "zai/text-embedding-3": {"mode": "embedding"},
    }
    client = httpx.AsyncClient(transport=_transport([]))
    vendors = await catalog.discover([_vendor()], keys={"zhipu": "sk-test"}, client=client)
    await client.aclose()
    assert [model.model_id for model in vendors[0].models] == ["text-embedding-3"]


async def test_probe_writes_usable_keep_list(tmp_path: Path) -> None:
    """实测：200 进可用清单，404 记进 failed，非对话类别记进 skipped。"""
    calls: list[dict[str, Any]] = []
    catalog = ModelCatalog()
    catalog._model_map = {}  # noqa: SLF001
    client = httpx.AsyncClient(
        transport=_transport(
            ["glm-4.7", "glm-5", "text-embedding-3"],
            {
                "glm-4.7": (200, {"choices": []}),
                "glm-5": (404, {"error": {"message": "model not found"}}),
            },
            calls=calls,
        )
    )
    path = tmp_path / KEEP_LIST_FILENAME
    report = await catalog.probe(
        [_vendor()], keys={"zhipu": "sk-test"}, path=path, client=client
    )
    await client.aclose()

    assert report["usable"] == ["zhipu/glm-4.7"]
    assert "HTTP 404（型号不存在或未开通）" in report["failed"]["zhipu/glm-5"]
    assert "非对话型号" in report["skipped"]["zhipu/text-embedding-3"]
    # 请求是最小对话请求，不会真花 token
    assert calls
    assert all(call["max_tokens"] == 1 for call in calls)
    assert {call["model"] for call in calls} == {"glm-4.7", "glm-5"}

    loaded = load_keep_list(path)
    assert loaded is not None
    assert loaded.providers == {"zhipu": {"glm-4.7"}}
    assert loaded.probed_at == report["probed_at"]


async def test_probe_keeps_empty_provider_to_hide_all_models(tmp_path: Path) -> None:
    """一个型号都不通时也要留下厂商条目，否则清单管不住整组不可用型号。"""
    catalog = ModelCatalog()
    catalog._model_map = {}  # noqa: SLF001
    client = httpx.AsyncClient(
        transport=_transport(["glm-4.7"], {"glm-4.7": (403, {"error": "no access"})})
    )
    path = tmp_path / KEEP_LIST_FILENAME
    await catalog.probe([_vendor()], keys={"zhipu": "sk-test"}, path=path, client=client)
    await client.aclose()

    loaded = load_keep_list(path)
    assert loaded is not None
    assert loaded.providers == {"zhipu": set()}


async def test_probe_keeps_transient_unavailable_models(tmp_path: Path) -> None:
    """余额不足/限流/厂商故障属于「暂时不可用」：型号在售，不能被清单剔除。

    充值或恢复后照常能用——把它们当确定不可用，用户充了钱也看不见型号回来。
    """
    catalog = ModelCatalog()
    catalog._model_map = {}  # noqa: SLF001
    client = httpx.AsyncClient(
        transport=_transport(
            ["glm-5.4"],
            {"glm-5.4": (429, {"error": {"message": "余额不足或无可用资源包,请充值。"}})},
        )
    )
    path = tmp_path / KEEP_LIST_FILENAME
    report = await catalog.probe(
        [_vendor()], keys={"zhipu": "sk-test"}, path=path, client=client
    )
    await client.aclose()

    assert report["usable"] == []
    assert report["failed"] == {}
    assert "HTTP 429" in report["skipped"]["zhipu/glm-5.4"]
    # 保留在清单的 providers 段里：没被判定为不可用
    loaded = load_keep_list(path)
    assert loaded is not None
    assert loaded.providers == {"zhipu": {"glm-5.4"}}


async def test_keep_list_does_not_hide_transient_unavailable_models(
    tmp_path: Path,
) -> None:
    """暂时不可用的型号在下一轮目录发现里仍然可见（充值即用，不能消失）。"""
    path = tmp_path / KEEP_LIST_FILENAME
    save_keep_list(
        path,
        probed_at="t",
        providers={"zhipu": {"glm-5.4", "glm-4.7"}},
        failed={},
        skipped={"zhipu/glm-5.4": "HTTP 429（限流，或额度/资源包不足）"},
    )
    catalog = ModelCatalog(keep_list_path=path)
    catalog._model_map = {  # noqa: SLF001
        "zai/glm-5.4": {"mode": "chat"},
        "zai/glm-4.7": {"mode": "chat"},
        "zai/glm-5.3": {"mode": "chat"},
    }
    client = httpx.AsyncClient(transport=_transport([]))
    vendors = await catalog.discover([_vendor()], keys={"zhipu": "sk-test"}, client=client)
    await client.aclose()
    # glm-5.4（余额不足）保留；glm-5.3 没进清单 → 确定不可用 → 剔除
    assert {model.model_id for model in vendors[0].models} == {"glm-5.4", "glm-4.7"}


async def test_partial_probe_merges_previous_keep_list(tmp_path: Path) -> None:
    """`--only` 只重测一部分型号时，不能把没测的厂商/型号从清单里抹掉。"""
    path = tmp_path / KEEP_LIST_FILENAME
    save_keep_list(
        path,
        probed_at="old",
        providers={"zhipu": {"glm-4.7"}, "minimax": {"MiniMax-M4"}},
        failed={
            "zhipu/glm-4.5-flash": "HTTP 500：旧错误",
            "zhipu/glm-5": "HTTP 404（型号不存在或未开通）",
        },
        skipped={},
    )
    catalog = ModelCatalog(keep_list_path=path)
    catalog._model_map = {}  # noqa: SLF001
    client = httpx.AsyncClient(
        transport=_transport(
            ["glm-4.7", "glm-4.5-flash"],
            {"glm-4.7": (200, {}), "glm-4.5-flash": (200, {})},
        )
    )
    await catalog.probe(
        [_vendor()],
        keys={"zhipu": "sk-test"},
        path=path,
        client=client,
        only=["zhipu/glm-4.5-flash"],
    )
    await client.aclose()

    loaded = load_keep_list(path)
    assert loaded is not None
    assert loaded.providers == {
        "zhipu": {"glm-4.7", "glm-4.5-flash"},
        "minimax": {"MiniMax-M4"},
    }
    # 重测通过的型号要从 failed 里销案
    assert loaded.failed == {"zhipu/glm-5": "HTTP 404（型号不存在或未开通）"}


async def test_probe_reports_timeout(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, json={"data": [{"id": "glm-4.7"}]}, request=request
            )
        raise httpx.TimeoutException("timed out", request=request)

    catalog = ModelCatalog()
    catalog._model_map = {}  # noqa: SLF001
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    path = tmp_path / KEEP_LIST_FILENAME
    report = await catalog.probe(
        [_vendor()],
        keys={"zhipu": "sk-test"},
        path=path,
        timeout_s=1,
        client=client,
    )
    await client.aclose()

    assert "超时" in report["skipped"]["zhipu/glm-4.7"]
    assert report["failed"] == {}
    # 超时是厂商侧临时问题：型号保留，清单不会把它剔掉
    loaded = load_keep_list(path)
    assert loaded is not None
    assert loaded.providers == {"zhipu": {"glm-4.7"}}


async def test_probe_dry_run_does_not_write(tmp_path: Path) -> None:
    catalog = ModelCatalog()
    catalog._model_map = {}  # noqa: SLF001
    client = httpx.AsyncClient(transport=_transport(["glm-4.7", "text-embedding-3"]))
    path = tmp_path / KEEP_LIST_FILENAME
    report = await catalog.probe(
        [_vendor()],
        keys={"zhipu": "sk-test"},
        path=path,
        client=client,
        dry_run=True,
    )
    await client.aclose()

    assert report["dry_run"] is True
    assert report["candidates"] == ["zhipu/glm-4.7"]
    assert not path.exists()


def test_keep_list_path_defaults_next_to_models_file(tmp_path: Path) -> None:
    from portico.kernel.kernel import Kernel

    config = KernelConfig(models_file=tmp_path / "models.yaml")
    assert Kernel._keep_list_path(config) == tmp_path / KEEP_LIST_FILENAME

    config.catalog.keep_list = "custom.usable.yaml"
    assert Kernel._keep_list_path(config) == tmp_path / "custom.usable.yaml"

    config.catalog.keep_list = str(tmp_path / "absolute.yaml")
    assert Kernel._keep_list_path(config) == tmp_path / "absolute.yaml"


def test_kernel_without_models_file_has_no_keep_list() -> None:
    from portico.kernel.kernel import Kernel

    assert Kernel._keep_list_path(KernelConfig()) is None


def test_relative_keep_list_falls_back_to_data_dir(tmp_path: Path) -> None:
    """没有 models_file 时，相对清单路径按 data_dir 解析。"""
    from portico.kernel.kernel import Kernel

    config = KernelConfig(data_dir=tmp_path)
    config.catalog.keep_list = "usable.yaml"
    assert Kernel._keep_list_path(config) == config.base_dir / "usable.yaml"


def test_cli_models_probe_prints_report(monkeypatch, tmp_path: Path, capsys) -> None:
    """命令行把探测报告讲清楚：可用/失败/跳过与清单路径。"""
    from portico import cli as cli_module

    async def fake_discover(self, vendors, *, keys, client=None):
        return []

    async def fake_probe(self, **kwargs):
        return {
            "probed_at": "2026-12-15T20:00:00+08:00",
            "path": str(tmp_path / KEEP_LIST_FILENAME),
            "total": 2,
            "usable": ["zhipu/glm-4.7"],
            "failed": {"zhipu/glm-5": "HTTP 404（型号不存在或未开通）"},
            "skipped": {},
        }

    monkeypatch.setattr(cli_module.Kernel, "vendor_keys", lambda self: {"zhipu": "sk"})
    monkeypatch.setattr(ModelCatalog, "discover", fake_discover)
    monkeypatch.setattr(ModelCatalog, "probe", fake_probe)

    config = tmp_path / "portico.yaml"
    config.write_text(
        "vendors:\n"
        "  - provider: zhipu\n"
        "    base_url: https://open.bigmodel.cn/api/paas/v4\n"
        "    key: ${secret:TEST_KEY}\n",
        encoding="utf-8",
    )
    assert cli_module.main(["models", "probe", "-c", str(config)]) == 0
    out = capsys.readouterr().out
    assert "可用 1 / 暂时不可用 0 / 确定不可用 1" in out
    assert "zhipu/glm-5" in out
    assert str(tmp_path / KEEP_LIST_FILENAME) in out


def test_cli_models_probe_separates_transient_from_definite(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    """命令行把「暂时不可用」与「确定不可用」分开讲：前者保留，后者剔除。"""
    from portico import cli as cli_module

    async def fake_discover(self, vendors, *, keys, client=None):
        return []

    async def fake_probe(self, **kwargs):
        return {
            "probed_at": "2026-12-16T09:00:00+08:00",
            "path": str(tmp_path / KEEP_LIST_FILENAME),
            "total": 3,
            "usable": ["zhipu/glm-4.7"],
            "failed": {"zhipu/glm-5": "HTTP 404（型号不存在或未开通）"},
            "skipped": {"zhipu/glm-5.4": "HTTP 429（限流，或额度/资源包不足）"},
        }

    monkeypatch.setattr(cli_module.Kernel, "vendor_keys", lambda self: {"zhipu": "sk"})
    monkeypatch.setattr(ModelCatalog, "discover", fake_discover)
    monkeypatch.setattr(ModelCatalog, "probe", fake_probe)

    config = tmp_path / "portico.yaml"
    config.write_text(
        "vendors:\n"
        "  - provider: zhipu\n"
        "    base_url: https://open.bigmodel.cn/api/paas/v4\n"
        "    key: ${secret:TEST_KEY}\n",
        encoding="utf-8",
    )
    assert cli_module.main(["models", "probe", "-c", str(config)]) == 0
    out = capsys.readouterr().out
    assert "可用 1 / 暂时不可用 1 / 确定不可用 1" in out
    assert "暂时不可用的型号（保留在选择器里，充值或恢复后照常可用）" in out
    assert "zhipu/glm-5.4" in out
    assert "确定不可用的型号（已从选择器剔除）" in out
    assert "zhipu/glm-5" in out


@pytest.mark.parametrize("status", [401, 403, 404])
async def test_probe_marks_definite_failures(status: int, tmp_path: Path) -> None:
    """密钥无效/无权限/型号不存在或未开通：确定不可用，进 failed 并被剔除。"""
    catalog = ModelCatalog()
    catalog._model_map = {}  # noqa: SLF001
    client = httpx.AsyncClient(
        transport=_transport(["glm-4.7"], {"glm-4.7": (status, {"error": "nope"})})
    )
    path = tmp_path / KEEP_LIST_FILENAME
    report = await catalog.probe(
        [_vendor()], keys={"zhipu": "sk-test"}, path=path, client=client
    )
    await client.aclose()
    assert report["usable"] == []
    assert report["skipped"] == {}
    assert f"HTTP {status}" in report["failed"]["zhipu/glm-4.7"]
    # 确定不可用的型号不进保留集合 → 目录发现时会被剔除
    loaded = load_keep_list(path)
    assert loaded is not None
    assert loaded.providers == {"zhipu": set()}


@pytest.mark.parametrize("status", [402, 429, 500])
async def test_probe_marks_transient_unavailable(status: int, tmp_path: Path) -> None:
    """余额不足/限流/厂商故障：暂时不可用，进 skipped 并被保留。"""
    catalog = ModelCatalog()
    catalog._model_map = {}  # noqa: SLF001
    client = httpx.AsyncClient(
        transport=_transport(["glm-4.7"], {"glm-4.7": (status, {"error": "nope"})})
    )
    path = tmp_path / KEEP_LIST_FILENAME
    report = await catalog.probe(
        [_vendor()], keys={"zhipu": "sk-test"}, path=path, client=client
    )
    await client.aclose()
    assert report["usable"] == []
    assert report["failed"] == {}
    assert f"HTTP {status}" in report["skipped"]["zhipu/glm-4.7"]
    loaded = load_keep_list(path)
    assert loaded is not None
    assert loaded.providers == {"zhipu": {"glm-4.7"}}
