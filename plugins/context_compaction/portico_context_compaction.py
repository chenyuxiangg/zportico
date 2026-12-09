"""context.compaction：长对话的上下文压缩。

对标 deepseek-harness 的 `packages/compaction`：压缩是独立能力，只在两种
情况下被触发——token 压力上升（`pressure`）与上游确认溢出（`context-overflow`）。
被裁掉的内容**只写日志、不进模型**，模型这一轮看不到它，但事件流里留有痕迹。

与 dsh 的差别（本轮刻意简化，能力层归 M3）：

- dsh 用模型把旧历史**摘要**成一条消息；这里只做**裁剪**（丢掉最旧的消息），
  不额外调模型——省一次往返，也省一次成本。
- dsh 的压缩改的是 session surface（会话表面）；这里裁的是**这一次请求**
  的 items，会话历史照旧完整存在库里，用户仍能翻到全部消息。
"""
from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.compaction import (
    CompactionPolicy,
    CompactionResult,
    CompactionTrigger,
    dropped_records,
    estimate_request_tokens,
    select_keep_slice,
    truncate_oversized_items,
)
from portico.kernel.types import CanonicalRequest, Deployment
from portico.sdk import PluginBase

LOGGER = logging.getLogger("portico.plugin.context.compaction")

#: 目录里查不到窗口时用的兜底值：按 128K 算，够保守。
FALLBACK_CONTEXT_WINDOW = 128000


