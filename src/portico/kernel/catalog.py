"""模型目录：动态发现各家厂商的型号，标出功能分类与是否免费。

型号来自两处，取并集：

1. 厂商的型号列表接口（OpenAI 兼容的 ``GET {models_url}``）；
2. LiteLLM 内置的型号表——厂商接口常不列全也不列准，LiteLLM 补得上，
   同时还带来上下文长度、单价这些元信息。

功能分类与免费标记主要看 LiteLLM 的型号表；表里没有的型号按名字推断
（``v`` 结尾一族是视觉、名字里带 embed 是向量，等等），免费与否标成未知。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import LITELLM_PROVIDER_ALIASES, VendorConfig
from .model_caps import lookup_capability, normalize_model_id

# 功能分类
CATEGORY_TEXT = "text"  # 纯文本对话
CATEGORY_MULTIMODAL = "multimodal"  # 文本 + 图片
CATEGORY_EMBEDDING = "embedding"  # 向量
CATEGORY_IMAGE = "image"  # 文生图
CATEGORY_VIDEO = "video"  # 视频生成
CATEGORY_AUDIO = "audio"  # 语音
CATEGORY_RERANK = "rerank"  # 重排
CATEGORY_OTHER = "other"

CATEGORY_LABELS: dict[str, str] = {
    CATEGORY_TEXT: "文本",
    CATEGORY_MULTIMODAL: "多模态",
    CATEGORY_EMBEDDING: "向量",
    CATEGORY_IMAGE: "图像",
    CATEGORY_VIDEO: "视频",
    CATEGORY_AUDIO: "语音",
    CATEGORY_RERANK: "重排",
    CATEGORY_OTHER: "其它",
}

# 名字里带这些片段就是对应类别（LiteLLM 表里没有时用）
_NAME_HINTS: tuple[tuple[str, str], ...] = (
    ("embed", CATEGORY_EMBEDDING),
    ("rerank", CATEGORY_RERANK),
    ("cogview", CATEGORY_IMAGE),
    ("image", CATEGORY_IMAGE),
    ("speech", CATEGORY_AUDIO),
    ("tts", CATEGORY_AUDIO),
    ("asr", CATEGORY_AUDIO),
    ("audio", CATEGORY_AUDIO),
)

# 数字后面紧跟一个 v（glm-4v / glm-5v-turbo / glm-4.5v）是视觉型号
_VISION_RE = re.compile(r"\dv")

_LOG = logging.getLogger("portico")


@dataclass
class CatalogModel:
    """目录里的一个型号。"""

    provider: str
    model_id: str
    category: str = CATEGORY_OTHER
    free: bool | None = None  # None = 未知
    context_window: int | None = None
    max_output_tokens: int | None = None
    capabilities: list[str] = field(default_factory=list)
    #: 思考强度档位（低→高）；空 = 该型号不支持档位。
    reasoning_efforts: list[str] = field(default_factory=list)
    #: 厂商默认档位（只展示，不主动发）。
    default_reasoning_effort: str | None = None
    #: 思考模式：always（强制思考）/ optional（可开可关）/ off（不支持）。
    thinking: str | None = None
    #: 能力数据的出处：vendor = 厂商文档、probe = 线上实测、litellm = LiteLLM 表。
    capability_source: str | None = None
    input_cost_per_token: float | None = None
    output_cost_per_token: float | None = None
    sources: list[str] = field(default_factory=list)  # api / static / extra

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model_id}"


@dataclass
class VendorCatalog:
    """一个厂商的目录。"""

    provider: str
    name: str
    base_url: str
    available: bool = False
    error: str | None = None
    note: str = ""
    models: list[CatalogModel] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "name": self.name,
            "base_url": self.base_url,
            "available": self.available,
            "error": self.error,
            "note": self.note,
            "models": [
                {
                    "id": m.model_id,
                    "key": m.key,
                    "category": m.category,
                    "category_label": CATEGORY_LABELS.get(m.category, m.category),
                    "free": m.free,
                    "context_window": m.context_window,
                    "max_output_tokens": m.max_output_tokens,
                    "capabilities": m.capabilities,
                    "reasoning_efforts": m.reasoning_efforts,
                    "default_reasoning_effort": m.default_reasoning_effort,
                    "thinking": m.thinking,
                    "capability_source": m.capability_source,
                    "input_cost_per_token": m.input_cost_per_token,
                    "output_cost_per_token": m.output_cost_per_token,
                    "sources": m.sources,
                }
                for m in self.models
            ],
        }


def _litellm_model_map() -> dict[str, dict[str, Any]]:
    """LiteLLM 的型号表；拿不到就返回空表。"""
    try:
        import litellm

        return dict(getattr(litellm, "model_cost", {}) or {})
    except Exception:  # noqa: BLE001 - 没装或导入失败都不该拖垮目录
        return {}


# 末尾的版本/日期后缀（`-261017`、`-1017`、`-20241022`）的去后缀规则只有一处
# 定义，在 model_caps 里；这里保留 `normalize_model_id` 的转发，老调用方不用改。


def _static_info(model_map: dict[str, dict[str, Any]], provider: str, model_id: str) -> dict[str, Any]:
    """LiteLLM 表里查这个型号。

    配置里的厂商名和 LiteLLM 的前缀不一定一致（zhipuai 对应 zai），
    两边都试一遍；带快照后缀的型号再按去掉后缀的名字试一遍。
    """
    prefixes = {provider}
    aliased = LITELLM_PROVIDER_ALIASES.get(provider)
    if aliased:
        prefixes.add(aliased)
    names = [model_id]
    normalized = normalize_model_id(model_id)
    if normalized and normalized != model_id:
        names.append(normalized)
    for prefix in prefixes:
        for name in names:
            for candidate in (f"{prefix}/{name}", name):
                info = model_map.get(candidate)
                if isinstance(info, dict):
                    return info
    return {}


def _classify(info: dict[str, Any], model_id: str) -> tuple[str, list[str]]:
    """按 LiteLLM 的元信息定分类；表里没有就按名字猜。"""
    capabilities: list[str] = []
    if info.get("supports_function_calling"):
        capabilities.append("tools")
    if info.get("supports_parallel_function_calling"):
        capabilities.append("parallel_tools")
    if info.get("supports_vision"):
        capabilities.append("vision")
    if info.get("supports_audio_input"):
        capabilities.append("audio")
    if info.get("supports_pdf_input"):
        capabilities.append("pdf")
    if info.get("supports_reasoning"):
        capabilities.append("reasoning")
    if info.get("supports_response_schema"):
        capabilities.append("json_schema")
    if info.get("supports_prompt_caching"):
        capabilities.append("prompt_caching")

    mode = info.get("mode")
    if mode is None:
        # LiteLLM 表里没有这个型号：只能按名字猜
        lowered = model_id.lower()
        for hint, category in _NAME_HINTS:
            if hint in lowered:
                return category, capabilities
        if _VISION_RE.search(lowered):
            return CATEGORY_MULTIMODAL, [*capabilities, "vision"]
        return CATEGORY_TEXT, capabilities

    mode = str(mode)
    if mode == "embedding":
        return CATEGORY_EMBEDDING, capabilities
    if mode == "image_generation":
        return CATEGORY_IMAGE, capabilities
    if mode == "video_generation":
        return CATEGORY_VIDEO, capabilities
    if mode == "rerank":
        return CATEGORY_RERANK, capabilities
    if mode.startswith("audio"):
        return CATEGORY_AUDIO, capabilities
    if mode == "chat":
        if info.get("supports_vision"):
            return CATEGORY_MULTIMODAL, capabilities
        return CATEGORY_TEXT, capabilities
    return CATEGORY_OTHER, capabilities


def _is_free(info: dict[str, Any]) -> bool | None:
    """LiteLLM 表里输入输出单价都是 0 才是免费；表里没有就未知。"""
    if not info:
        return None
    inp = info.get("input_cost_per_token")
    out = info.get("output_cost_per_token")
    if inp is None and out is None:
        return None
    return float(inp or 0) == 0.0 and float(out or 0) == 0.0


class ModelCatalog:
    """按配置里的厂商表动态发现型号。

    只发现有密钥的厂商：没配密钥的厂商列出来也没法调，不如标成不可用。
    """

    def __init__(self, *, logger: logging.Logger | None = None, timeout_s: float = 20.0) -> None:
        self._logger = logger or _LOG
        self._timeout_s = timeout_s
        self._vendors: list[VendorCatalog] = []
        self._model_map: dict[str, dict[str, Any]] | None = None

    @property
    def vendors(self) -> list[VendorCatalog]:
        return list(self._vendors)

    def _map(self) -> dict[str, dict[str, Any]]:
        if self._model_map is None:
            self._model_map = _litellm_model_map()
        return self._model_map

    async def discover(
        self,
        vendors: list[VendorConfig],
        *,
        keys: dict[str, str],
        client: httpx.AsyncClient | None = None,
    ) -> list[VendorCatalog]:
        """发现各厂商的型号。keys 是 provider → 明文密钥（已解析的）。"""
        model_map = self._map()
        results: list[VendorCatalog] = []
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=self._timeout_s, follow_redirects=True)
        try:
            for vendor in vendors:
                key = keys.get(vendor.provider)
                catalog = VendorCatalog(
                    provider=vendor.provider,
                    name=vendor.display_name,
                    base_url=vendor.base_url,
                    note=vendor.note,
                )
                if not vendor.key:
                    # 不需要密钥的厂商：只按 LiteLLM 表列
                    catalog.available = True
                elif not key:
                    catalog.available = False
                    catalog.error = "未配置密钥"
                else:
                    ids, error = await self._fetch_ids(http, vendor, key)
                    catalog.available = error is None
                    catalog.error = error
                    catalog.models = self._build_models(
                        vendor, ids, model_map, extra=list(vendor.extra_models)
                    )
                if not catalog.models:
                    catalog.models = self._build_models(
                        vendor, [], model_map, extra=list(vendor.extra_models)
                    )
                results.append(catalog)
        finally:
            if owns_client:
                await http.aclose()
        self._vendors = results
        return results

    async def _fetch_ids(
        self, http: httpx.AsyncClient, vendor: VendorConfig, key: str
    ) -> tuple[list[str], str | None]:
        """问厂商要型号列表；失败就退回 LiteLLM 静态表。"""
        try:
            response = await http.get(
                vendor.models_endpoint,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            )
        except Exception as exc:  # noqa: BLE001 - 网络问题不该拖垮整个目录
            return [], f"型号列表接口不可达：{exc}"
        if response.status_code != 200:
            return [], f"型号列表接口返回 HTTP {response.status_code}"
        try:
            payload = response.json()
        except ValueError:
            return [], "型号列表接口返回的不是 JSON"
        items = payload.get("data") if isinstance(payload, dict) else None
        ids: list[str] = []
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    ids.append(item["id"])
                elif isinstance(item, str):
                    ids.append(item)
        return ids, None

    def _build_models(
        self,
        vendor: VendorConfig,
        api_ids: list[str],
        model_map: dict[str, dict[str, Any]],
        *,
        extra: list[str],
    ) -> list[CatalogModel]:
        """把厂商接口、LiteLLM 静态表和手动补充合成一份型号列表。"""
        buckets: dict[str, set[str]] = {}
        for model_id in api_ids:
            buckets.setdefault(model_id, set()).add("api")
        for model_id in extra:
            buckets.setdefault(model_id, set()).add("extra")
        # LiteLLM 表里属于这个厂商的型号也收进来：厂商接口常不列全
        # （智谱的免费档 glm-4.7-flash 就不在它自己的列表里）。
        prefixes = {vendor.provider}
        aliased = LITELLM_PROVIDER_ALIASES.get(vendor.provider)
        if aliased:
            prefixes.add(aliased)
        for key in model_map:
            if "/" not in key:
                continue
            prefix, _, model_id = key.partition("/")
            if prefix not in prefixes:
                continue
            buckets.setdefault(model_id, set()).add("static")

        models: list[CatalogModel] = []
        for model_id, sources in buckets.items():
            info = _static_info(model_map, vendor.provider, model_id)
            category, capabilities = _classify(info, model_id)
            # 能力数据优先用静态表（厂商文档 / 线上实测），表里没有才退回
            # LiteLLM 的上下文长度——LiteLLM 里没有的型号窗口就是空的。
            capability = lookup_capability(vendor.provider, model_id)
            window = info.get("max_input_tokens")
            output = info.get("max_output_tokens")
            source = "litellm" if window else None
            if capability is not None:
                window = capability.context_window or window
                output = capability.max_output_tokens or output
                source = "vendor" if capability.source else source
                if capability.reasoning_efforts and "reasoning" not in capabilities:
                    capabilities = [*capabilities, "reasoning"]
            models.append(
                CatalogModel(
                    provider=vendor.provider,
                    model_id=model_id,
                    category=category,
                    free=_is_free(info),
                    context_window=window,
                    max_output_tokens=output,
                    capabilities=capabilities,
                    reasoning_efforts=list(capability.reasoning_efforts) if capability else [],
                    default_reasoning_effort=capability.default_reasoning_effort if capability else None,
                    thinking=capability.thinking if capability else None,
                    capability_source=source,
                    input_cost_per_token=info.get("input_cost_per_token"),
                    output_cost_per_token=info.get("output_cost_per_token"),
                    sources=sorted(sources),
                )
            )
        models.sort(key=_sort_key)
        return models


def _sort_key(model: CatalogModel) -> tuple[int, int, str]:
    """排序：在售的在前、免费的在前、然后按型号名。"""
    in_catalog = 0 if "api" in model.sources else 1
    free = 0 if model.free else 1
    return (in_catalog, free, model.model_id.lower())
