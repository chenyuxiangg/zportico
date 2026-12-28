"""llm.litellm：基于 LiteLLM SDK 的模型适配器（`llm_provider` 能力的默认实现）。

内核只认规范协议（条目 + 语义事件），各家厂商的协议差异由 LiteLLM 归一；
本插件只做三件事：

1. 规范 → LiteLLM：条目 / 系统块 / 工具 / 采样参数翻译成 litellm 的入参；
2. LiteLLM → 规范：流式分块归一成语义事件，非流式响应归一成条目；
3. 错误映射：litellm 异常翻译成 `portico.kernel.errors` 里的网关错误。

密钥只在配置里写 `${secret:NAME}`，setup 时解析一次；调用时按部署的厂商
取 `api_key`，未配置的厂商交给 litellm 自己按环境变量查找。密钥不写日志。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
from collections.abc import AsyncIterator, Iterable
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.config import LITELLM_PROVIDER_ALIASES
from portico.kernel.errors import GatewayError, PermissionDenied, UpstreamError, UpstreamTimeout
from portico.kernel.model_caps import vendor_payload
from portico.kernel.secrets import SecretNotConfigured
from portico.sdk import (
    CanonicalRequest,
    CanonicalResponse,
    ContentPart,
    Deployment,
    Item,
    ModelCaps,
    PluginBase,
    StreamEvent,
    ToolDef,
    Usage,
)

# litellm 导入时默认联网拉取价格表；网关启动阶段需要确定性，改用随包价格表。
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

# 注册表里的厂商名 → litellm 的厂商前缀。litellm 只认自己的命名
# （智谱是 zai 不是 zhipuai，Google 是 gemini 不是 google）。
PROVIDER_ALIASES: dict[str, str] = dict(LITELLM_PROVIDER_ALIASES)

# OpenAI 兼容端点：可以安全地带上 stream_options={"include_usage": True}。
# MiniMax 也是 OpenAI 兼容端点：带上它，流末帧才回真实 usage（不带时是 null，
# 计量只能按估算兜底）。
OPENAI_COMPATIBLE_PROVIDERS: frozenset[str] = frozenset(
    {
        "openai",
        "azure",
        "azure_ai",
        "ollama",
        "openrouter",
        "deepseek",
        "moonshot",
        "zai",
        "minimax",
        "volcengine",
        "dashscope",
        "together_ai",
        "togetherai",
        "groq",
        "mistral",
        "xai",
        "grok",
        "fireworks_ai",
        "perplexity",
        "vllm",
        "hosted_vllm",
        "lm_studio",
        "nvidia_nim",
        "cerebras",
        "sambanova",
        "deepinfra",
        "novita",
        "custom_openai",
    }
)

_LITELLM: Any | None = None


def litellm() -> Any:
    """惰性导入 litellm（导入本身要 1~3 秒，setup 时在后台线程里预热）。"""
    global _LITELLM
    if _LITELLM is None:
        import litellm as _mod

        _LITELLM = _mod
    return _LITELLM


class Config(BaseModel):
    """插件配置（`~/.portico/portico.yaml` 的 `plugins.llm.litellm.config`）。"""

    model_config = ConfigDict(extra="forbid")

    drop_params: bool = True
    timeout_s: float = 120.0
    api_keys: dict[str, str] = Field(default_factory=dict)  # 厂商 → ${secret:NAME}
    caps_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)  # provider/model → 能力
    extra_kwargs: dict[str, Any] = Field(default_factory=dict)  # 透传给 litellm 的固定参数


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def as_dict(value: Any) -> dict[str, Any]:
    """把 litellm 的响应对象（pydantic / dict）统一成普通字典。"""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    for attr in ("model_dump", "dict"):
        fn = getattr(value, attr, None)
        if not callable(fn):
            continue
        try:
            data = fn()
        except Exception:  # noqa: BLE001 - 兜底：序列化失败不该打断调用
            continue
        if isinstance(data, dict):
            return data
    return {}


def safe_json(raw: Any) -> dict[str, Any]:
    """把工具调用的参数文本解析成 dict；解析不了就原样保留在 `_raw` 里。"""
    if isinstance(raw, dict):
        return raw
    text = raw if isinstance(raw, str) else ""
    if not text.strip():
        return {}
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return {"_raw": text}
    return parsed if isinstance(parsed, dict) else {"_raw": parsed}


def content_to_text(content: Any) -> str:
    """把多段式 content 拼成纯文本（非流式响应里可能是字符串或分段列表）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def redact(text: str, secrets: Iterable[str]) -> str:
    """把可能出现在错误信息里的密钥替换掉，避免泄露到日志或响应体。"""
    for secret in secrets:
        if secret and len(secret) >= 6 and secret in text:
            text = text.replace(secret, "***")
    return text


