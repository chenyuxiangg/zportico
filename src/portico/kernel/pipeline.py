"""请求管线：把一次模型调用拆成钩子与能力之间的固定步骤。

on_request → on_llm_pre → on_route → 适配器调用 → on_stream_event → on_llm_post
"""
from __future__ import annotations

import asyncio
import itertools
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from .errors import CapabilityNotFound, Conflict, GatewayError, NoCandidate, UpstreamError
from .hooks import DROP
from .types import (
    CanonicalRequest,
    CanonicalResponse,
    ContentPart,
    Deployment,
    Item,
    RequestContext,
    StreamEvent,
    Usage,
)

# 单条消息在请求摘要里最多留多少字符；超了截断并标记。
_MAX_ITEM_TEXT = 8000


def summarize_item(item: Item) -> dict[str, Any]:
    """一条消息的摘要：模型这一轮实际收到的内容。"""
    parts: list[dict[str, Any]] = []
    for part in item.content:
        text = part.text or ""
        truncated = len(text) > _MAX_ITEM_TEXT
        parts.append(
            {
                "type": part.type,
                "chars": len(text),
                "text": text[:_MAX_ITEM_TEXT],
                "truncated": truncated,
                "mime_type": part.mime_type,
            }
        )
    return {
        "type": item.type,
        "role": item.role,
        "name": item.name,
        "call_id": item.call_id,
        "parts": parts,
    }


def summarize_request(req: CanonicalRequest, *, requested_model: str | None = None) -> dict[str, Any]:
    """请求摘要：模型这一轮实际收到的东西。

    记的是「模型看到了什么」：系统块、工具定义、路由结果、以及每条消息的内容。
    on_llm_pre 钩子注入的东西也在里面，所以上下文注入是可审计的。
    requested_model 是客户端要的别名，model 是路由之后真正用的部署。
    """
    return {
        "requested_model": requested_model,
        "model": req.model,
        "deployment": req.deployment.model_dump(mode="json") if req.deployment else None,
        "system_blocks": [block.model_dump(mode="json") for block in req.system_blocks],
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "requires_approval": tool.requires_approval,
                "parameters": tool.parameters,
            }
            for tool in req.tools
        ],
        "items": [summarize_item(item) for item in req.items],
        "params": req.params.model_dump(mode="json"),
        "required_caps": sorted(req.required_caps),
        "metadata": req.metadata,
    }


class ConcurrencyGate:
    """全局并发槽（超出排队）+ 同一会话只允许一个生成。"""

    def __init__(self, limit: int) -> None:
        self._sem = asyncio.Semaphore(max(1, limit))
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def slot(self, conversation_id: str | None) -> AsyncIterator[None]:
        lock = self._locks.setdefault(conversation_id, asyncio.Lock()) if conversation_id else None
        if lock is not None and lock.locked():
            raise Conflict("同一会话同时只允许一个生成")
        async with self._sem:
            if lock is None:
                yield
                return
            await lock.acquire()
            try:
                yield
            finally:
                lock.release()


@dataclass
class _RunState:
    texts: dict[int, list[str]] = field(default_factory=dict)
    reasonings: dict[int, list[str]] = field(default_factory=dict)
    tool_calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)
    finish_reason: str | None = None
    ttft_ms: int | None = None

    def absorb(self, ev: StreamEvent) -> None:
        if ev.type == "text.delta":
            self.texts.setdefault(ev.index, []).append(ev.text or "")
        elif ev.type == "reasoning.delta":
            self.reasonings.setdefault(ev.index, []).append(ev.text or "")
        elif ev.type in ("tool_call.delta", "tool_call.done"):
            key = ev.call_id or ev.name or str(len(self.tool_calls))
            call = self.tool_calls.setdefault(key, {"name": ev.name, "arguments": None, "buffer": []})
            if ev.name:
                call["name"] = ev.name
            if ev.type == "tool_call.delta" and ev.text:
                call["buffer"].append(ev.text)
            if ev.type == "tool_call.done":
                call["arguments"] = ev.arguments
        elif ev.type == "usage" and ev.usage is not None:
            self.usage = ev.usage
        elif ev.type == "end":
            self.finish_reason = ev.finish_reason

    def items(self) -> list[Item]:
        items: list[Item] = []
        for index in sorted(self.reasonings):
            text = "".join(self.reasonings[index])
            if text:
                items.append(Item(type="reasoning", content=[ContentPart(type="text", text=text)]))
        for index in sorted(self.texts):
            text = "".join(self.texts[index])
            if text:
                items.append(Item(type="message", role="assistant", content=[ContentPart(type="text", text=text)]))
        for call_id, call in self.tool_calls.items():
            args = call.get("arguments")
            if args is None and call.get("buffer"):
                raw = "".join(call["buffer"])
                try:
                    args = json.loads(raw)
                except json.JSONDecodeError:
                    args = {"_raw": raw}
            items.append(Item(type="function_call", call_id=call_id, name=call.get("name"), arguments=args or {}))
        return items


