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


def test_static_table_fills_capabilities_for_alias_deployments(tmp_path: Path) -> None:
    """内置表给别名里的部署补上窗口与思考档位。"""
    path = _write_registry(
        tmp_path,
        "models:\n  smart:\n    - { provider: minimax, model: MiniMax-M4, priority: 1 }\n",
    )
    registry = ModelRegistry(path)
    registry.load()

    [deployment] = registry.resolve("smart")
    caps = deployment.caps
    assert caps is not None
    assert caps.context_window == 1_000_000
    assert caps.reasoning_efforts == ["low", "medium", "high", "xhigh", "max"]
    assert caps.default_reasoning_effort == "max"
    assert caps.thinking == "always"
    assert caps.reasoning is True


def test_static_table_fills_capabilities_for_direct_provider_model(tmp_path: Path) -> None:
    """直连 provider/model（线上那次事故的方舟型号）也能拿到能力。"""
    path = _write_registry(tmp_path, "models:\n  smart:\n    - { provider: fake, model: fake-model }\n")
    registry = ModelRegistry(path)
    registry.load()

    [deployment] = registry.resolve("volcengine/deepseek-v4-1-flash-261017")
    caps = deployment.caps
    assert caps is not None
    assert caps.context_window == 1_048_576
    assert caps.compaction_window == 131_072
    assert caps.reasoning_efforts == ["low", "high", "max"]
    assert caps.thinking == "optional"


def test_model_caps_section_overrides_the_static_table(tmp_path: Path) -> None:
    """models.yaml 的 model_caps 段压过内置表（显式配置优先）。"""
    path = _write_registry(
        tmp_path,
        "models:\n  smart:\n    - { provider: zhipu, model: glm-5.4, priority: 1 }\n"
        "model_caps:\n"
        "  zhipu/glm-5.4:\n"
        "    context_window: 262144\n"
        "    reasoning_efforts: [max, high]\n"
        "    default_reasoning_effort: high\n"
        "    thinking: optional\n",
    )
    registry = ModelRegistry(path)
    registry.load()

    [deployment] = registry.resolve("smart")
    caps = deployment.caps
    assert caps is not None
    assert caps.context_window == 262_144
    assert caps.reasoning_efforts == ["max", "high"]
    assert caps.default_reasoning_effort == "high"
    assert caps.thinking == "optional"


def test_model_caps_section_can_override_compaction_window(tmp_path: Path) -> None:
    """压缩压力窗口可以按型号覆盖，且不能超过真实窗口。"""
    path = _write_registry(
        tmp_path,
        "models:\n"
        "  smart:\n"
        "    - { provider: volcengine, model: deepseek-v4-1-flash-261017, priority: 1 }\n"
        "model_caps:\n"
        "  volcengine/deepseek-v4-1-flash-261017:\n"
        "    compaction_window: 262144\n",
    )
    registry = ModelRegistry(path)
    registry.load()

    [deployment] = registry.resolve("smart")
    caps = deployment.caps
    assert caps is not None
    assert caps.context_window == 1_048_576
    assert caps.compaction_window == 262_144
    # flash 的退化点默认来自内置表；没覆盖时仍然可读。
    assert caps.degradation_token == 85_000

    described = registry.describe()
    assert described["model_caps"]["volcengine/deepseek-v4-1-flash-261017"][
        "compaction_window"
    ] == 262_144


def test_model_caps_section_rejects_invalid_entries(tmp_path: Path) -> None:
    path = _write_registry(
        tmp_path,
        "models:\n  smart:\n    - { provider: zhipu, model: glm-5.4 }\n"
        "model_caps:\n  zhipu/glm-5.4:\n    thinking: sometimes\n",
    )
    registry = ModelRegistry(path)
    with pytest.raises(ConfigError):
        registry.load()


def test_model_caps_key_must_be_provider_slash_model(tmp_path: Path) -> None:
    path = _write_registry(
        tmp_path,
        "models:\n  smart:\n    - { provider: zhipu, model: glm-5.4 }\n"
        "model_caps:\n  glm-5.4:\n    context_window: 1000\n",
    )
    registry = ModelRegistry(path)
    with pytest.raises(ConfigError):
        registry.load()


def test_describe_exposes_effective_capabilities(tmp_path: Path) -> None:
    """/api/v1/models 返回的部署上带着算好的能力。"""
    path = _write_registry(
        tmp_path,
        "models:\n  smart:\n    - { provider: minimax, model: MiniMax-M4, priority: 1 }\n",
    )
    registry = ModelRegistry(path)
    registry.load()

    described = registry.describe()
    caps = described["aliases"]["smart"][0]["caps"]
    assert caps["context_window"] == 1_000_000
    assert caps["compaction_window"] is None
    assert caps["reasoning_efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert described["model_caps"] == {}
