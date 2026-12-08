"""模型注册表：别名解析与厂商端点。"""
from __future__ import annotations

from pathlib import Path

from portico.kernel.config import VendorConfig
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