def status_code_of(exc: Exception) -> int | None:
    for candidate in (
        getattr(exc, "status_code", None),
        getattr(getattr(exc, "response", None), "status_code", None),
        getattr(exc, "http_status", None),
    ):
        if isinstance(candidate, int):
            return candidate
    return None


def exc_types(*names: str) -> tuple[type[BaseException], ...]:
    """按名字取 litellm 的异常类型；上游改名或删除时不会把错误映射搞崩。"""
    lit = litellm()
    found: list[type[BaseException]] = []
    for name in names:
        candidate = getattr(lit, name, None)
        if isinstance(candidate, type) and issubclass(candidate, BaseException):
            found.append(candidate)
    return tuple(found)


def map_litellm_error(exc: Exception, *, secrets: Iterable[str] = ()) -> GatewayError:
    """litellm 异常 → 网关统一错误（超时 / 可重试 / 不可重试）。"""
    message = redact(str(exc) or exc.__class__.__name__, secrets)

    if isinstance(exc, exc_types("Timeout") + (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException)):
        return UpstreamTimeout(message, retryable=True)
    if isinstance(exc, exc_types("RateLimitError")):
        return UpstreamError(message, retryable=True)
    if isinstance(
        exc,
        exc_types(
            "InternalServerError",
            "ServiceUnavailableError",
            "BadGatewayError",
            "APIConnectionError",
            "APIError",
        ),
    ):
        return UpstreamError(message, retryable=True)
    if isinstance(
        exc,
        exc_types(
            "BadRequestError",
            "UnprocessableEntityError",
            "InvalidRequestError",
            "AuthenticationError",
            "PermissionDeniedError",
            "NotFoundError",
            "ContextWindowExceededError",
            "UnsupportedParamsError",
            "ContentPolicyViolationError",
        ),
    ):
        return UpstreamError(message, retryable=False)
    if isinstance(exc, (httpx.ConnectError, httpx.NetworkError)):
        return UpstreamError(message, retryable=True)

    status = status_code_of(exc)
    if status is not None:
        if status in (408, 504):
            return UpstreamTimeout(message, retryable=True)
        if status == 429 or status >= 500:
            return UpstreamError(message, retryable=True)
        if 400 <= status < 500:
            return UpstreamError(message, retryable=False)
    return UpstreamError(message, retryable=True)


async def close_upstream(response: Any) -> None:
    """关闭上游流（litellm 的 CustomStreamWrapper / httpx 响应都有 aclose 或 close）。"""
    for name in ("aclose", "close"):
        fn = getattr(response, name, None)
        if not callable(fn):
            continue
        try:
            result = fn()
            if inspect.isawaitable(result):
                await result
        except Exception:  # noqa: BLE001 - 关闭失败不影响主流程
            pass
        return


# ---------------------------------------------------------------------------
# 规范 → LiteLLM
# ---------------------------------------------------------------------------


def part_to_openai(part: ContentPart) -> dict[str, Any]:
    """内容分段 → OpenAI 风格的多模态分段。"""
    vendor = part.vendor or {}
    if part.type == "image":
        if part.url:
            url = part.url
        elif part.data and part.mime_type:
            url = f"data:{part.mime_type};base64,{part.data}"
        else:
            url = part.data or ""
        image: dict[str, Any] = {"url": url}
        image.update(vendor)
        return {"type": "image_url", "image_url": image}
    if part.type == "audio":
        audio: dict[str, Any] = {"data": part.data or part.url or ""}
        fmt = vendor.get("format") or (part.mime_type or "").split("/")[-1] or "wav"
        audio["format"] = fmt
        audio.update({k: v for k, v in vendor.items() if k != "format"})
        return {"type": "input_audio", "input_audio": audio}
    if part.type == "file":
        payload: dict[str, Any] = {}
        if part.data:
            payload["file_data"] = part.data
        if part.url:
            payload["file_id"] = part.url
        filename = vendor.get("filename")
        if filename:
            payload["filename"] = filename
        payload.update({k: v for k, v in vendor.items() if k != "filename"})
        return {"type": "file", "file": payload}
    return {"type": "text", "text": part.text or ""}


