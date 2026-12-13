"""模型注册表：别名解析与厂商端点。"""
from __future__ import annotations

from pathlib import Path

import pytest

from portico.kernel.config import VendorConfig
from portico.kernel.errors import ConfigError
from portico.kernel.registry import ModelRegistry


def _write_registry(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "models.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_alias_resolves_to_its_deployments(tmp_path: Path) -> None:
    path = _write_registry(
        tmp_path,
        "models:\n"
        "  smart:\n"
        "    - { provider: minimax, model: MiniMax-M4, priority: 1 }\n"
        "routing:\n"
        "  default: smart\n",
    )
    registry = ModelRegistry(path)
    registry.load()

    deployments = registry.resolve("smart")
    assert [d.model for d in deployments] == ["MiniMax-M4"]


def test_provider_model_resolves_with_vendor_base_url(tmp_path: Path) -> None:
    """目录里发现、没写进 models.yaml 的型号，也要能带上厂商端点解析出来。

    少了这一步，选中动态发现的型号会退回 LiteLLM 的默认域名，
    国内账号就会打到国际站去。
    """
    path = _write_registry(tmp_path, "models:\n  smart:\n    - { provider: zhipu, model: glm-4.7 }\n")
    registry = ModelRegistry(path)
    registry.load()
    registry.set_vendors(
        [
            VendorConfig(
                provider="zhipu",
                base_url="https://open.bigmodel.cn/api/paas/v4",
                key="${secret:ZHIPUAI_API_KEY}",
            )
        ]
    )

    deployments = registry.resolve("zhipu/glm-5.4")
    assert len(deployments) == 1
    assert deployments[0].provider == "zhipu"
    assert deployments[0].model == "glm-5.4"
    assert deployments[0].base_url == "https://open.bigmodel.cn/api/paas/v4"


def test_known_deployment_keeps_its_own_base_url(tmp_path: Path) -> None:
    path = _write_registry(
        tmp_path,
        "models:\n"
        "  glm:\n"
        "    - { provider: zhipu, model: glm-4.7, base_url: \"https://example.test/v4\" }\n",
    )
    registry = ModelRegistry(path)
    registry.load()
    registry.set_vendors(
        [VendorConfig(provider="zhipu", base_url="https://open.bigmodel.cn/api/paas/v4")]
    )

    deployments = registry.resolve("zhipu/glm-4.7")
    assert deployments[0].base_url == "https://example.test/v4"


def test_context_windows_apply_to_alias_deployments(tmp_path: Path) -> None:
    """`context_windows` 是「按型号配一次」的入口：别名里的部署也吃得到。"""
    path = _write_registry(
        tmp_path,
        "models:\n"
        "  smart:\n"
        "    - { provider: volcengine, model: deepseek-v4-1-flash-261017, priority: 1 }\n"
        "context_windows:\n"
        "  volcengine/deepseek-v4-1-flash-261017: 262144\n",
    )
    registry = ModelRegistry(path)
    registry.load()

    [deployment] = registry.resolve("smart")
    assert deployment.caps is not None
    assert deployment.caps.context_window == 262144


def test_deployment_caps_win_over_context_windows(tmp_path: Path) -> None:
    path = _write_registry(
        tmp_path,
        "models:\n"
        "  smart:\n"
        "    - { provider: fake, model: fake-model, priority: 1, caps: { context_window: 1000 } }\n"
        "context_windows:\n"
        "  fake/fake-model: 200000\n",
    )
    registry = ModelRegistry(path)
    registry.load()

    [deployment] = registry.resolve("smart")
    assert deployment.caps is not None and deployment.caps.context_window == 1000


def test_context_windows_apply_to_direct_provider_model(tmp_path: Path) -> None:
    """直连 provider/model（没写进 models.yaml）也能用同一份窗口配置。"""
    path = _write_registry(
        tmp_path,
        "models:\n  smart:\n    - { provider: fake, model: fake-model }\n"
        "context_windows:\n"
        "  volcengine/deepseek-v4-1-flash-261017: 131072\n",
    )
    registry = ModelRegistry(path)
    registry.load()

    [deployment] = registry.resolve("volcengine/deepseek-v4-1-flash-261017")
    assert deployment.caps is not None
    assert deployment.caps.context_window == 131072


def test_context_windows_reject_invalid_values(tmp_path: Path) -> None:
    path = _write_registry(
        tmp_path,
        "models:\n  smart:\n    - { provider: fake, model: fake-model }\n"
        "context_windows:\n  fake/fake-model: not-a-number\n",
    )
    registry = ModelRegistry(path)
    with pytest.raises(ConfigError):
        registry.load()
