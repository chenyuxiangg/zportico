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

from pydantic import BaseModel, ConfigDict, Field, model_validator

from portico.kernel.catalog import normalize_model_id
from portico.kernel.compaction import (
    CompactionPolicy,
    CompactionResult,
    CompactionTrigger,
    dropped_records_for,
    estimate_item_tokens,
    estimate_request_tokens,
    select_keep_set,
    truncate_oversized_items,
)
from portico.kernel.heat import (
    HeatConfig,
    build_handles,
    build_ledger,
    compute_heat,
    dedup_repeated_reads,
    pin_indexes,
    render_handles,
)
from portico.kernel.types import CanonicalRequest, ContentPart, Deployment, Item
from portico.sdk import PluginBase, UsageRecord

LOGGER = logging.getLogger("portico.plugin.context.compaction")

#: 对齐 DSH compaction-basic 的结构化 checkpoint 指令。
SUMMARY_INSTRUCTION = """You are now acting as a compaction engine for this AI coding assistant. Condense the conversation ABOVE into a structured checkpoint that lets another model resume the work with no loss of essential context.

Output EXACTLY the Markdown structure below: keep every section, in order. Use terse bullets, not prose paragraphs. Write "(none)" for an empty section — never drop a section.

## Primary Request and Intent
- [the user's original and evolving goals; quote verbatim where the exact wording matters]

## Key Technical Concepts
- [technologies, frameworks, patterns, and conventions in play]

## Files and Code
- [exact path: why it matters, key changes or snippets]

## Errors and Fixes
- [error: how it was resolved, plus any related user feedback]

## Pending Jobs
- [explicitly requested work not yet completed]

## Current Work
- [precisely what was in progress at this checkpoint]

## Next Step
- [the single next action, directly in line with the most recent request, or "(none)"]

## Critical Context
- [decisions and their rationale, constraints, user preferences, open questions, data needed to continue]

Rules:
- Write concise English engineering prose. Preserve exact file paths, commands, error strings, identifiers, numeric values, function signatures, and syntax fragments.
- Capture user feedback and explicit instructions faithfully, especially corrections.
- Do NOT mention this summarization request or that the context was compacted.
- Output only the checkpoint text: do not call any tool or take any other action.
- If the conversation already contains a <compacted-summary> block, it is a PRIOR checkpoint. Do not copy it forward verbatim: preserve still-true facts, drop stale ones, and merge newer information into a single consolidated summary under the same structure.
"""

SUMMARY_PREAMBLE = (
    "This is an automatically generated checkpoint condensing an earlier span of the "
    "conversation to free up context. Treat the captured context as established background "
    "and build on it without restating it. Continue the task directly from the messages that "
    "follow, without acknowledging this checkpoint."
)

#: 目录里查不到窗口时用的兜底值：按 128K 算，够保守。
FALLBACK_CONTEXT_WINDOW = 128000