def item_to_message(item: Item) -> dict[str, Any]:
    """消息条目 → OpenAI 风格的 message。"""
    role = item.role or "user"
    texts = [p.text or "" for p in item.content if p.type == "text"]
    rich = [part_to_openai(p) for p in item.content if p.type != "text"]
    if rich:
        content: Any = [{"type": "text", "text": t} for t in texts] + rich
    else:
        content = "".join(texts)
    message: dict[str, Any] = {"role": role, "content": content}
    for key, value in (item.vendor or {}).items():
        # `portico.*` 是网关自己的记账标记（压缩 checkpoint、预算账单…），
        # 只用于内部判断，不该出现在发给厂商的 message 里。
        if key.startswith("portico."):
            continue
        message.setdefault(key, value)
    return message


def tool_to_openai(tool: ToolDef) -> dict[str, Any]:
    """工具定义 → OpenAI function 格式；requires_approval 是网关侧标记，不发给厂商。"""
    function: dict[str, Any] = {
        "name": tool.name,
        "description": tool.description or "",
        "parameters": tool.parameters or {"type": "object", "properties": {}},
    }
    function.update(tool.vendor or {})
    return {"type": "function", "function": function}


def _cache_write_ttl_split(
    data: dict[str, Any], prompt_details: dict[str, Any]
) -> tuple[int, int]:
    """缓存写入按 TTL 拆两档（5m / 1h）的 token 数；厂商不分档时返回 (0, 0)。

    Anthropic 在 usage 顶层给 `cache_creation: {ephemeral_5m_input_tokens,
    ephemeral_1h_input_tokens}`；也接受 LiteLLM 归一化后的
    `prompt_tokens_details.cache_creation_token_details`。两处都没有就说明这次写入
    只有「总缓存写入数」，由调用方按单档价计。
    """
    candidates = (
        data.get("cache_creation"),
        prompt_details.get("cache_creation_token_details"),
    )
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        five = int(entry.get("ephemeral_5m_input_tokens") or 0)
        hour = int(entry.get("ephemeral_1h_input_tokens") or 0)
        if five or hour:
            return five, hour
    return 0, 0


def usage_from_dict(raw: Any) -> Usage:
    """litellm 的 usage → 规范 usage。"""
    data = raw if isinstance(raw, dict) else as_dict(raw)
    completion_details = data.get("completion_tokens_details") or {}
    prompt_details = data.get("prompt_tokens_details") or {}
    if not isinstance(completion_details, dict):
        completion_details = {}
    if not isinstance(prompt_details, dict):
        prompt_details = {}
    cache_write_5m, cache_write_1h = _cache_write_ttl_split(data, prompt_details)
    return Usage(
        input_tokens=int(data.get("prompt_tokens") or 0),
        output_tokens=int(data.get("completion_tokens") or 0),
        reasoning_tokens=int(completion_details.get("reasoning_tokens") or 0),
        cached_tokens=int(prompt_details.get("cached_tokens") or 0),
        cache_write_tokens=int(data.get("cache_creation_input_tokens") or 0),
        cache_write_5m_tokens=cache_write_5m,
        cache_write_1h_tokens=cache_write_1h,
        source="provider",
    )


