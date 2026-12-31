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
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from portico.kernel.catalog import normalize_model_id
from portico.kernel.compaction import (
    CHECKPOINT_KIND,
    OBJECTIVE_KIND,
    CompactionPolicy,
    CompactionResult,
    CompactionTrigger,
    dropped_records_for,
    estimate_item_tokens,
    estimate_request_tokens,
    is_checkpoint_item,
    is_objective_item,
    select_keep_set,
    shrink_tool_result,
    tag_item,
    truncate_oversized_items,
)
from portico.kernel.context_surface import (
    adjust_cutoff_for_pairs,
    anchor_seqs,
    item_seq,
    seed_facts,
    validate_checkpoint,
)
from portico.kernel.heat import (
    HeatConfig,
    build_handles,
    build_ledger,
    compute_heat,
    dedup_repeated_reads,
    extract_ledger,
    pin_indexes,
    render_handles,
)
from portico.kernel.redaction import redact_items_secrets, redact_secrets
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
    #: checkpoint 长度上限（字符）。超长摘要按章节边界截断，**绝不切掉
    #: Primary Request**；也避免 checkpoint 自己变成需要被压的大块。
    checkpoint_max_chars: int = Field(default=6000, gt=0)
    #: 热度分层（HLCC）：让「下一步要改的原文」在压缩时逐字留下。
    heat: HeatConfig = Field(default_factory=HeatConfig)
    #: 决策账本：任务/计划/已改文件/下一步，压缩后仍常驻一条。
    ledger: LedgerConfig = Field(default_factory=LedgerConfig)
    #: 持久 surface（P1）：压缩成功后把 checkpoint 落库，下一轮从
    #: `material_through_seq` 之后装配，不再每个 turn 从全量 messages 重压。
    persist_surface: bool = True
    #: facts（P1 shadow）：生成并落库，但暂不参与请求；P2 转正后渲染 facts 块。
    facts_enabled: bool = True
    #: 保留 active + 最近多少版 superseded（元数据）。
    checkpoint_keep_versions: int = Field(default=3, ge=0)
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

    def _ledger_state(
        self, req: CanonicalRequest
    ) -> tuple[str | None, list[Any], list[str]]:
        """账本素材：goal 目标、持久 todo、已定决策。

        优先用这些持久状态，而不是从 `items` 里翻 `todo_write` 参数——那条调用
        可能早被上一次压缩裁掉了，这正是旧版账本「越压越薄」的原因。
        """
        state = self._ctx.capabilities.get("agent_state") if self._ctx is not None else None
        session_id = str(getattr(req, "conversation_id", "") or "")
        if state is None or not session_id:
            return None, [], []
        objective: str | None = None
        todos: list[Any] = []
        decisions: list[str] = []
        try:
            goal = state.get_goal(session_id)
            if goal is not None:
                objective = str(goal.objective or "").strip() or None
        except Exception:  # noqa: BLE001 - 状态读不出来就退回历史兜底
            objective = None
        try:
            todos = list(state.list_todos(session_id))
        except Exception:  # noqa: BLE001
            todos = []
        list_decisions = getattr(state, "list_decisions", None)
        if callable(list_decisions):
            try:
                decisions = [str(item.content) for item in list_decisions(session_id)]
            except Exception:  # noqa: BLE001
                decisions = []
        return objective, todos, decisions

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
    def _section_text(text: str, header: str) -> str:
        """取一个 `## ` 章节的正文（到下一个 `## ` 为止）。"""
        start = text.find(header)
        if start < 0:
            return ""
        body = text[start + len(header) :]
        end = body.find("\n## ")
        return body if end < 0 else body[:end]

    @classmethod
    def _valid_summary(cls, text: str) -> bool:
        """只接受 DSH 结构的 checkpoint；避免把模型闲聊当摘要。

        线上事故补充的硬条件：摘要被截断后仍能通过原来的结构校验，结果
        `Primary Request and Intent` 只剩 42 个字。这里要求该章节非空、
        不是 `(none)`、且不含截断标记。
        """
        if len(text) < 80:
            return False
        if not all(
            header in text
            for header in ("## Primary Request and Intent", "## Current Work", "## Next Step")
        ):
            return False
        intent = cls._section_text(text, "## Primary Request and Intent").strip().strip("-").strip()
        if not intent or intent == "(none)":
            return False
        return "（内容已被压缩截断）" not in intent

    @staticmethod
    def _clip_summary(text: str, limit: int) -> str:
        """按章节边界截断超长摘要；`Primary Request` 章节永远完整保留。

        checkpoint 太长会让它自己变成需要被压的大块，但**不能**用 `_cut_tier`
        那种前缀截断——那会把任务目标切掉。这里只丢靠后的章节，并在末尾留痕。
        """
        if len(text) <= limit:
            return text
        starts = [match.start() for match in re.finditer(r"(?m)^## ", text)]
        if not starts:
            return text
        out = text[: starts[0]]
        omitted = False
        for position, start in enumerate(starts):
            end = starts[position + 1] if position + 1 < len(starts) else len(text)
            block = text[start:end]
            if out and len(out) + len(block) > limit:
                omitted = True
                break
            out += block
        if omitted:
            out += "\n\n…（其余章节因摘要长度上限被省略）\n"
        return out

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

    async def _summarize_with_reason(
        self,
        req: CanonicalRequest,
        old_items: list[Item],
        deployment: Deployment | None,
        *,
        replay_prefix: bool | None = None,
    ) -> tuple[str | None, str | None]:
        """生成摘要；返回 `(摘要, 失败原因)`。失败原因进压缩留痕，便于复盘。"""
        if not self._cfg.summarize or not old_items:
            return None, "summarize-disabled"
        provider = self._provider_for(deployment)
        if provider is None:
            return None, "provider-missing"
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
        # 摘要模型看到的也不该是明文凭据：历史里可能有代码修复前落库的值，
        # 一旦被摘要「洗」进去，就会作为 checkpoint 长期留在上下文里。
        safe_items = redact_items_secrets(old_items)
        summary_req = req.model_copy(
            update={
                "items": [*safe_items, instruction],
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
                return await self._summarize_with_reason(
                    req, old_items, deployment, replay_prefix=False
                )
            LOGGER.warning("生成压缩摘要失败，回退裁剪：%s", exc)
            return None, f"request-failed: {type(exc).__name__}: {exc}"[:200]
        await self._record_summary_usage(req, deployment, response)
        text = self._response_text(response)
        text, _redacted = redact_secrets(text)
        if not self._valid_summary(text):
            LOGGER.warning("压缩摘要结构无效（chars=%d），回退裁剪", len(text))
            return None, f"invalid-structure ({len(text)} chars)"
        return text, None

    async def _summarize(
        self,
        req: CanonicalRequest,
        old_items: list[Item],
        deployment: Deployment | None,
        *,
        replay_prefix: bool | None = None,
    ) -> str | None:
        """兼容旧调用：只要摘要文本。"""
        text, _reason = await self._summarize_with_reason(
            req, old_items, deployment, replay_prefix=replay_prefix
        )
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
        # 编辑密集（这一请求里已经有不少 edit/write 结果）：把预算挪给钉住集，
        # 正在改的那几个文件整段留下比「近端窗口宽一点」更值钱；两者之和仍受
        # recompact_ratio 约束，避免压完还在阈值之上。
        edits = sum(
            1
            for entry in entries.values()
            if "edit" in entry.signals or "write" in entry.signals
        )
        edit_dense = bool(
            heat_cfg.enabled
            and heat_cfg.edit_dense_pin_ratio > heat_cfg.pin_budget_ratio
            and edits >= heat_cfg.edit_dense_min_edits
        )
        pin_ratio = (
            heat_cfg.edit_dense_pin_ratio if edit_dense else heat_cfg.pin_budget_ratio
        )
        budget_ratio = self._cfg.target_ratio
        if edit_dense:
            budget_ratio = max(0.30, self._cfg.recompact_ratio - pin_ratio)
        budget = policy.budget_for(window)
        if trigger == "pressure":
            # 压到 target_ratio 而不是「窗口减输出预留」：后者（默认 85%）高于压力线
            # （默认 75%），压完立刻又触发，等于每轮重写前缀。
            budget = max(1, int(window * budget_ratio))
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
        # 注意：`budget` 保持厂商口径，给收敛判定用；`budget_est` 只给选择/截断用。
        budget_est = max(1, int(budget / calibration)) if calibration > 1.0 else budget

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
        pin_budget = max(1, int(window * pin_ratio)) if heat_cfg.enabled else 0
        if calibration > 1.0:
            pin_budget = max(1, int(pin_budget / calibration))
        pins = (
            pin_indexes(items, entries, heat_cfg, token_budget=pin_budget)
            if heat_cfg.enabled
            else set()
        )
        kept, _kept_tokens = select_keep_set(
            items,
            budget=budget_est,
            keep_recent_items=keep_recent,
            min_kept_items=min_kept,
            pins=pins,
            pin_budget=pin_budget,
        )

        # ---- 任务目标 / 旧 checkpoint ----
        # checkpoint 是压缩的产物，不是任务描述：不能当锚点，也不能留下来占位。
        checkpoint_indexes = {
            index for index, item in enumerate(items) if is_checkpoint_item(item)
        }
        # 任务目标：首条用户消息。标上 vendor 标记后，后续压缩只认它，不会被
        # checkpoint 或中间插话顶掉；它是**逐字保留、永不摘要**的那一份。
        objective_index = next(
            (index for index, item in enumerate(items) if is_objective_item(item)),
            None,
        )
        if objective_index is None:
            objective_index = next(
                (
                    index
                    for index, item in enumerate(items)
                    if index not in checkpoint_indexes
                    and item.type == "message"
                    and item.role == "user"
                    and item.text().strip()
                ),
                None,
            )
        last_user_index = next(
            (
                index
                for index in range(len(items) - 1, -1, -1)
                if index not in checkpoint_indexes
                and index != objective_index
                and items[index].type == "message"
                and items[index].role == "user"
                and items[index].text().strip()
            ),
            None,
        )
        # 旧 checkpoint 一律重造：两份 checkpoint 会互相复读，越压越大。
        kept -= checkpoint_indexes
        pins -= checkpoint_indexes
        if objective_index is not None:
            kept.add(objective_index)
        if last_user_index is not None:
            kept.add(last_user_index)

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

        kept_items: list[Item] = []
        kept_pairs: list[tuple[int, Item]] = []
        for index in sorted(kept):
            item = deduped_items[index]
            if index == objective_index:
                item = tag_item(item, OBJECTIVE_KIND)
            kept_items.append(item)
            kept_pairs.append((index, item))

        # ---- L2 句柄 + L3 账本 + L4 摘要 ----
        # 摘要是最后一步：先给被淘汰的素材留句柄，再生成/刷新决策账本，
        # 最后才把「冷历史」交给模型摘要。热区与账本不进摘要，所以压完仍可编辑。
        handles = (
            build_handles(
                items,
                [index for index in dropped_indexes if index not in checkpoint_indexes],
                entries,
                heat_cfg,
            )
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
            # 账本里的「任务」必须是用户原文，不能拿 checkpoint 当任务。
            ledger_items = [
                item
                for index, item in enumerate(items)
                if index not in checkpoint_indexes
            ]
            # 数据源优先用持久状态（goal / todo / 决策）；历史只做兜底。
            objective, durable_todos, decisions = self._ledger_state(req)
            previous_ledger = next(
                (
                    extract_ledger(item.text())
                    for item in items
                    if is_checkpoint_item(item) and extract_ledger(item.text())
                ),
                "",
            )
            ledger = build_ledger(
                ledger_items,
                max_chars=self._cfg.ledger.max_chars,
                changed_paths=changed,
                goal_objective=objective,
                todos=durable_todos,
                decisions=decisions,
                previous=previous_ledger,
            )

        summary: str | None = None
        summary_error: str | None = None
        summary_items = 0
        if dropped_indexes and self._cfg.summarize:
            # 送「从会话开头到最后一个被裁条目」的连续前缀，而不是只送被裁条目：
            # 前者与上一轮主请求的前缀逐字一致，厂商的提示缓存只有尾部指令不命中。
            # 钉住/锚点条目也会出现在里面（多花一点缓存输入），换来的是整段前缀命中；
            # 摘要覆盖的是超集，钉住的原文照样逐字留在新上下文里。
            summary_items = max(dropped_indexes) + 1
            raw_summary, summary_error = await self._summarize_with_reason(
                req, items[:summary_items], deployment
            )
            if raw_summary is not None:
                # 超长摘要按章节边界截断；Primary Request 永远完整保留。
                summary = self._clip_summary(
                    raw_summary, self._cfg.checkpoint_max_chars
                )

        parts: list[str] = []
        if summary:
            parts.append(f"<compacted-summary>\n{summary}\n</compacted-summary>")
        if ledger:
            parts.append(f"<decision-ledger>\n{ledger}\n</decision-ledger>")
        handles_text = render_handles(handles)
        if handles_text:
            parts.append(handles_text)

        checkpoint_text = f"{SUMMARY_PREAMBLE}\n\n" + "\n\n".join(parts) if parts else ""
        checkpoint_text, _redacted = redact_secrets(checkpoint_text)
        checkpoint: Item | None = None
        if parts and dropped_indexes:
            checkpoint = Item(
                type="message",
                role="user",
                content=[
                    ContentPart(
                        type="text",
                        text=checkpoint_text,
                    )
                ],
                vendor={"portico.kind": CHECKPOINT_KIND},
            )

        if checkpoint is None and not kept_items:
            # 没有 checkpoint 也没有可保留的条目（极少见）：不压。
            return CompactionResult(
                request=req,
                kept_items=len(items),
                estimated_tokens_before=before,
                estimated_tokens_after=before,
                context_window=window,
                context_window_source=window_source,
                trigger=trigger,
                layers={"converged": False, "stalled": True, "reason": "nothing-to-keep"},
            )

        # 固定开销（system 块 + 工具声明）只算一次：后面按条目做预算拟合。
        fixed_tokens = estimate_request_tokens(req) - sum(
            estimate_item_tokens(item) for item in items
        )
        anchors = {
            index for index in (objective_index, last_user_index) if index is not None
        }
        result_items, fit_records, after_est = self._fit_to_budget(
            checkpoint,
            kept_pairs,
            fixed_tokens=fixed_tokens,
            target=budget_est,
            pins=pins,
            anchors=anchors,
            keep_tail_items=min_kept,
        )
        dropped.extend(fit_records)
        after = int(after_est * calibration) if calibration > 1.0 else after_est
        converged = after_est <= budget_est

        # 压完没变小：不提交（提交只会重写前缀、白丢缓存），并标记未收敛。
        if after >= before:
            return CompactionResult(
                request=req,
                kept_items=len(items),
                estimated_tokens_before=before,
                estimated_tokens_after=before,
                context_window=window,
                context_window_source=window_source,
                trigger=trigger,
                layers={
                    "summarized": bool(summary),
                    "summary_items": summary_items,
                    "budget": budget,
                    "checkpoint_chars": len(checkpoint.text()) if checkpoint is not None else 0,
                    "summary_error": summary_error,
                    "converged": False,
                    "stalled": True,
                    "reason": "no-gain",
                },
            )

        compacted = req.model_copy(update={"items": result_items})
        layers = {
            "pins": len(pins),
            "pin_tokens": sum(estimate_item_tokens(items[index]) for index in sorted(pins)),
            "pin_ratio": pin_ratio,
            "budget_ratio": budget_ratio,
            "edit_dense": edit_dense,
            "handles": len(handles),
            "dedup": len(dedup_records),
            "dropped": len(dropped_indexes),
            "kept_items": len(result_items),
            "summarized": bool(summary),
            "summary_items": summary_items,
            "summary_replay": bool(summary and self._cfg.summary_replay_prefix),
            "summary_error": summary_error,
            "ledger_chars": len(ledger),
            "budget": budget,
            "checkpoint_chars": len(checkpoint.text()) if checkpoint is not None else 0,
            "fit_dropped": len([r for r in fit_records if r.get("action") == "drop"]),
            "objective": objective_index is not None,
            "converged": converged,
        }
        LOGGER.info(
            "压缩历史：触发 %s，裁掉 %d 条（拟合再丢 %d 条），钉住 %d 条、句柄 %d 条、"
            "去重 %d 条，%d → %d token（预算 %d，窗口 %d，来源 %s，收敛 %s）",
            trigger,
            len(dropped_indexes),
            len([r for r in fit_records if r.get("action") == "drop"]),
            len(pins),
            len(handles),
            len(dedup_records),
            before,
            after,
            budget,
            window,
            window_source,
            "是" if converged else "否",
        )
        result = CompactionResult(
            request=compacted,
            dropped=dropped,
            kept_items=len(result_items),
            estimated_tokens_before=before,
            estimated_tokens_after=after,
            context_window=window,
            context_window_source=window_source,
            trigger=trigger,
            summary_text=summary,
            # 落库诊断用：这一轮模型真正看到的 checkpoint（摘要 + 账本 + 句柄）。
            # 只进事件流、不回灌请求；摘要为空时留 None。
            checkpoint_text=checkpoint.text() if checkpoint is not None else None,
            layers=layers,
        )
        await self._persist_compaction_surface(
            req=req,
            deployment=deployment,
            items=items,
            result_items=result_items,
            pins=pins,
            entries=entries,
            summary=summary,
            before=before,
            after=after,
            window=window,
            window_source=window_source,
            trigger=trigger,
            result=result,
        )
        return result

    # ---------- 持久 surface（P1） ----------

    def _surface_capability(self) -> Any:
        if self._ctx is None:
            return None
        try:
            return self._ctx.capabilities.get("context_surface")
        except Exception:  # noqa: BLE001 - 能力缺失时保持旧行为
            return None

    def _surface_cutoff(
        self,
        items: list[Item],
        result_items: list[Item],
        *,
        pins: set[int],
        anchors: dict[str, int | None],
        previous_through: int,
    ) -> int | None:
        """新 cutoff：被压走的最大 seq，且不切断工具配对、不吞掉保留条目。"""
        all_seqs = {seq for item in items if (seq := item_seq(item)) is not None}
        if not all_seqs:
            return None
        kept_seqs = {
            seq for item in result_items if (seq := item_seq(item)) is not None
        }
        anchor_values = {seq for seq in anchors.values() if seq}
        pinned_seqs = {seq for index in pins if (seq := item_seq(items[index])) is not None}
        ordinary_kept = kept_seqs - pinned_seqs - anchor_values
        dropped = all_seqs - kept_seqs
        if not dropped:
            return None
        cutoff = max(dropped)
        if ordinary_kept and min(ordinary_kept) <= cutoff:
            cutoff = min(ordinary_kept) - 1
        cutoff = adjust_cutoff_for_pairs(items, cutoff)
        if cutoff <= previous_through:
            return None
        return cutoff

    async def _persist_compaction_surface(
        self,
        *,
        req: CanonicalRequest,
        deployment: Deployment | None,
        items: list[Item],
        result_items: list[Item],
        pins: set[int],
        entries: dict[int, Any],
        summary: str | None,
        before: int,
        after: int,
        window: int,
        window_source: str,
        trigger: CompactionTrigger,
        result: CompactionResult,
    ) -> None:
        """把这一代 checkpoint 写进 surface（单事务、CAS、双写旧字段）。

        失败不影响本次压缩：内存里的请求照常发给模型，下一次触发再重试。
        """
        if not self._cfg.persist_surface or not summary:
            return
        session_id = str(getattr(req, "conversation_id", "") or "")
        capability = self._surface_capability()
        if not session_id or capability is None:
            return
        try:
            surface = capability.surface(session_id)
        except Exception as exc:  # noqa: BLE001 - 读失败就按首次压缩处理
            LOGGER.warning("读取持久 surface 失败，本轮不落库：%s", exc)
            return
        previous_through = int(surface["material_through_seq"]) if surface else 0
        previous_revision = int(surface["revision"]) if surface else None
        previous_checkpoint = (surface or {}).get("checkpoint") or {}
        previous_anchors = (surface or {}).get("anchors") or {}
        anchors = anchor_seqs(items)
        for key in ("objective_seq", "last_user_seq"):
            if not anchors.get(key) and previous_anchors.get(key):
                anchors[key] = int(previous_anchors[key])
        if not anchors.get("objective_seq"):
            return
        cutoff = self._surface_cutoff(
            items,
            result_items,
            pins=pins,
            anchors=anchors,
            previous_through=previous_through,
        )
        if cutoff is None:
            return
        # 摘要质量：P1 只做结构/必填/总长校验（分段预算 P2 再接）；不合法就不
        # 推进 surface（内存请求照常，下一次触发重试）。
        errors = validate_checkpoint(summary, section_caps={})
        if errors:
            LOGGER.warning("checkpoint 结构校验失败，不落库：%s", "；".join(errors[:3]))
            result.layers["surface_error"] = errors[:3]
            return
        pins_payload: list[dict[str, Any]] = []
        for index in sorted(pins):
            seq = item_seq(items[index])
            if seq is None or seq > cutoff:
                continue
            entry = entries.get(index)
            target = getattr(entry, "target", None)
            path = str(getattr(target, "path", "") or "") or None
            pins_payload.append({"seq": seq, "path": path})
        facts: list[dict[str, Any]] = []
        if self._cfg.facts_enabled:
            objective, todos, decisions = self._ledger_state(req)
            if not objective:
                # 没有登记 goal 时，首条用户消息就是 objective 的锚点来源；
                # facts.goal 只是它的短陈述，完整原文仍由锚点逐字保存。
                objective = next(
                    (
                        item.text().strip()
                        for item in items
                        if item.type == "message"
                        and item.role == "user"
                        and not is_checkpoint_item(item)
                        and item.text().strip()
                    ),
                    None,
                )
            changed = [
                str(entry.target.path)
                for entry in entries.values()
                if entry.target is not None
                and ("edit" in entry.signals or "write" in entry.signals)
            ]
            facts = seed_facts(
                objective=objective,
                todos=todos,
                decisions=decisions,
                changed_paths=changed,
            )
            objective_seq = anchors.get("objective_seq")
            if objective_seq:
                for fact in facts:
                    if fact.get("kind") == "goal" and not fact.get("evidence_seqs"):
                        fact["evidence_seqs"] = [int(objective_seq)]
        model = f"{deployment.provider}/{deployment.model}" if deployment else None
        material_from = int(previous_checkpoint.get("material_through_seq") or 0)
        evidence_from = int(previous_checkpoint.get("evidence_from_seq") or 0)
        try:
            committed = capability.commit(
                session_id,
                summary_md=summary,
                facts=facts,
                anchors=anchors,
                pins=pins_payload,
                material_from_seq=material_from,
                material_through_seq=cutoff,
                evidence_from_seq=evidence_from,
                evidence_through_seq=cutoff,
                trigger=trigger,
                model=model,
                deployment=deployment.model if deployment else None,
                tokens_before=before,
                tokens_after=after,
                window=window,
                window_source=window_source,
                expected_revision=previous_revision,
                keep_versions=self._cfg.checkpoint_keep_versions,
            )
        except Exception as exc:  # noqa: BLE001 - 落库失败不阻断主请求
            LOGGER.warning("持久 surface 写入失败（本轮继续用旧 surface）：%s", exc)
            result.layers["surface_error"] = f"{type(exc).__name__}: {exc}"[:200]
            return
        if committed is None:
            LOGGER.info("持久 surface CAS 冲突，下一次触发重试")
            result.layers["surface"] = {"status": "conflict"}
            return
        result.layers["surface"] = {
            **committed,
            "parent_id": previous_checkpoint.get("id"),
            "material": {
                "from": material_from,
                "through": committed["material_through_seq"],
            },
            "evidence": {
                "from": evidence_from,
                "through": committed["evidence_through_seq"],
            },
            "anchors_count": sum(1 for seq in anchors.values() if seq),
            "pins_count": len(pins_payload),
            "facts_count": len(facts),
        }

    def _fit_to_budget(
        self,
        checkpoint: Item | None,
        kept_pairs: list[tuple[int, Item]],
        *,
        fixed_tokens: int,
        target: int,
        pins: set[int],
        anchors: set[int],
        keep_tail_items: int,
    ) -> tuple[list[Item], list[dict[str, Any]], int]:
        """把「checkpoint + 保留条目 + 固定开销」拟合到 `target` 以内。

        预算不自洽是线上丢目标的第二个原因：`target=0.6W`，但 pins 额外加
        0.25W、anchors/checkpoint 也额外，压完常停在 0.64–0.69W。这里先把
        固定开销算进去，再按顺序削：

        1. 工具结果（中间截断，保留头尾与 call_id）；
        2. 整条丢最旧的非锚点条目（pins 最后）；
        3. 最后才截断「单条就比窗口还大」的消息。

        锚点（任务目标、最近一条用户指令）与 checkpoint 永不丢。
        返回 `(条目, 留痕, 估算 token)`。
        """
        pairs = list(kept_pairs)
        records: list[dict[str, Any]] = []
        checkpoint_items = [checkpoint] if checkpoint is not None else []

        def current() -> int:
            return (
                fixed_tokens
                + sum(estimate_item_tokens(item) for _, item in pairs)
                + sum(estimate_item_tokens(item) for item in checkpoint_items)
            )

        after = current()
        # 1) 工具结果：中间截断，比整条丢掉温和，也不破坏 call_id 配对。
        for _ in range(1000):
            if after <= target:
                break
            best_position = -1
            best_cost = 0
            for position, (origin, item) in enumerate(pairs):
                if origin in anchors or item.type != "function_call_output":
                    continue
                cost = estimate_item_tokens(item)
                if cost > best_cost and item.text():
                    best_position, best_cost = position, cost
            if best_position < 0:
                break
            origin, item = pairs[best_position]
            shrunk = shrink_tool_result(item, max(0, best_cost - (after - target)))
            if shrunk is None:
                break
            saved = best_cost - estimate_item_tokens(shrunk)
            if saved <= 0:
                break
            pairs[best_position] = (origin, shrunk)
            records.append(
                {
                    "action": "truncate_tool_result",
                    "index": origin,
                    "type": item.type,
                    "role": item.role,
                    "name": item.name,
                    "call_id": item.call_id,
                    "chars_before": len(item.text()),
                    "chars_after": len(shrunk.text()),
                    "estimated_tokens_before": best_cost,
                    "estimated_tokens_after": estimate_item_tokens(shrunk),
                    "reason": "fit-budget",
                }
            )
            after = current()

        # 2) 整条丢：最旧的先丢；钉住的条目最后丢，锚点永不丢。
        for _ in range(1000):
            if after <= target or not pairs:
                break
            # 保留最近 `keep_tail_items` 条是硬下限：再丢就只剩锚点，
            # 模型连“刚才在干什么”都没有了（宁可这次不收敛）。
            if len(pairs) <= keep_tail_items:
                break
            droppable = [
                position
                for position, (origin, _item) in enumerate(pairs)
                if origin not in anchors
            ]
            if not droppable:
                break
            non_pin = [position for position in droppable if pairs[position][0] not in pins]
            position = non_pin[0] if non_pin else droppable[0]
            origin, item = pairs.pop(position)
            records.append(
                {
                    "action": "drop",
                    "index": origin,
                    "type": item.type,
                    "role": item.role,
                    "name": item.name,
                    "call_id": item.call_id,
                    "chars": len(item.text()),
                    "estimated_tokens": estimate_item_tokens(item),
                    "reason": "fit-budget",
                }
            )
            if item.call_id:
                partner = next(
                    (
                        pos
                        for pos, (other_origin, other) in enumerate(pairs)
                        if other.call_id == item.call_id
                        and other.type in ("function_call", "function_call_output")
                        and other_origin not in anchors
                    ),
                    None,
                )
                if partner is not None:
                    partner_origin, partner_item = pairs.pop(partner)
                    records.append(
                        {
                            "action": "drop",
                            "index": partner_origin,
                            "type": partner_item.type,
                            "role": partner_item.role,
                            "name": partner_item.name,
                            "call_id": partner_item.call_id,
                            "chars": len(partner_item.text()),
                            "estimated_tokens": estimate_item_tokens(partner_item),
                            "reason": "fit-budget",
                        }
                    )
            after = current()

        items_out = checkpoint_items + [item for _, item in pairs]
        # 3) 最后才截断「单条就比窗口还大」的消息；checkpoint 与任务目标不可动。
        if after > target:
            immutable = {
                index
                for index, item in enumerate(items_out)
                if is_checkpoint_item(item)
            }
            # 任务目标按「保护区」处理而不是不可截断：分层截断会先削附件载荷，
            # 指令分段最后才动，这样既保住指令，又不至于一条超大消息就压不动。
            protected = {
                index
                for index, item in enumerate(items_out)
                if item.type == "message" and item.role == "user" and item.text().strip()
            }
            trimmed, extra = truncate_oversized_items(
                items_out,
                budget=max(1, target - fixed_tokens),
                keep_tail_items=keep_tail_items,
                protected_indexes=protected,
                immutable_indexes=immutable,
            )
            if extra:
                for record in extra:
                    record.setdefault("reason", "fit-budget")
                records.extend(extra)
                items_out = trimmed
                after = fixed_tokens + sum(
                    estimate_item_tokens(item) for item in items_out
                )
        return items_out, records, after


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