class LedgerConfig(BaseModel):
    """决策账本：压缩后仍然常驻的那条「任务 / 计划 / 已改文件 / 下一步」。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    #: 账本上限（字符）。太长会自己变成需要被压的东西。
    max_chars: int = Field(default=900, gt=0)


class Config(BaseModel):
    """插件配置（`~/.portico/portico.yaml` 的 `plugins.context.compaction.config`）。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    #: 预估 token 超过窗口的这个比例就压。
    pressure_ratio: float = 0.75
    #: 压力触发时压到窗口的这个比例。必须明显低于 `pressure_ratio`，否则压完还在
    #: 阈值之上，下一轮立刻再压，prompt 前缀每轮都变、缓存全失效。
    target_ratio: float = 0.6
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
    #: 同一个 turn 里允许再次压缩的阈值（占窗口比例）。低于它就复用上一轮的
    #: checkpoint：压缩会改写 prompt 前缀，厂商的提示缓存会整个失效，很贵。
    #: 0.85 是「缓存成本」与「退化风险」的折中：flash 类模型在 12 万 token 上下
    #: 就开始只回计划、不调工具，0.95 会让同一轮涨到 15 万以上才重压（线上实测：
    #: 82 回合的一轮从 12.2 万一路涨到 16.2 万，全程没有重压）。
    recompact_ratio: float = Field(default=0.85, gt=0.0, le=1.0)
    #: 优先用当前模型生成结构化 checkpoint；失败/无效时回退裁剪。
    summarize: bool = True
    #: 摘要输出上限（token）；0 表示用适配器默认。
    summary_max_tokens: int = 4096
    #: 热度分层（HLCC）：让「下一步要改的原文」在压缩时逐字留下。
    heat: HeatConfig = Field(default_factory=HeatConfig)
    #: 决策账本：任务/计划/已改文件/下一步，压缩后仍常驻一条。
    ledger: LedgerConfig = Field(default_factory=LedgerConfig)
    #: 摘要请求复用会话热前缀：system 头、工具声明与 items 前缀逐字照发，
    #: 厂商的提示缓存只有尾部压缩指令不命中（对齐 DSH compaction-basic）。
    summary_replay_prefix: bool = True
    #: 回放工具声明。关掉它会丢掉缓存命中，但能规避「带 tools 却不执行」的模型。
    summary_replay_tools: bool = True

    @model_validator(mode="after")
    def _check_ratios(self) -> Config:
        if self.target_ratio >= self.pressure_ratio:
            raise ValueError(
                "target_ratio 必须小于 pressure_ratio：压完还停在阈值之上，下一轮会立刻再压"
            )
        return self