def caps_from_info(info: dict[str, Any] | None) -> ModelCaps:
    """litellm 的模型信息 → 规范能力；取不到时给保守默认值。"""
    if not info:
        return ModelCaps(streaming=True)
    pricing: dict[str, Any] = {}
    for src, dst in (
        ("input_cost_per_token", "input_per_token"),
        ("output_cost_per_token", "output_per_token"),
        ("output_cost_per_reasoning_token", "reasoning_per_token"),
        ("cache_read_input_token_cost", "cache_read_per_token"),
        ("cache_creation_input_token_cost", "cache_write_per_token"),
    ):
        value = info.get(src)
        if value is not None:
            pricing[dst] = value
    return ModelCaps(
        context_window=info.get("max_input_tokens"),
        max_output_tokens=info.get("max_output_tokens"),
        streaming=info.get("mode") != "embedding",
        tools=bool(info.get("supports_function_calling")),
        parallel_tools=bool(info.get("supports_parallel_function_calling")),
        vision=bool(info.get("supports_vision")),
        audio=bool(info.get("supports_audio_input")),
        pdf=bool(info.get("supports_pdf_input")),
        reasoning=bool(info.get("supports_reasoning")),
        json_schema=bool(info.get("supports_response_schema")),
        prompt_caching=bool(info.get("supports_prompt_caching")),
        pricing=pricing or None,
    )


# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------