class Config(BaseModel):
    """插件配置（`~/.portico/portico.yaml` 的 `plugins.context.compaction.config`）。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    #: 预估 token 超过窗口的这个比例就压。
    pressure_ratio: float = 0.75
    #: 给模型输出留的空间（按窗口比例）。
    output_reserve_ratio: float = 0.15
    #: 至少保留最近多少条消息。
    keep_recent_items: int = 8
    #: 压缩后至少留下这么多条，否则不压。
    min_kept_items: int = 4
    #: 查不到窗口时的兜底值。
    fallback_context_window: int = FALLBACK_CONTEXT_WINDOW
    #: 溢出触发时压到当前估算值的这个比例（上游说装不下，就按实际量收敛）。
    overflow_shrink_ratio: float = 0.5
    #: 逐个型号覆盖上下文窗口（目录里查不到的型号在这里补）。
    context_windows: dict[str, int] = Field(default_factory=dict)


class ContextCompactor:
    """压缩能力的实现。"""

    def __init__(self, config: Config, *, catalog: Any = None) -> None:
        self._cfg = config
        self._catalog = catalog

    # ---------- 上下文窗口 ----------

    def _context_window(self, deployment: Deployment | None) -> int:
        """这个部署的上下文窗口。

        优先用注册表里显式声明的 `caps.context_window`；其次查模型目录
        （目录是动态发现的，LiteLLM 表里有的型号都有）；都没有就用兜底值。
        """
        if deployment is None:
            return self._cfg.fallback_context_window
        key = f"{deployment.provider}/{deployment.model}"
        override = self._cfg.context_windows.get(key)
        if override:
            return override
        if deployment.caps and deployment.caps.context_window:
            return deployment.caps.context_window
        found = self._catalog_window(deployment)
        if found:
            return found
        return self._cfg.fallback_context_window

    def _catalog_window(self, deployment: Deployment) -> int | None:
        """从模型目录里查这个型号的上下文窗口。"""
        if self._catalog is None:
            return None
        try:
            vendors = self._catalog.vendors
        except Exception:  # noqa: BLE001 - 目录不可用就当查不到
            return None
        for vendor in vendors:
            if vendor.provider != deployment.provider:
                continue
            for model in vendor.models:
                if model.model_id == deployment.model and model.context_window:
                    return int(model.context_window)
        return None

    # ---------- 压缩 ----------

    async def compact(
        self,
        req: CanonicalRequest,
        *,
        deployment: Deployment | None = None,
        trigger: CompactionTrigger = "pressure",
    ) -> CompactionResult:
        """按预算裁剪历史；不需要压时原样返回。

        `trigger` 决定激进程度：压力触发按阈值裁；溢出触发则不留缓冲，
        尽量裁到只剩最近几条——上游已经明说装不下了，这时候不能手软。
        """
        if not self._cfg.enabled:
            return CompactionResult(request=req, trigger=trigger)

        window = self._context_window(deployment)
        policy = CompactionPolicy(
            pressure_ratio=self._cfg.pressure_ratio,
            output_reserve_ratio=self._cfg.output_reserve_ratio,
            keep_recent_items=self._cfg.keep_recent_items,
            min_kept_items=self._cfg.min_kept_items,
        )
        before = estimate_request_tokens(req)
        if trigger == "pressure" and not policy.should_compact(before, window):
            return CompactionResult(
                request=req,
                kept_items=len(req.items),
                estimated_tokens_before=before,
                estimated_tokens_after=before,
                context_window=window,
                trigger=trigger,
            )

        # 溢出触发：上游已经明说装不下了，这时候要压得比正常阈值更狠。
        # 预算取两者的较小值：
        # - 按窗口算的预算（窗口可能本来就填错了，但通常是上界）；
        # - 当前请求估算值的一半（按实际量收敛，不信可能失真的窗口）。
        # 两者取严，才能既救得回来又不至于比正常触发还松。
        budget = policy.budget_for(window)
        keep_recent = self._cfg.keep_recent_items
        min_kept = self._cfg.min_kept_items
        if trigger == "context-overflow":
            budget = max(1, min(budget, int(before * self._cfg.overflow_shrink_ratio)))
            keep_recent = min(keep_recent, min_kept)
            min_kept = 1

        items = req.items
        if not items:
            return CompactionResult(
                request=req,
                kept_items=0,
                estimated_tokens_before=before,
                estimated_tokens_after=before,
                context_window=window,
                trigger=trigger,
            )

        start, kept_tokens = select_keep_slice(
            items,
            budget=budget,
            keep_recent_items=keep_recent,
            min_kept_items=min_kept,
        )
        kept_items = items[start:] if start > 0 else list(items)
        dropped = dropped_records(items, start) if start > 0 else []

        # 丢掉历史还是装不下（单条消息就比窗口还大）：截断过长消息的正文。
        kept_items, truncated = truncate_oversized_items(
            kept_items,
            budget=budget,
            keep_tail_items=min_kept,
        )
        if truncated:
            dropped.extend(truncated)

        if not dropped:
            # 没什么可裁的，保持原样。
            return CompactionResult(
                request=req,
                kept_items=len(items),
                estimated_tokens_before=before,
                estimated_tokens_after=before,
                context_window=window,
                trigger=trigger,
            )

        # 裁剪只动 items：system_blocks 与工具定义原样保留。
        compacted = req.model_copy(update={"items": kept_items})
        after = estimate_request_tokens(compacted)
        LOGGER.info(
            "压缩历史：触发 %s，裁掉 %d 条（其中 %d 条截断），估算 %d → %d token（窗口 %d）",
            trigger,
            len(dropped),
            len(truncated),
            before,
            after,
            window,
        )
        return CompactionResult(
            request=compacted,
            dropped=dropped,
            kept_items=len(kept_items),
            estimated_tokens_before=before,
            estimated_tokens_after=after,
            context_window=window,
            trigger=trigger,
        )


class Plugin(PluginBase):
    """context.compaction 插件：提供 `context_compactor` 能力。"""

    config_model = Config

    def __init__(self) -> None:
        self._compactor: ContextCompactor | None = None

    async def setup(self, ctx: Any) -> None:
        catalog = getattr(ctx.runtime, "catalog", None)
        self._compactor = ContextCompactor(ctx.config, catalog=catalog)
        ctx.capabilities.provide("context_compactor", self._compactor, priority=10)

    async def teardown(self) -> None:
        self._compactor = None