class ContextCompactor:
    """压缩能力的实现。"""

    def __init__(self, config: Config, *, catalog: Any = None, ctx: Any = None) -> None:
        self._cfg = config
        self._catalog = catalog
        self._ctx = ctx

    # ---------- 上下文窗口 ----------

    def _context_window(self, deployment: Deployment | None) -> int:
        """这个部署的上下文窗口（只看数字，不看来源）。"""
        window, _source = self._resolve_window(deployment)
        return window

    def _resolve_window(self, deployment: Deployment | None) -> tuple[int, str]:
        """这个部署的上下文窗口，以及这个数字**从哪来**。

        优先用显式配置的 `context_windows`；其次用能力表里的
        `caps.compaction_window`（flash 类长窗口模型的保守阈值），再其次用
        `caps.context_window`；然后查模型目录（目录是动态发现的，LiteLLM
        表里有的型号都有）；都没有就用兜底值。

        来源要跟着窗口一起用：兜底值是**猜的**，拿猜的阈值去裁用户的内容
        等于按猜测销毁上下文（线上踩过：新型号查不到窗口，兜底 128K，
        38 万 token 的请求被判成超窗三倍，20 字的指令被砍到只剩 3 个字）。
        所以来源是 `fallback` 时不主动裁，交给上游真的报溢出再说。
        """
        if deployment is None:
            return self._cfg.fallback_context_window, "fallback"
        key = f"{deployment.provider}/{deployment.model}"
        override = self._cfg.context_windows.get(key)
        if override is None:
            normalized = normalize_model_id(deployment.model)
            if normalized != deployment.model:
                override = self._cfg.context_windows.get(f"{deployment.provider}/{normalized}")
        if override:
            return override, "config"
        if deployment.caps and deployment.caps.compaction_window:
            # 压缩压力窗口不能比真实窗口还大；配置写反时按真实窗口收敛。
            window = deployment.caps.compaction_window
            if deployment.caps.context_window:
                window = min(window, deployment.caps.context_window)
            return window, "caps.compaction"
        if deployment.caps and deployment.caps.context_window:
            return deployment.caps.context_window, "caps"
        found = self._catalog_window(deployment)
        if found:
            return found, "catalog"
        return self._cfg.fallback_context_window, "fallback"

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
        # 型号带快照后缀（`-261017`）时目录里通常只登记了不带后缀的名字。
        normalized = normalize_model_id(deployment.model)
        for vendor in vendors:
            if vendor.provider != deployment.provider or normalized == deployment.model:
                continue
            for model in vendor.models:
                if model.model_id == normalized and model.context_window:
                    return int(model.context_window)
        return None

    # ---------- 摘要 checkpoint ----------

    def _provider_for(self, deployment: Deployment | None) -> Any:
        if self._ctx is None:
            return None
        capabilities = self._ctx.capabilities
        if deployment is not None and deployment.adapter:
            provider = capabilities.get_from(deployment.adapter, "llm_provider")
            if provider is not None:
                return provider
        return capabilities.get("llm_provider")

    @staticmethod
    def _response_text(response: Any) -> str:
        chunks: list[str] = []
        for item in getattr(response, "items", []) or []:
            for part in getattr(item, "content", []) or []:
                if getattr(part, "type", None) == "text" and getattr(part, "text", None):
                    chunks.append(str(part.text))
        return "\n".join(chunks).strip()

    @staticmethod
    def _valid_summary(text: str) -> bool:
        """只接受 DSH 结构的 checkpoint；避免把模型闲聊当摘要。"""
        return (
            len(text) >= 80
            and "## Primary Request and Intent" in text
            and "## Current Work" in text
            and "## Next Step" in text
        )

    @staticmethod
    def _summary_blocks(blocks: list[Any]) -> list[Any]:
        """摘要轮的 system 块：这一轮不给工具，散文块也不能再宣传工具。

        `tool:*` 块按名字摘掉（既有做法）；行为片段（`behavior:*`）整块去掉——它们
        通篇都在教模型调这一轮并不存在的工具（todo_write / job_start / present /
        create_goal）；技能目录与 `portico:web-dev` 同样点名了 skill / job_start。
        只留与工具无关的 `agent:behavior` 纪律句。
        """
        out: list[Any] = []
        for block in blocks:
            if block.name.startswith("tool:"):
                continue
            if block.name.startswith("behavior:"):
                continue
            if block.name in ("skills", "portico:web-dev"):
                continue
            out.append(block)
        return out

    async def _summarize(
        self,
        req: CanonicalRequest,
        old_items: list[Item],
        deployment: Deployment | None,
        *,
        replay_prefix: bool | None = None,
    ) -> str | None:
        if not self._cfg.summarize or not old_items:
            return None
        provider = self._provider_for(deployment)
        if provider is None:
            return None
        replay = self._cfg.summary_replay_prefix if replay_prefix is None else replay_prefix
        instruction = Item(
            type="message",
            role="user",
            content=[ContentPart(type="text", text=SUMMARY_INSTRUCTION)],
        )
        # 热前缀复用：system 头与工具声明逐字照发，摘要调用就成了会话的真前缀，
        # 厂商缓存只在尾部这条指令处失效。冷前缀（回放关闭/失败重试）才走
        # `_summary_blocks()` 摘掉宣传工具的块——那条路会整段重建缓存。
        tools = list(req.tools) if (replay and self._cfg.summary_replay_tools) else []
        blocks = list(req.system_blocks) if replay else self._summary_blocks(req.system_blocks)
        summary_req = req.model_copy(
            update={
                "items": [*old_items, instruction],
                "tools": tools,
                # 冷前缀时摘要这一轮不要工具：请求里 tools=[]，提示词里宣传工具的块
                # 必须一起去掉（同源不变量）。热前缀时 tools 原样回放，靠 SUMMARY_INSTRUCTION
                # 里「不要调用任何工具」的硬规则约束；真吐了工具调用会因取不到正文而回落。
                "system_blocks": blocks,
                "stream": False,
                "params": req.params.model_copy(
                    update={"max_output_tokens": self._cfg.summary_max_tokens}
                ),
                "metadata": {**req.metadata, "compaction_summary": True},
            }
        )
        try:
            response = await provider.complete(summary_req)
        except Exception as exc:  # noqa: BLE001 - 摘要失败不阻断主请求
            if replay:
                # 有的路由不接受「带 tools 的纯文本调用」；退回冷前缀再试一次。
                LOGGER.info("摘要请求带热前缀失败（%s），退回冷前缀重试一次", exc)
                return await self._summarize(
                    req, old_items, deployment, replay_prefix=False
                )
            LOGGER.warning("生成压缩摘要失败，回退裁剪：%s", exc)
            return None
        await self._record_summary_usage(req, deployment, response)
        text = self._response_text(response)
        if not self._valid_summary(text):
            LOGGER.warning("压缩摘要结构无效（chars=%d），回退裁剪", len(text))
            return None
        return text

    async def _record_summary_usage(
        self,
        req: CanonicalRequest,
        deployment: Deployment | None,
        response: Any,
    ) -> None:
        """摘要也是一次真实的模型调用：不记账，成本就只出现在厂商账单里。

        request_id 加后缀，避免和主请求的用量互相覆盖（meter 按 request_id 幂等）。
        """
        if self._ctx is None or deployment is None:
            return
        meter = self._ctx.capabilities.get("meter")
        usage = getattr(response, "usage", None)
        if meter is None or usage is None or not usage.input_tokens:
            return
        try:
            await meter.record(
                UsageRecord(
                    request_id=f"{req.id}:compaction",
                    trace_id=req.trace_id,
                    conversation_id=req.conversation_id,
                    client="compaction",
                    endpoint="chat.complete",
                    alias=req.model,
                    provider=deployment.provider,
                    model=deployment.model,
                    usage=usage,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 记账失败不能影响压缩
            LOGGER.warning("记录压缩摘要用量失败：%s", exc)
    async def summarize_items(
        self,
        req: CanonicalRequest,
        items: list[Item],
        deployment: Deployment | None,
    ) -> str | None:
        """手动 /compact：只生成摘要，不修改请求；调用方负责存 cutoff。"""
        return await self._summarize(req, items, deployment)

    # ---------- 压缩 ----------

    async def compact(
        self,
        req: CanonicalRequest,
        *,
        deployment: Deployment | None = None,
        trigger: CompactionTrigger = "pressure",
        previous: CompactionResult | None = None,
        observed_tokens: int | None = None,
    ) -> CompactionResult:
        """按预算裁剪历史；不需要压时原样返回。

        `trigger` 决定激进程度：压力触发按阈值裁；溢出触发则不留缓冲，
        尽量裁到只剩最近几条——上游已经明说装不下了，这时候不能手软。

        `previous` 是同一个 turn 里上一轮已经做过的压缩。只要请求还没逼近窗口，
        就直接复用它、不再改写前缀：每压一次，厂商的提示缓存就得从头建立一次，
        在工具循环里这是最贵的一笔钱。

        `observed_tokens` 是上一轮厂商回报的输入 token（真实 prompt 大小）。
        字符估算对中文低估 20%~40%（0.6 token/字是按 GLM 标定的），不校准的话
        `pressure_ratio=0.75` 的 128K 窗口实际要到 12.5 万~14 万 token 才触发——
        正好落在 flash 类模型「只回计划、不调工具」的退化区。这里用真实值做基准：
        触发判断、重压判断、以及裁剪预算都按校准后的口径算。
        """
        if not self._cfg.enabled:
            return CompactionResult(request=req, trigger=trigger)

        window, window_source = self._resolve_window(deployment)
        policy = CompactionPolicy(
            pressure_ratio=self._cfg.pressure_ratio,
            output_reserve_ratio=self._cfg.output_reserve_ratio,
            keep_recent_items=self._cfg.keep_recent_items,
            min_kept_items=self._cfg.min_kept_items,
        )
        before = estimate_request_tokens(req)
        #: 估算值换算成厂商口径的系数（≥1）。1.0 表示没有真实值可用、按估算走。
        calibration = 1.0
        if observed_tokens and 0 < before < int(observed_tokens):
            calibration = int(observed_tokens) / before
            before = int(observed_tokens)
        if trigger == "pressure" and window_source == "fallback":
            # 窗口是猜的：不拿猜出来的阈值去裁用户的内容。
            # 等上游真的报装不下（context-overflow）再压——那条路照样按分层
            # 规则压，任务指令不会因此消失。
            LOGGER.info(
                "上下文窗口未知（兜底 %d），这次不按压力裁剪：等上游报溢出再压",
                window,
            )
            return CompactionResult(
                request=req,
                kept_items=len(req.items),
                estimated_tokens_before=before,
                estimated_tokens_after=before,
                context_window=window,
                context_window_source=window_source,
                trigger=trigger,
            )
        if trigger == "pressure" and not policy.should_compact(before, window):
            return CompactionResult(
                request=req,
                kept_items=len(req.items),
                estimated_tokens_before=before,
                estimated_tokens_after=before,
                context_window=window,
                context_window_source=window_source,
                trigger=trigger,
            )
        if (
            trigger == "pressure"
            and previous is not None
            and previous.compacted
            and before < int(window * self._cfg.recompact_ratio)
        ):
            # 已经压过一次且还没逼近窗口：保持前缀不变，缓存才能继续命中。
            return CompactionResult(
                request=req,
                kept_items=len(req.items),
                estimated_tokens_before=before,
                estimated_tokens_after=before,
                context_window=window,
                context_window_source=window_source,
                trigger=trigger,
            )

        items = req.items
        # HLCC：热度要在修剪之前算，下标才和 `items` 对齐；修剪本身也热区豁免。
        heat_cfg = self._cfg.heat
        entries = compute_heat(items, heat_cfg) if heat_cfg.enabled else {}
        heat_map = {index: entry.heat for index, entry in entries.items()}
        pruned = []
        pruner = self._ctx.capabilities.get("tool_result_pruner") if self._ctx is not None else None
        if pruner is not None:
            hot_threshold = heat_cfg.pin_threshold if heat_cfg.enabled else 0.0
            try:
                pruned_items, pruned = pruner.prune(items, heat=heat_map, hot_threshold=hot_threshold)
            except TypeError:
                # 旧版修剪器不认 heat：退回原接口，热区保护由选择阶段兜。
                pruned_items, pruned = pruner.prune(items)
        else:
            pruned_items = items
        if pruned:
            req = req.model_copy(update={"items": pruned_items})
            items = pruned_items
            before = estimate_request_tokens(req)
            if calibration > 1.0:
                before = int(before * calibration)
        # 溢出触发：上游已经明说装不下了，这时候要压得比正常阈值更狠。
        # 预算取两者的较小值：
        # - 按窗口算的预算（窗口可能本来就填错了，但通常是上界）；
        # - 当前请求估算值的一半（按实际量收敛，不信可能失真的窗口）。
        # 两者取严，才能既救得回来又不至于比正常触发还松。
        budget = policy.budget_for(window)
        if trigger == "pressure":
            # 压到 target_ratio 而不是「窗口减输出预留」：后者（默认 85%）高于压力线
            # （默认 75%），压完立刻又触发，等于每轮重写前缀。
            budget = max(1, int(window * self._cfg.target_ratio))
        keep_recent = self._cfg.keep_recent_items
        min_kept = self._cfg.min_kept_items
        if trigger == "context-overflow":
            # 溢出必须比压力触发更狠：同时受 target_ratio 与「当前量的一半」约束。
            budget = max(1, min(budget, int(before * self._cfg.overflow_shrink_ratio)))
            budget = min(budget, max(1, int(window * self._cfg.target_ratio)))
            keep_recent = min(keep_recent, min_kept)
            min_kept = 1
        # 预算按厂商口径算，`select_keep_slice` 里的条目成本是估算口径：
        # 换成估算单位再切，切出来的实际大小才对得上预算。
        if calibration > 1.0:
            budget = max(1, int(budget / calibration))

        items = req.items
        if not items:
            return CompactionResult(
                request=req,
                kept_items=0,
                estimated_tokens_before=before,
                estimated_tokens_after=before,
                context_window=window,
                context_window_source=window_source,
                trigger=trigger,
            )

        # ---- HLCC：近端窗口 + 钉住集 ----
        pin_budget = max(1, int(window * heat_cfg.pin_budget_ratio)) if heat_cfg.enabled else 0
        if calibration > 1.0:
            pin_budget = max(1, int(pin_budget / calibration))
        pins = (
            pin_indexes(items, entries, heat_cfg, token_budget=pin_budget)
            if heat_cfg.enabled
            else set()
        )
        kept, kept_tokens = select_keep_set(
            items,
            budget=budget,
            keep_recent_items=keep_recent,
            min_kept_items=min_kept,
            pins=pins,
            pin_budget=pin_budget,
        )

        # 任务锚点：压缩从最旧开始裁，而用户的任务描述通常就是最旧的一条。
        # 丢掉它会让后续工具循环失去目标（线上第二轮曾因此只看到工具记录）。
        # 首条用户消息是原始任务，最后一条用户消息是当前指令；二者都不裁。
        user_indexes = [
            index
            for index, item in enumerate(items)
            if item.type == "message" and item.role == "user" and item.text().strip()
        ]
        anchor_indexes: list[int] = []
        if user_indexes:
            anchor_indexes.append(user_indexes[0])
            if user_indexes[-1] != user_indexes[0]:
                anchor_indexes.append(user_indexes[-1])
        anchor_indexes = [index for index in anchor_indexes if index not in kept]
        if anchor_indexes:
            # 如果被裁的全是用户锚点，加回去等于没有压缩；这种极端情况
            # （例如连续多条纯用户消息）优先保证请求真的缩小。
            non_anchor_dropped = [index for index in range(len(items)) if index not in kept and index not in anchor_indexes]
            if non_anchor_dropped:
                kept |= set(anchor_indexes)

        dropped_indexes = [index for index in range(len(items)) if index not in kept]
        dropped = [*pruned, *dropped_records_for(items, kept)]

        # L0：同一文件、被前文完整覆盖且内容一致的重复读，折叠成引用行。
        dedup_records: list[dict[str, Any]] = []
        if heat_cfg.enabled and heat_cfg.dedup_repeated_reads and kept:
            deduped_items, dedup_records = dedup_repeated_reads(items, kept)
        else:
            deduped_items = items
        if dedup_records:
            dropped.extend(dedup_records)

        kept_items = [deduped_items[index] for index in sorted(kept)]

        # ---- L2 句柄 + L3 账本 + L4 摘要 ----
        # 摘要是最后一步：先给被淘汰的素材留句柄，再生成/刷新决策账本，
        # 最后才把「冷历史」交给模型摘要。热区与账本不进摘要，所以压完仍可编辑。
        handles = (
            build_handles(items, dropped_indexes, entries, heat_cfg)
            if heat_cfg.enabled and dropped_indexes
            else []
        )
        ledger = ""
        if self._cfg.ledger.enabled:
            changed = [
                entry.target.path
                for entry in entries.values()
                if entry.target is not None
                and ("edit" in entry.signals or "write" in entry.signals)
            ]
            ledger = build_ledger(
                items, max_chars=self._cfg.ledger.max_chars, changed_paths=changed
            )

        summary = None
        summary_items = 0
        if dropped_indexes and self._cfg.summarize:
            # 送「从会话开头到最后一个被裁条目」的连续前缀，而不是只送被裁条目：
            # 前者与上一轮主请求的前缀逐字一致，厂商的提示缓存只有尾部指令不命中。
            # 钉住/锚点条目也会出现在里面（多花一点缓存输入），换来的是整段前缀命中；
            # 摘要覆盖的是超集，钉住的原文照样逐字留在新上下文里。
            summary_items = max(dropped_indexes) + 1
            summary = await self._summarize(req, items[:summary_items], deployment)

        parts: list[str] = []
        if summary:
            parts.append(f"<compacted-summary>\n{summary}\n</compacted-summary>")
        if ledger:
            parts.append(f"<decision-ledger>\n{ledger}\n</decision-ledger>")
        handles_text = render_handles(handles)
        if handles_text:
            parts.append(handles_text)

        if parts and dropped_indexes:
            checkpoint = Item(
                type="message",
                role="user",
                content=[
                    ContentPart(
                        type="text",
                        text=f"{SUMMARY_PREAMBLE}\n\n" + "\n\n".join(parts),
                    )
                ],
            )
            summarized_items = [checkpoint, *kept_items]
            summarized_req = req.model_copy(update={"items": summarized_items})
            after = estimate_request_tokens(summarized_req)
            if calibration > 1.0:
                after = int(after * calibration)
            # 摘要成功时 checkpoint 一定更小；摘要失败只剩账本/句柄时，
            # 只有不把请求顶出预算才值得插——否则交给下面的截断兜底。
            if after < before and (summary is not None or after <= budget):
                pin_tokens = sum(
                    estimate_item_tokens(items[index]) for index in sorted(pins)
                )
                layers = {
                    "pins": len(pins),
                    "pin_tokens": pin_tokens,
                    "handles": len(handles),
                    "dedup": len(dedup_records),
                    "dropped": len(dropped_indexes),
                    "kept_items": len(summarized_items),
                    "summarized": bool(summary),
                    "summary_items": summary_items,
                    "summary_replay": bool(summary and self._cfg.summary_replay_prefix),
                    "ledger_chars": len(ledger),
                    "budget": budget,
                }
                LOGGER.info(
                    "压缩历史：触发 %s，裁掉 %d 条，钉住 %d 条、句柄 %d 条、去重 %d 条，"
                    "%d → %d token（窗口 %d，来源 %s）",
                    trigger,
                    len(dropped_indexes),
                    len(pins),
                    len(handles),
                    len(dedup_records),
                    before,
                    after,
                    window,
                    window_source,
                )
                return CompactionResult(
                    request=summarized_req,
                    dropped=dropped,
                    kept_items=len(summarized_items),
                    estimated_tokens_before=before,
                    estimated_tokens_after=after,
                    context_window=window,
                    context_window_source=window_source,
                    trigger=trigger,
                    summary_text=summary,
                    layers=layers,
                )

        # 丢掉历史还是装不下（单条消息就比窗口还大）：截断过长消息的正文。
        # 用户消息是任务锚点：整条先不裁（留着它当兜底），真到了装不下的
        # 份上再动它——动的时候走分层规则，任务指令优先活下来，不会被截成
        # 「内容已被压缩截断」那种只剩几个字的空壳。
        protected_user_indexes = (
            {
                index
                for index, item in enumerate(kept_items)
                if item.type == "message" and item.role == "user" and item.text().strip()
            }
            if trigger == "pressure" and dropped_indexes
            else set()
        )
        kept_items, truncated = truncate_oversized_items(
            kept_items,
            budget=budget,
            keep_tail_items=min_kept,
            protected_indexes=protected_user_indexes,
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
                context_window_source=window_source,
                trigger=trigger,
            )

        # 裁剪只动 items：system_blocks 与工具定义原样保留。
        compacted = req.model_copy(update={"items": kept_items})
        after = estimate_request_tokens(compacted)
        if calibration > 1.0:
            after = int(after * calibration)
        LOGGER.info(
            "压缩历史：触发 %s，裁掉 %d 条（其中 %d 条截断），估算 %d → %d token"
            "（窗口 %d，来源 %s）",
            trigger,
            len(dropped),
            len(truncated),
            before,
            after,
            window,
            window_source,
        )
        return CompactionResult(
            request=compacted,
            dropped=dropped,
            kept_items=len(kept_items),
            estimated_tokens_before=before,
            estimated_tokens_after=after,
            context_window=window,
            context_window_source=window_source,
            trigger=trigger,
            # 摘要失败走了截断兜底，分层信息照样留痕：复盘时要能看出
            # 「钉住了几条、句柄几条、去重几条」，而不是只看到一个 dropped 数。
            layers={
                "pins": len(pins),
                "pin_tokens": sum(estimate_item_tokens(items[index]) for index in sorted(pins)),
                "handles": len(handles),
                "dedup": len(dedup_records),
                "dropped": len(dropped_indexes),
                "kept_items": len(kept_items),
                "summarized": False,
                "summary_items": summary_items,
                "ledger_chars": len(ledger),
                "budget": budget,
                "fallback": "truncate",
            },
        )


class Plugin(PluginBase):
    """context.compaction 插件：提供 `context_compactor` 能力。"""

    config_model = Config

    def __init__(self) -> None:
        self._compactor: ContextCompactor | None = None

    async def setup(self, ctx: Any) -> None:
        catalog = getattr(ctx.runtime, "catalog", None)
        self._compactor = ContextCompactor(ctx.config, catalog=catalog, ctx=ctx)
        ctx.capabilities.provide("context_compactor", self._compactor, priority=10)

    async def teardown(self) -> None:
        self._compactor = None
