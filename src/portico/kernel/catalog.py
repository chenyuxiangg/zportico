"""模型目录：动态发现各家厂商的型号，标出功能分类与是否免费。

型号来自两处，取并集：

1. 厂商的型号列表接口（OpenAI 兼容的 ``GET {models_url}``）；
2. LiteLLM 内置的型号表——厂商接口常不列全也不列准，LiteLLM 补得上，
   同时还带来上下文长度、单价这些元信息。

功能分类与免费标记主要看 LiteLLM 的型号表；表里没有的型号按名字推断
（``v`` 结尾一族是视觉、名字里带 embed 是向量，等等），免费与否标成未知。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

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

#: 能对话的类别。Portico 只发 chat/completions，向量/图像/视频/语音/重排
#: 就算厂商在售，选中也用不了，只会把选择器撑满噪音。
CHAT_CATEGORIES: frozenset[str] = frozenset({CATEGORY_TEXT, CATEGORY_MULTIMODAL})

#: 实测可用清单的默认文件名（与 models.yaml 放在同一目录）。
KEEP_LIST_FILENAME = "models.usable.yaml"

#: HTTP 状态码 → 一句话原因，写进清单的 failed 段，避免只有一串原始 JSON。
_HTTP_HINTS: dict[int, str] = {
    401: "密钥无效或无权限",
    402: "余额/额度不足",
    403: "无权限",
    404: "型号不存在或未开通",
    429: "限流，或额度/资源包不足",
}

#: 「暂时不可用」的状态码：厂商没说这个型号不存在，只说现在接不了。
#:
#: 余额不足、限流、厂商侧故障都属于此类——型号本身是在售的，充值或恢复后
#: 照常能用。把它们当「不可用」剔除，用户充了钱也看不见型号回来（必须记得
#: 重跑探针），等于把临时状态固化成永久消失。
_TRANSIENT_STATUS: frozenset[int] = frozenset({402, 429})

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
    #: 压缩压力窗口（token）：模型真实窗口很大时的保守压缩阈值；None = 跟
    #: context_window 一致。
    compaction_window: int | None = None
    #: 退化点 D（token）；None = 未标定。
    degradation_token: int | None = None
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
                    "compaction_window": m.compaction_window,
                    "degradation_token": m.degradation_token,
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


@dataclass
class ProbeResult:
    """一个型号的实测结果。"""

    provider: str
    model_id: str
    status: str  # ok / failed / skipped
    detail: str = ""
    http_status: int | None = None
    latency_ms: int | None = None

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model_id}"


@dataclass
class KeepList:
    """`portico models probe` 写出的实测可用清单。

    `providers` 记的是「没有被判定为不可用」的型号：实测 200 的，加上本次
    暂时不可用的（余额不足、限流、厂商故障）——后者是在售的型号，充值或
    恢复后照常能用。确定不可用的（401/403/404）不在集合里，会被剔除。

    只裁剪清单里出现过的厂商：清单里没有的厂商（新加的、还没探过的）不裁剪，
    避免一份旧清单把所有新厂商都藏起来。
    """

    path: Path
    probed_at: str = ""
    providers: dict[str, set[str]] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)

    def allows(self, provider: str, model_id: str) -> bool:
        known = self.providers.get(provider)
        if known is None:
            return True
        return model_id in known


def load_keep_list(
    path: Path | None, *, logger: logging.Logger | None = None
) -> KeepList | None:
    """读可用清单；文件不存在返回 None，坏文件告警后也返回 None（fail-open）。"""
    if path is None:
        return None
    path = Path(path).expanduser()
    if not path.exists():
        return None
    log = logger or _LOG
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        log.warning("可用清单 %s 读不了，本次不裁剪：%s", path, exc)
        return None
    if not isinstance(raw, dict):
        log.warning("可用清单 %s 格式不对（顶层不是映射），本次不裁剪", path)
        return None
    providers: dict[str, set[str]] = {}
    raw_providers = raw.get("providers")
    if not isinstance(raw_providers, dict):
        raw_providers = {}
    for provider, items in raw_providers.items():
        if isinstance(items, list):
            providers[str(provider)] = {
                str(item) for item in items if isinstance(item, (str, int, float))
            }
    raw_failed = raw.get("failed")
    if not isinstance(raw_failed, dict):
        raw_failed = {}
    failed = {
        str(key): str(value)
        for key, value in raw_failed.items()
        if isinstance(value, str)
    }
    return KeepList(
        path=path,
        probed_at=str(raw.get("probed_at") or ""),
        providers=providers,
        failed=failed,
    )


def save_keep_list(
    path: Path,
    *,
    probed_at: str,
    providers: dict[str, set[str]],
    failed: dict[str, str],
    skipped: dict[str, str],
) -> None:
    """原子写清单：先写临时文件再替换，探测中途失败不会留下半个文件。"""
    payload: dict[str, Any] = {
        "version": 1,
        "probed_at": probed_at,
        "providers": {provider: sorted(ids) for provider, ids in sorted(providers.items())},
    }
    if failed:
        payload["failed"] = dict(sorted(failed.items()))
    if skipped:
        payload["skipped"] = dict(sorted(skipped.items()))
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    temporary.replace(path)


def _failure_detail(response: httpx.Response) -> tuple[str, int]:
    """把厂商的错误响应压成一行：状态码 + 已知原因 + 上游原始信息。"""
    message = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or error.get("type") or "")
        elif isinstance(error, str):
            message = error
        if not message:
            message = str(payload.get("message") or payload.get("msg") or "")
    if not message:
        message = response.text.strip()
    message = " ".join(message.split())[:200]
    hint = _HTTP_HINTS.get(response.status_code)
    detail = f"HTTP {response.status_code}" + (f"（{hint}）" if hint else "")
    if message:
        detail = f"{detail}：{message}"
    return detail, response.status_code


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

    def __init__(
        self,
        *,
        logger: logging.Logger | None = None,
        timeout_s: float = 20.0,
        chat_only: bool = True,
        keep_list_path: Path | None = None,
        probe_timeout_s: float = 30.0,
        probe_concurrency: int = 4,
    ) -> None:
        self._logger = logger or _LOG
        self._timeout_s = timeout_s
        #: 只展示能对话的类别（text / multimodal）。
        self._chat_only = chat_only
        #: 实测可用清单；None = 不按清单裁剪。
        self._keep_list_path = Path(keep_list_path).expanduser() if keep_list_path else None
        self._keep_list: KeepList | None = None
        self._probe_timeout_s = probe_timeout_s
        self._probe_concurrency = max(1, int(probe_concurrency))
        self._vendors: list[VendorCatalog] = []
        #: 未按可见性裁剪的完整发现结果。probe 要测「厂商声称支持的全部型号」，
        #: 不能被上一份清单或 chat_only 限制住，否则永远发现不了新的可用型号。
        self._raw_vendors: list[VendorCatalog] = []
        self._vendor_configs: dict[str, VendorConfig] = {}
        self._keys: dict[str, str] = {}
        self._model_map: dict[str, dict[str, Any]] | None = None

    @property
    def vendors(self) -> list[VendorCatalog]:
        return list(self._vendors)

    @property
    def raw_vendors(self) -> list[VendorCatalog]:
        return list(self._raw_vendors)

    @property
    def keep_list_path(self) -> Path | None:
        return self._keep_list_path

    def keep_list_info(self) -> dict[str, Any] | None:
        """当前生效的可用清单摘要；没有清单时为 None。"""
        keep = self._keep_list
        if keep is None:
            return None
        return {
            "path": str(keep.path),
            "probed_at": keep.probed_at,
            "providers": {
                provider: len(ids) for provider, ids in sorted(keep.providers.items())
            },
        }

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
        self._vendor_configs = {vendor.provider: vendor for vendor in vendors}
        self._keys = dict(keys)
        try:
            for vendor in vendors:
                key = keys.get(vendor.provider)
                catalog = VendorCatalog(
                    provider=vendor.provider,
                    name=vendor.display_name,
                    base_url=vendor.base_url,
                    note=vendor.note,
                )
                if vendor.key and not key:
                    # 没密钥的厂商不查型号表：查了也调不了，列出来只是噪音。
                    catalog.available = False
                    catalog.error = "未配置密钥"
                else:
                    if vendor.key:
                        ids, error = await self._fetch_ids(http, vendor, key)
                        catalog.available = error is None
                        catalog.error = error
                    else:
                        # 不需要密钥的厂商：只按 LiteLLM 表列
                        ids = []
                        catalog.available = True
                    catalog.models = self._build_models(
                        vendor, ids, model_map, extra=list(vendor.extra_models)
                    )
                results.append(catalog)
        finally:
            if owns_client:
                await http.aclose()
        self._raw_vendors = results
        self._keep_list = load_keep_list(self._keep_list_path, logger=self._logger)
        self._vendors = [self._visible(vendor) for vendor in results]
        return self._vendors

    def _visible(self, vendor: VendorCatalog) -> VendorCatalog:
        """按配置与实测清单裁剪后，给 API / 选择器看的那一份。"""
        models = vendor.models
        if self._chat_only:
            models = [model for model in models if model.category in CHAT_CATEGORIES]
        keep = self._keep_list
        if keep is not None:
            # 清单只收录实测过的对话型号；非对话类别没探过，chat_only=false 时照常展示。
            models = [
                model
                for model in models
                if model.category not in CHAT_CATEGORIES
                or keep.allows(vendor.provider, model.model_id)
            ]
        if len(models) == len(vendor.models):
            return vendor
        return VendorCatalog(
            provider=vendor.provider,
            name=vendor.name,
            base_url=vendor.base_url,
            available=vendor.available,
            error=vendor.error,
            note=vendor.note,
            models=models,
        )

    def _raw_models(self, *, only: list[str] | None = None) -> list[CatalogModel]:
        """厂商声称支持的型号（含非对话类别），按 provider / 型号名排序。"""
        wanted = {item.strip() for item in (only or []) if item and item.strip()}
        models: list[CatalogModel] = []
        for vendor in self._raw_vendors:
            models.extend(vendor.models)
        if wanted:
            models = [
                model
                for model in models
                if model.key in wanted or model.model_id in wanted
            ]
        return sorted(models, key=lambda model: (model.provider, model.model_id.lower()))

    def probe_candidates(self, *, only: list[str] | None = None) -> list[CatalogModel]:
        """要实测的型号：所有对话类别型号，不受上一份清单与 chat_only 影响。"""
        return [
            model
            for model in self._raw_models(only=only)
            if model.category in CHAT_CATEGORIES
        ]

    async def probe(
        self,
        vendors: list[VendorConfig] | None = None,
        *,
        keys: dict[str, str] | None = None,
        path: Path | None = None,
        concurrency: int | None = None,
        timeout_s: float | None = None,
        only: list[str] | None = None,
        client: httpx.AsyncClient | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """逐个型号发一次最小对话请求，把能调的写进可用清单。

        `dry_run` 只返回候选，不发请求、不写文件。清单目录不存在会自动创建；
        未给 `path` 且目录实例没有 `keep_list_path` 时只返回报告、不落盘。
        """
        if vendors is not None:
            await self.discover(vendors, keys=keys or {}, client=client)
        elif not self._raw_vendors:
            raise RuntimeError("probe 之前先调用 discover，或把 vendors/keys 传进来")

        candidates = self.probe_candidates(only=only)
        if dry_run:
            return {"dry_run": True, "candidates": [model.key for model in candidates]}

        timeout = (
            self._probe_timeout_s if timeout_s is None else max(1.0, float(timeout_s))
        )
        limit = (
            self._probe_concurrency if concurrency is None else max(1, int(concurrency))
        )
        results: list[ProbeResult] = []
        for model in self._raw_models(only=only):
            if model.category not in CHAT_CATEGORIES:
                label = CATEGORY_LABELS.get(model.category, model.category)
                results.append(
                    ProbeResult(
                        model.provider,
                        model.model_id,
                        "skipped",
                        f"非对话型号（{label}）",
                    )
                )

        semaphore = asyncio.Semaphore(limit)
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        try:
            probed = await asyncio.gather(
                *(
                    self._probe_one(http, semaphore, model, timeout)
                    for model in candidates
                )
            )
        finally:
            if owns_client:
                await http.aclose()
        results.extend(probed)

        usable = [result for result in results if result.status == "ok"]
        failed = {
            result.key: result.detail
            for result in results
            if result.status == "failed"
        }
        skipped = {
            result.key: result.detail
            for result in results
            if result.status == "skipped"
        }
        # 清单的 providers 段记的是「没有被判定为不可用」的型号：实测 200 的，
        # 加上本次暂时不可用的（余额不足、限流、厂商故障）——后者是在售的型号，
        # 充值或恢复后照常能用，不能被清单永久剔除。确定不可用的（401/403/404）
        # 不进集合。
        # 只有真发过请求的型号算数：非对话型号与没配密钥的厂商是「没测」，
        # 不是「测了能用」，不能进保留集合。
        probed_keys = {model.key for model in candidates}
        providers: dict[str, set[str]] = {}
        for result in results:
            if result.status == "failed":
                # 探过但确定不可用的厂商也要留条目（哪怕集合是空的），
                # 否则清单管不住「一个都不通」的厂商。
                providers.setdefault(result.provider, set())
            elif result.status == "ok":
                providers.setdefault(result.provider, set()).add(result.model_id)
            elif result.status == "skipped" and result.key in probed_keys:
                providers.setdefault(result.provider, set()).add(result.model_id)

        probed_at = datetime.now().astimezone().isoformat(timespec="seconds")
        target = Path(path).expanduser() if path else self._keep_list_path
        partial = any(item.strip() for item in (only or []) if item)
        write_providers, write_failed = providers, failed
        if target is not None:
            # `--only` 只测了一部分型号：和旧清单合并，不能把没测的厂商/型号一起抹掉。
            previous = load_keep_list(target, logger=self._logger)
            if partial and previous is not None:
                merged = {
                    provider: set(ids)
                    for provider, ids in previous.providers.items()
                }
                merged_failed = dict(previous.failed)
                for result in results:
                    if result.status == "ok":
                        merged.setdefault(result.provider, set()).add(result.model_id)
                        merged_failed.pop(result.key, None)
                    elif result.status == "skipped" and result.key in probed_keys:
                        # 暂时不可用：并入保留集合；当前观测不再支持「确定不可用」
                        # 这个结论，所以也要从 failed 里销案。
                        merged.setdefault(result.provider, set()).add(result.model_id)
                        merged_failed.pop(result.key, None)
                    elif result.status == "failed":
                        merged.setdefault(result.provider, set()).discard(result.model_id)
                        merged_failed[result.key] = result.detail
                write_providers, write_failed = merged, merged_failed
            save_keep_list(
                target,
                probed_at=probed_at,
                providers=write_providers,
                failed=write_failed,
                skipped=skipped,
            )
        return {
            "probed_at": probed_at,
            "path": str(target) if target is not None else None,
            "total": len(results),
            "usable": [result.key for result in usable],
            "failed": failed,
            "skipped": skipped,
        }

    async def _probe_one(
        self,
        http: httpx.AsyncClient,
        semaphore: asyncio.Semaphore,
        model: CatalogModel,
        timeout: float,
    ) -> ProbeResult:
        """发一次 `max_tokens=1` 的对话请求，按状态码判定能不能用。"""
        vendor = self._vendor_configs.get(model.provider)
        key = self._keys.get(model.provider, "")
        if vendor is None:
            return ProbeResult(model.provider, model.model_id, "skipped", "厂商配置已移除")
        if vendor.key and not key:
            return ProbeResult(model.provider, model.model_id, "skipped", "未配置密钥")
        payload = {
            "model": model.model_id,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            "stream": False,
        }
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        url = f"{vendor.base_url.rstrip('/')}/chat/completions"
        started = time.perf_counter()
        async with semaphore:
            try:
                response = await http.post(
                    url, json=payload, headers=headers, timeout=timeout
                )
            except httpx.TimeoutException:
                return ProbeResult(
                    model.provider,
                    model.model_id,
                    "skipped",
                    f"超时（{timeout:g}s）",
                )
            except Exception as exc:  # noqa: BLE001 - 网络问题按暂时不可用处理
                return ProbeResult(
                    model.provider,
                    model.model_id,
                    "skipped",
                    f"请求失败：{str(exc)[:160]}",
                )
        latency_ms = int((time.perf_counter() - started) * 1000)
        if response.status_code == 200:
            return ProbeResult(
                model.provider,
                model.model_id,
                "ok",
                "",
                response.status_code,
                latency_ms,
            )
        detail, status = _failure_detail(response)
        # 余额不足、限流、厂商侧故障：型号是在售的，只是现在接不了——算暂时不可用，
        # 不进 failed，清单不会把它剔除（充值或恢复后照常能用）。
        if status is not None and (status in _TRANSIENT_STATUS or status >= 500):
            return ProbeResult(
                model.provider,
                model.model_id,
                "skipped",
                detail,
                status,
                latency_ms,
            )
        return ProbeResult(
            model.provider,
            model.model_id,
            "failed",
            detail,
            status,
            latency_ms,
        )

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
                    compaction_window=capability.compaction_window if capability else None,
                    degradation_token=capability.degradation_token if capability else None,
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