class ChatPipeline:
    def __init__(self, kernel: Any) -> None:
        self._k = kernel

    # ---------- 路由与适配器选择 ----------

    @staticmethod
    def _caps_ok(deployment: Deployment, required: set[str]) -> bool:
        if not required or deployment.caps is None:
            return True  # 未声明能力时不过滤；能力探测在后续里程碑补齐
        return all(deployment.caps.supports(cap) is not False for cap in required)

    async def _route(self, req: CanonicalRequest) -> Deployment:
        candidates = [d for d in self._k.registry.resolve(req.model) if self._caps_ok(d, req.required_caps)]
        if not candidates:
            raise NoCandidate(
                f"没有满足要求的模型部署：{req.model or '默认'}（所需能力：{sorted(req.required_caps)}）"
            )
        chosen = await self._k.hooks.first_result("on_route", req=req, candidates=candidates)
        return chosen if isinstance(chosen, Deployment) else candidates[0]

    def _provider_for(self, deployment: Deployment) -> Any:
        if deployment.adapter:
            impl = self._k.capabilities.get_from(deployment.adapter, "llm_provider")
            if impl is None:
                raise CapabilityNotFound(f"部署指定的适配器 {deployment.adapter} 不可用")
            return impl
        return self._k.capabilities.require("llm_provider")

    @staticmethod
    def _error_events(err: GatewayError, seq: itertools.count, request_id: str) -> list[StreamEvent]:
        return [
            StreamEvent(
                type="error",
                seq=next(seq),
                request_id=request_id,
                code=err.code,
                message=err.message,
                retryable=err.retryable,
            ),
            StreamEvent(type="end", seq=next(seq), request_id=request_id, finish_reason="error"),
        ]

    async def _finalize(self, req: CanonicalRequest, resp: CanonicalResponse, rc: RequestContext) -> None:
        kernel = self._k
        try:
            await kernel.hooks.serial("on_llm_post", req=req, resp=resp)
        finally:
            await kernel.events.publish("llm.completed", resp.model_dump())
            await kernel.events.publish(
                "request.finished",
                {
                    "request_id": req.id,
                    "trace_id": req.trace_id,
                    "status": resp.status,
                    "latency_ms": resp.latency_ms,
                },
            )
            if resp.status == "completed" and req.conversation_id:
                await kernel.events.publish(
                    "conversation.turn_completed",
                    {"conversation_id": req.conversation_id, "request_id": req.id},
                )

    # ---------- 流式 ----------

    async def stream(self, req: CanonicalRequest, rc: RequestContext) -> AsyncIterator[StreamEvent]:
        kernel = self._k
        seq = itertools.count(1)
        started = time.monotonic()
        state = _RunState()
        bound = req
        status = "completed"
        error: dict[str, Any] | None = None
        completed = False
        await kernel.events.publish(
            "request.started",
            {
                "request_id": req.id,
                "trace_id": req.trace_id,
                "client": rc.client,
                "endpoint": rc.endpoint,
                "conversation_id": req.conversation_id,
            },
        )
        try:
            async with kernel.gate.slot(req.conversation_id):
                await kernel.hooks.serial("on_request", rc=rc)
                transformed = await kernel.hooks.transform("on_llm_pre", req, req=req)
                if transformed is not DROP and transformed is not None:
                    bound = transformed
                deployment = await self._route(bound)
                provider = self._provider_for(deployment)
                bound = bound.for_deployment(deployment)
                # 请求侧留痕：模型这一轮实际收到的东西（系统块、工具、消息、路由结果）
                await kernel.events.publish(
                    "request.bound",
                    {
                        "request_id": bound.id,
                        "conversation_id": bound.conversation_id,
                        "request": summarize_request(bound, requested_model=req.model),
                    },
                )
                upstream = provider.stream(bound).__aiter__()
                try:
                    async for ev in upstream:
                        if state.ttft_ms is None and ev.type != "start":
                            state.ttft_ms = int((time.monotonic() - started) * 1000)
                        result = await kernel.hooks.transform("on_stream_event", ev, req=bound, ev=ev)
                        if result is DROP:
                            continue
                        ev = result
                        state.absorb(ev)
                        ev.seq = next(seq)
                        ev.request_id = req.id
                        await kernel.events.publish(
                            "llm.chunk",
                            {"request_id": req.id, "trace_id": req.trace_id, "event": ev.model_dump()},
                        )
                        yield ev
                finally:
                    aclose = getattr(upstream, "aclose", None)
                    if aclose is not None:
                        await aclose()
                completed = True
        except GatewayError as err:
            status, error = "failed", err.to_dict(req.id)["error"]
            await kernel.hooks.serial("on_error", rc=rc, err=err)
            for ev in self._error_events(err, seq, req.id):
                yield ev
        except (GeneratorExit, asyncio.CancelledError):
            status = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001
            err = UpstreamError(f"模型调用失败：{exc}")
            status, error = "failed", err.to_dict(req.id)["error"]
            await kernel.hooks.serial("on_error", rc=rc, err=err)
            for ev in self._error_events(err, seq, req.id):
                yield ev
        finally:
            deployment = bound.deployment
            resp = CanonicalResponse(
                request_id=req.id,
                trace_id=req.trace_id,
                conversation_id=req.conversation_id,
                alias=req.model or None,
                provider=deployment.provider if deployment else None,
                model=deployment.model if deployment else None,
                items=state.items() if status != "failed" else [],
                usage=state.usage,
                finish_reason=state.finish_reason or (None if completed else status),
                status=status,  # type: ignore[arg-type]
                ttft_ms=state.ttft_ms,
                latency_ms=int((time.monotonic() - started) * 1000),
                error=error,
            )
            if completed:
                await self._finalize(bound, resp, rc)
            else:
                # 取消或失败时用后台任务收尾，保证"已产生的 token 照常记账"
                kernel.track(asyncio.create_task(self._finalize(bound, resp, rc)))

    # ---------- 非流式 ----------

    async def complete(self, req: CanonicalRequest, rc: RequestContext) -> CanonicalResponse:
        kernel = self._k
        started = time.monotonic()
        bound = req
        resp: CanonicalResponse | None = None
        await kernel.events.publish(
            "request.started",
            {"request_id": req.id, "trace_id": req.trace_id, "client": rc.client, "endpoint": rc.endpoint},
        )
        try:
            async with kernel.gate.slot(req.conversation_id):
                await kernel.hooks.serial("on_request", rc=rc)
                transformed = await kernel.hooks.transform("on_llm_pre", req, req=req)
                if transformed is not DROP and transformed is not None:
                    bound = transformed
                deployment = await self._route(bound)
                provider = self._provider_for(deployment)
                bound = bound.for_deployment(deployment)
                result = await provider.complete(bound)
                resp = result.model_copy(
                    update={
                        "request_id": req.id,
                        "trace_id": req.trace_id,
                        "conversation_id": req.conversation_id,
                        "alias": req.model or None,
                        "provider": deployment.provider,
                        "model": deployment.model,
                        "status": "completed",
                        "latency_ms": int((time.monotonic() - started) * 1000),
                    }
                )
        except GatewayError as err:
            await kernel.hooks.serial("on_error", rc=rc, err=err)
            resp = self._failed_response(req, err, started)
        except Exception as exc:  # noqa: BLE001
            err = UpstreamError(f"模型调用失败：{exc}")
            await kernel.hooks.serial("on_error", rc=rc, err=err)
            resp = self._failed_response(req, err, started)
        await self._finalize(bound, resp, rc)
        return resp

    @staticmethod
    def _failed_response(req: CanonicalRequest, err: GatewayError, started: float) -> CanonicalResponse:
        return CanonicalResponse(
            request_id=req.id,
            trace_id=req.trace_id,
            conversation_id=req.conversation_id,
            alias=req.model or None,
            status="failed",
            error=err.to_dict(req.id)["error"],
            latency_ms=int((time.monotonic() - started) * 1000),
        )