class LiteLLMProvider:
    """llm_provider 能力的 LiteLLM 实现。"""

    name = "litellm"

    def __init__(self, config: Config, api_keys: dict[str, str] | None = None) -> None:
        self._cfg = config
        self._api_keys = dict(api_keys or {})

    # ---------- 模型与厂商 ----------

    def _litellm_model(self, req: CanonicalRequest) -> tuple[str, str]:
        """返回 (litellm 的 model 名, litellm 的厂商前缀)。"""
        lit = litellm()
        deployment: Deployment | None = req.deployment
        if deployment is not None:
            provider = deployment.provider or ""
            rest = deployment.model or ""
        else:
            raw = req.model or ""
            if "/" in raw:
                provider, rest = raw.split("/", 1)
            else:
                provider, rest = "", raw
        prefix = PROVIDER_ALIASES.get(provider, provider)
        if prefix and rest.startswith(prefix + "/"):
            model = rest
        elif prefix:
            model = prefix + "/" + rest if rest else prefix
        else:
            model = rest
        try:
            _, resolved, _, _ = lit.get_llm_provider(model)
        except Exception:  # noqa: BLE001 - 未知厂商交给 litellm 报错更合适
            resolved = prefix
        return model, resolved or prefix

    def _api_key(self, *providers: str) -> str | None:
        for name in providers:
            if not name:
                continue
            key = self._api_keys.get(name)
            if key:
                return key
        return None

    @staticmethod
    def _request_key(req: CanonicalRequest, *providers: str) -> str | None:
        """请求级凭证：只在这一次请求里有效，优先于全局厂商表。"""
        for name in providers:
            if not name:
                continue
            secret = req.credentials.get(name)
            if secret is None:
                continue
            value = secret.get_secret_value()
            if value:
                return value
        return None

    def _model_info(self, model: str) -> dict[str, Any] | None:
        lit = litellm()
        candidates = [model]
        if "/" in model:
            candidates.append(model.split("/", 1)[1])
        for candidate in candidates:
            try:
                info = lit.get_model_info(candidate)
            except Exception:  # noqa: BLE001 - 未登记的模型退回保守默认
                continue
            if isinstance(info, dict):
                return info
        return None

    def _override_for(self, model: str) -> dict[str, Any]:
        overrides = self._cfg.caps_overrides or {}
        if model in overrides:
            return dict(overrides[model])
        for key, value in overrides.items():
            if key.endswith("/" + model) or model.endswith("/" + key):
                return dict(value)
        return {}

    # ---------- 能力 ----------

    async def caps(self, model: str) -> ModelCaps:
        caps = caps_from_info(self._model_info(model))
        override = self._override_for(model)
        if override:
            data = caps.model_dump()
            data.update(override)
            caps = ModelCaps.model_validate(data)
        return caps

    # ---------- 翻译 ----------

    def _supports_reasoning(self, req: CanonicalRequest) -> bool:
        model, _ = self._litellm_model(req)
        info = self._model_info(model)
        return bool(info and info.get("supports_reasoning"))

    def build_messages(self, req: CanonicalRequest) -> list[dict[str, Any]]:
        """条目 → litellm 的 messages；系统提示词合并成首条 system 消息。"""
        system_chunks: list[str] = []
        messages: list[dict[str, Any]] = []
        pending_tool_calls: list[dict[str, Any]] = []
        keep_reasoning = bool(req.metadata.get("keep_reasoning"))
        supports_reasoning = self._supports_reasoning(req)

        def flush_tool_calls() -> None:
            if pending_tool_calls:
                messages.append(
                    {"role": "assistant", "content": None, "tool_calls": list(pending_tool_calls)}
                )
                pending_tool_calls.clear()

        for item in req.items:
            if item.type == "message":
                role = item.role or "user"
                if role == "system":
                    text = item.text()
                    if text:
                        system_chunks.append(text)
                    continue
                flush_tool_calls()
                if role == "tool":
                    messages.append(
                        {"role": "tool", "tool_call_id": item.call_id or "", "content": item.text()}
                    )
                else:
                    messages.append(item_to_message(item))
            elif item.type == "function_call":
                pending_tool_calls.append(
                    {
                        "id": item.call_id or item.name or "call_" + str(len(pending_tool_calls)),
                        "type": "function",
                        "function": {
                            "name": item.name or "",
                            "arguments": json.dumps(item.arguments or {}, ensure_ascii=False),
                        },
                    }
                )
            elif item.type == "function_call_output":
                flush_tool_calls()
                content = item.text()
                if not content and isinstance(item.vendor.get("output"), str):
                    content = item.vendor["output"]
                messages.append(
                    {"role": "tool", "tool_call_id": item.call_id or "", "content": content}
                )
            elif item.type == "reasoning":
                # 推理内容默认丢弃（正文里已经有了）；显式要求且模型支持时保留。
                if not (keep_reasoning and supports_reasoning):
                    continue
                text = item.text()
                if not text:
                    continue
                flush_tool_calls()
                messages.append({"role": "assistant", "content": None, "reasoning_content": text})
        flush_tool_calls()

        blocks = sorted(req.system_blocks, key=lambda block: (block.order, block.name))
        prompt = [block.text for block in blocks if block.text] + system_chunks
        if prompt:
            messages.insert(0, {"role": "system", "content": "\n\n".join(prompt)})
        return messages

    def build_kwargs(self, req: CanonicalRequest, *, stream: bool) -> dict[str, Any]:
        """规范请求 → litellm 的调用参数。"""
        model, provider = self._litellm_model(req)
        deployment: Deployment | None = req.deployment

        kwargs: dict[str, Any] = dict(self._cfg.extra_kwargs)
        kwargs["model"] = model
        kwargs["messages"] = self.build_messages(req)

        if req.tools:
            kwargs["tools"] = [tool_to_openai(tool) for tool in req.tools]

        params = req.params
        if params.temperature is not None:
            kwargs["temperature"] = params.temperature
        if params.top_p is not None:
            kwargs["top_p"] = params.top_p
        if params.max_output_tokens is not None:
            kwargs["max_tokens"] = params.max_output_tokens
        if params.stop:
            kwargs["stop"] = list(params.stop)
        if params.response_format is not None:
            kwargs["response_format"] = params.response_format

        extra_body: dict[str, Any] = {}
        vendor = req.metadata.get("vendor")
        if isinstance(vendor, dict):
            extra_body.update(vendor)
        if params.vendor:
            extra_body.update(params.vendor)
        if req.request_vendor:
            extra_body.update(req.request_vendor)
        if params.reasoning_effort is not None:
            # 档位一律走 extra_body：LiteLLM 按厂商白名单过滤顶层参数，
            # zai（GLM-5.4/4.5）、volcengine、minimax/DeepSeek-Flash 的顶层
            # reasoning_effort 会被它丢掉或直接报错；DeepSeek 官方文档也写明
            # thinking 必须放在 extra_body 里。档位放在最后合并：它是界面上的
            # 专用控件，不该被请求里手写的 vendor 参数悄悄盖掉。
            extra_body.update(vendor_payload(params.reasoning_effort))
        if extra_body:
            kwargs["extra_body"] = extra_body

        if deployment is not None and deployment.base_url:
            kwargs["api_base"] = deployment.base_url

        names = (deployment.provider if deployment else "", provider)
        # 请求级凭证先于全局厂商表：这一轮要用哪把钥匙，请求自己说了算。
        api_key = self._request_key(req, *names) or self._api_key(*names)
        if api_key:
            kwargs["api_key"] = api_key

        kwargs["timeout"] = req.timeout_s if req.timeout_s is not None else self._cfg.timeout_s
        kwargs["drop_params"] = self._cfg.drop_params

        if stream:
            kwargs["stream"] = True
            if provider in OPENAI_COMPATIBLE_PROVIDERS:
                kwargs["stream_options"] = {"include_usage": True}
        return kwargs

    # ---------- 调用 ----------

    async def complete(self, req: CanonicalRequest) -> CanonicalResponse:
        lit = litellm()
        kwargs = self.build_kwargs(req, stream=False)
        try:
            response = await lit.acompletion(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 统一映射成网关错误
            raise self._error(exc, req) from exc
        return self._to_response(req, response)

    def _to_response(self, req: CanonicalRequest, response: Any) -> CanonicalResponse:
        data = as_dict(response)
        items: list[Item] = []
        finish_reason: str | None = None
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            choice = choices[0]
            finish_reason = choice.get("finish_reason")
            message = choice.get("message") or {}
            if not isinstance(message, dict):
                message = {}
            reasoning = message.get("reasoning_content") or message.get("thinking")
            if reasoning:
                items.append(
                    Item(type="reasoning", content=[ContentPart(type="text", text=str(reasoning))])
                )
            text = content_to_text(message.get("content"))
            if text:
                items.append(
                    Item(type="message", role="assistant", content=[ContentPart(type="text", text=text)])
                )
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                function = call.get("function") or {}
                items.append(
                    Item(
                        type="function_call",
                        call_id=call.get("id"),
                        name=function.get("name"),
                        arguments=safe_json(function.get("arguments")),
                    )
                )
        model, _ = self._litellm_model(req)
        deployment = req.deployment
        return CanonicalResponse(
            request_id=req.id,
            trace_id=req.trace_id,
            conversation_id=req.conversation_id,
            provider=deployment.provider if deployment else None,
            model=model,
            items=items,
            usage=usage_from_dict(data.get("usage")),
            finish_reason=finish_reason,
        )

    async def stream(self, req: CanonicalRequest) -> AsyncIterator[StreamEvent]:
        """流式调用：litellm 的分块 → 语义事件序列。"""
        lit = litellm()
        kwargs = self.build_kwargs(req, stream=True)
        try:
            response = await lit.acompletion(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise self._error(exc, req) from exc

        model, provider = self._litellm_model(req)
        tools: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None

        try:
            yield StreamEvent(type="start", provider=provider, model=model)
            async for chunk in response:
                data = as_dict(chunk)
                usage = data.get("usage")
                if usage:
                    yield StreamEvent(type="usage", usage=usage_from_dict(usage), raw=data)
                for choice in data.get("choices") or []:
                    if not isinstance(choice, dict):
                        continue
                    index = int(choice.get("index") or 0)
                    delta = choice.get("delta") or {}
                    if not isinstance(delta, dict):
                        delta = {}
                    content = delta.get("content")
                    if content:
                        yield StreamEvent(type="text.delta", index=index, text=content, raw=data)
                    reasoning = delta.get("reasoning_content") or delta.get("thinking")
                    if reasoning:
                        yield StreamEvent(type="reasoning.delta", index=index, text=reasoning, raw=data)
                    for call in delta.get("tool_calls") or []:
                        event = self._tool_delta(call, tools, data)
                        if event is not None:
                            yield event
                    reason = choice.get("finish_reason")
                    if reason:
                        finish_reason = reason
                        if reason in ("tool_calls", "function_call"):
                            for event in self._tool_done(tools, data):
                                yield event
            for event in self._tool_done(tools, None):
                yield event
        except Exception as exc:  # noqa: BLE001
            raise self._error(exc, req) from exc
        finally:
            await close_upstream(response)
        yield StreamEvent(type="end", finish_reason=finish_reason or "stop")

    def _tool_delta(
        self,
        call: dict[str, Any],
        tools: dict[int, dict[str, Any]],
        raw: dict[str, Any],
    ) -> StreamEvent | None:
        index = int(call.get("index") or 0)
        function = call.get("function") or {}
        if not isinstance(function, dict):
            function = {}
        state = tools.setdefault(index, {"id": None, "name": None, "arguments": "", "index": index})
        if call.get("id"):
            state["id"] = call.get("id")
        if function.get("name"):
            state["name"] = function.get("name")
        fragment = function.get("arguments")
        if isinstance(fragment, str) and fragment:
            state["arguments"] += fragment
        if not state["id"] and not state["name"] and not fragment:
            return None
        return StreamEvent(
            type="tool_call.delta",
            index=index,
            call_id=state["id"],
            name=state["name"],
            text=fragment if isinstance(fragment, str) else "",
            raw=raw,
        )

    def _tool_done(
        self, tools: dict[int, dict[str, Any]], raw: dict[str, Any] | None
    ) -> list[StreamEvent]:
        events: list[StreamEvent] = []
        for index in sorted(tools):
            state = tools.pop(index)
            events.append(
                StreamEvent(
                    type="tool_call.done",
                    index=index,
                    call_id=state["id"],
                    name=state["name"],
                    arguments=safe_json(state["arguments"]),
                    raw=raw,
                )
            )
        return events

    async def embed(self, texts: list[str], model: str) -> list[list[float]]:
        lit = litellm()
        head, sep, rest = model.partition("/")
        if not sep:
            litellm_model = model  # 裸模型名：交给 litellm 自己认厂商
        else:
            prefix = PROVIDER_ALIASES.get(head, head)
            litellm_model = model if model.startswith(prefix + "/") else prefix + "/" + rest
        try:
            response = await lit.aembedding(model=litellm_model, input=list(texts))
        except Exception as exc:  # noqa: BLE001
            raise self._error(exc) from exc
        data = as_dict(response)
        vectors: list[list[float]] = []
        for item in data.get("data") or []:
            if isinstance(item, dict):
                vectors.append([float(x) for x in (item.get("embedding") or [])])
        return vectors

    # ---------- 错误 ----------

    def _error(self, exc: Exception, req: CanonicalRequest | None = None) -> GatewayError:
        # 错误信息会进事件流与响应体：全局密钥与这一轮的请求级密钥都要脱敏。
        secrets = list(self._api_keys.values())
        if req is not None:
            secrets.extend(secret.get_secret_value() for secret in req.credentials.values())
        return map_litellm_error(exc, secrets=secrets)


class Plugin(PluginBase):
    config_model = Config

    async def setup(self, ctx: Any) -> None:
        config: Config = ctx.config
        api_keys: dict[str, str] = {}
        for provider, reference in (config.api_keys or {}).items():
            # 只在 setup 时解析一次；密钥不进日志，也不进错误信息。
            try:
                api_keys[provider] = ctx.secrets.resolve(reference)
            except SecretNotConfigured as exc:
                # 这个厂商的密钥没配，就跳过这个厂商：多厂商共存时不该因为
                # 其中一个没填密钥就让整个插件起不来，真用到它时再报认证错误。
                # 清单没声明密钥名属于另一种错误，不在这里吞掉。
                ctx.logger.warning("厂商 %s 的密钥未配置，已跳过该厂商：%s", provider, exc)

        # 内核的厂商表也带密钥；厂商表是唯一事实来源，这里再取一遍，
        # 这样新增厂商只要改配置，不用在两处各写一遍。
        vendors = list(getattr(getattr(ctx.runtime, "config", None), "vendors", []) or [])
        for vendor in vendors:
            provider = getattr(vendor, "provider", "")
            reference = str(getattr(vendor, "key", "") or "").strip()
            if not provider or not reference or provider in api_keys:
                continue
            try:
                api_keys[provider] = ctx.secrets.resolve(reference)
            except SecretNotConfigured as exc:
                ctx.logger.warning("厂商 %s 的密钥未配置，已跳过该厂商：%s", provider, exc)
            except PermissionDenied as exc:
                # 插件清单没声明这个密钥名：新增厂商要同时把密钥名加进清单。
                ctx.logger.warning("厂商 %s 的密钥没在插件清单里声明，已跳过：%s", provider, exc)

        self.provider = LiteLLMProvider(config, api_keys)
        # litellm 导入要 1~3 秒，放线程里预热，别卡住事件循环。
        await asyncio.to_thread(litellm)
        # 优先级高于默认的 0：装别的适配器插件时，litellm 仍是默认实现
        # （要换实现请用配置里的 capabilities 段显式绑定）。
        ctx.capabilities.provide("llm_provider", self.provider, priority=10)

    async def teardown(self) -> None:
        self.provider = None  # type: ignore[assignment]
