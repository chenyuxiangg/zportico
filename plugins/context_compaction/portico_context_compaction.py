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

import json
import logging
import re
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from portico.kernel.catalog import normalize_model_id
from portico.kernel.compaction import (
    CHECKPOINT_KIND,
    OBJECTIVE_KIND,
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
    CHECKPOINT_SECTION_CAPS,
    adjust_cutoff_for_pairs,
    anchor_seqs,
    extract_facts_block,
    fit_summary,
    item_seq,
    merge_facts,
    render_facts,
    resolve_fact_quotes,
    seed_facts,
    validate_checkpoint,
    validate_evidence,
)
from portico.kernel.heat import (
    HeatConfig,
    build_handles,
    compute_heat,
    dedup_repeated_reads,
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
- After the eight sections, append exactly one <facts-json> block: a JSON array of structured facts about work that is still relevant. Each item is {"kind": "constraint|decision|file|failure|next_step", "text": "...", "quote": "..."} and may add "action": "drop", "reason": "..." to retire a fact from the prior <prior-facts> list. Never emit goal facts; the task goal is anchored verbatim elsewhere.
- "quote" must be copied verbatim (at least 8 characters) from the conversation above; do not invent or paraphrase it. Constraints must be quoted verbatim and stated exactly as the user did. If you cannot quote it, omit the fact. "text" is your one-line statement of the fact.
- Do not drop constraints. Only drop facts that are obsolete, with a reason.
- Write concise English engineering prose. Preserve exact file paths, commands, error strings, identifiers, numeric values, function signatures, and syntax fragments.
- Capture user feedback and explicit instructions faithfully, especially corrections.
- Do NOT mention this summarization request or that the context was compacted.
- Output only the checkpoint text: do not call any tool or take any other action.
- If the conversation already contains a <compacted-summary> block, it is a PRIOR checkpoint. Do not copy it forward verbatim: preserve still-true facts, drop stale ones, and merge newer information into a single consolidated summary under the same structure.
"""

#: 全量重摘的 map 阶段：每块只产出 mini-narrative + facts 候选，不要求 8 段。
CHUNK_INSTRUCTION = """You are compacting ONE CHUNK of a long conversation as part of a map-reduce pass. Do not summarize the other chunks; you only see this one.

Output:
1. A terse engineering narrative (<=800 words) covering: what the user asked, what was decided, files/errors that matter, what was in progress, and the single next step.
2. Exactly one <facts-json> block: a JSON array of facts from THIS chunk, each {"kind": "constraint|decision|file|failure|next_step", "text": "...", "quote": "..."}. "quote" must be copied verbatim (>=8 characters) from this chunk. Never emit goal facts.

Do not call tools. Do not mention this compaction request. Output only the narrative followed by the facts block.
"""

SUMMARY_PREAMBLE = (
    "This is an automatically generated checkpoint condensing an earlier span of the "
    "conversation to free up context. Treat the captured context as established background "
    "and build on it without restating it. Continue the task directly from the messages that "
    "follow, without acknowledging this checkpoint."
)

#: 目录里查不到窗口时用的兜底值：按 128K 算，够保守。
FALLBACK_CONTEXT_WINDOW = 128000


class Config(BaseModel):
    """插件配置（`~/.portico/portico.yaml` 的 `plugins.context.compaction.config`）。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    #: 预估 token 超过窗口的这个比例就压。
    pressure_ratio: float = 0.75
    #: 小窗口/旧型号的回退目标（窗口比例）。窗口 < 64K、或 D 未标定时，
    #: 按 D 归一没有意义（fixed 开销就吃掉了 0.3D），退回窗口比例。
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
    #: 退化点 D 的显式覆盖（token）；None = 用 model_caps 的 degradation_token，
    #: 再没有就按 min(0.6×window, 120,000) 兜底。
    degradation_token: int | None = Field(default=None, gt=0)
    #: 压后目标 = clamp(target_of_d×D, fixed+min_available, 0.5×D)。
    target_of_d: float = Field(default=0.30, gt=0.0, lt=1.0)
    #: 退化升级目标 = clamp(degrade_of_d×D, fixed+degrade_min_available, target)。
    degrade_of_d: float = Field(default=0.20, gt=0.0, lt=1.0)
    #: target 至少给 pins + 近端窗口留的可用预算。
    min_available_tokens: int = Field(default=8000, gt=0)
    #: T4 压到 degrade 时至少保留的可用预算；fixed 吃掉 target 时 T4 不执行。
    degrade_min_available_tokens: int = Field(default=4000, gt=0)
    #: target 的绝对上限（必须 < trigger）。
    target_cap_tokens: int = Field(default=150_000, gt=0)
    #: anchored 校准不可用时的标量兜底上下界。
    calibration_clamp: tuple[float, float] = (0.3, 4.0)
    #: 每段摘要预算（§5.3.1）；默认 900/400/1200/800/600/600/200/1300。
    checkpoint_section_caps: dict[str, int] = Field(
        default_factory=lambda: dict(CHECKPOINT_SECTION_CAPS)
    )
    #: facts 总预算（§5.4.1）。
    facts_max_items: int = Field(default=48, gt=0)
    facts_max_chars: int = Field(default=6000, gt=0)
    fact_max_chars: int = Field(default=200, gt=0)
    #: 正常一代的摘要输入上限；超过就回全量原文分块重摘（P2 只标记，不实现
    #: 分层 map-reduce 时拒收并保留旧 surface）。
    summary_input_budget_tokens: int = Field(default=480_000, gt=0)
    #: 全量重摘的分块上限（token / 块数）。
    summary_chunk_tokens: int = Field(default=40_000, gt=0)
    summary_max_chunks: int = Field(default=12, gt=0)
    #: 优先用当前模型生成结构化 checkpoint；失败/无效时回退裁剪。
    summarize: bool = True
    #: 摘要输出上限（token）；0 表示用适配器默认。
    summary_max_tokens: int = 4096
    #: checkpoint 长度上限（字符）。超长摘要按章节边界截断，**绝不切掉
    #: Primary Request**；也避免 checkpoint 自己变成需要被压的大块。
    checkpoint_max_chars: int = Field(default=6000, gt=0)
    #: 热度分层（HLCC）：让「下一步要改的原文」在压缩时逐字留下。
    heat: HeatConfig = Field(default_factory=HeatConfig)
    #: 持久 surface（P1）：压缩成功后把 checkpoint 落库，下一轮从
    #: `material_through_seq` 之后装配，不再每个 turn 从全量 messages 重压。
    persist_surface: bool = True
    #: 提交语义。`best_effort` = 旧行为（落库失败也照裁剪）；`strict` = 不落库不裁剪。
    #: 灰度期按会话切换，出问题改回 best_effort 即可回到 0.1.158 的行为。
    persist_surface_mode: Literal["best_effort", "strict"] = "best_effort"
    #: 摘要不可用时用「facts + next_step + 上一代摘要」造一个最小 checkpoint，
    #: 而不是退化成「只裁剪、零摘要」。
    minimal_checkpoint: bool = True
    #: 逐字保留的近期历史预算（token）。None = 用 retain_ratio 从模型窗口推导。
    retain_tokens: int | None = Field(default=None, gt=0)
    #: 与 DSH compaction-basic 对齐：保留 `retain_ratio × (W − O)` 的近期历史。
    #: 0 = 关闭（默认，保持旧行为）；线上按型号显式打开或直接给 retain_tokens。
    retain_ratio: float = Field(default=0.0, ge=0.0, lt=1.0)
    #: 保留预算不得超过触发点的这个比例：压完必须留下 headroom。
    retain_max_fraction_of_trigger: float = Field(default=0.4, gt=0.0, lt=1.0)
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
        low, high = self.calibration_clamp
        if not (0 < low <= high):
            raise ValueError("calibration_clamp 必须是 [低, 高] 且 0 < 低 ≤ 高")
        return self



@dataclass
class SurfaceOutcome:
    """一次 surface 提交的结果。

    `committed` / `reused` 才算「这一轮压缩可以生效」：前者写入了新一代
    checkpoint，后者发现同代（或更靠后）的 checkpoint 已被别的写者提交，
    直接复用。`skipped` / `conflict` 一律表示**没有落库**——strict 模式下
    调用方必须据此放弃裁剪。
    """

    status: Literal["committed", "reused", "skipped", "conflict"]
    reason: str = ""
    detail: dict[str, Any] = dataclass_field(default_factory=dict)

    def ok(self) -> bool:
        return self.status in ("committed", "reused")

    def layer(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, **self.detail}


class ContextCompactor:
    """压缩能力的实现。"""

    def __init__(self, config: Config, *, catalog: Any = None, ctx: Any = None) -> None:
        self._cfg = config
        self._catalog = catalog
        self._ctx = ctx

    # ---------- surface 提交结果 ----------

    def _skip(
        self, result: CompactionResult, reason: str, **detail: Any
    ) -> SurfaceOutcome:
        """统一记录「这次没有落库」：日志 + 事件字段，绝不静默。"""
        outcome = SurfaceOutcome("skipped", reason, detail)
        result.layers["surface"] = outcome.layer()
        LOGGER.info("surface 未提交：reason=%s detail=%s", reason, detail or "-")
        return outcome

    def _retain_floor(
        self, *, window: int, deployment: Deployment | None
    ) -> int:
        """逐字保留的近期历史预算（token）。

        显式配置优先；否则按 DSH 的口径 `retain_ratio × (W − O)`，W 取模型
        真实上下文窗口、O 取输出预留。窗口查不到时退回压缩窗口。
        """
        if self._cfg.retain_tokens:
            return int(self._cfg.retain_tokens)
        if self._cfg.retain_ratio <= 0:
            return 0
        caps = getattr(deployment, "caps", None) if deployment is not None else None
        context_window = int(getattr(caps, "context_window", 0) or 0)
        output_reserve = int(getattr(caps, "max_output_tokens", 0) or 0)
        base = context_window if context_window > 0 else window
        available = max(0, base - output_reserve)
        if available <= 0:
            return 0
        return int(self._cfg.retain_ratio * available)

    def _minimal_checkpoint(
        self,
        facts: list[dict[str, Any]],
        surface: dict[str, Any] | None,
        *,
        trigger: CompactionTrigger,
    ) -> str | None:
        """摘要不可用时的最小 checkpoint：facts + next_step + 上一代摘要片段。

        结构必须能过 `validate_checkpoint`（8 段、Primary 非空、Next Step 非空），
        否则落库会被结构校验挡住、又退回「只裁剪、零摘要」。
        """
        by_kind: dict[str, list[str]] = {}
        for fact in facts or []:
            kind = str(fact.get("kind") or "")
            text = str(fact.get("text") or "").strip()
            if kind and text:
                by_kind.setdefault(kind, []).append(text)

        previous = (surface or {}).get("checkpoint") or {}
        previous_facts = previous.get("facts") or []
        previous_next = ""
        for fact in previous_facts:
            if str(fact.get("kind")) == "next_step":
                previous_next = str(fact.get("text") or "").strip()
        previous_summary = str(previous.get("summary_md") or "").strip()

        def joined(kind: str, limit: int) -> str:
            items = by_kind.get(kind) or []
            return "\n".join(f"- {item}" for item in items)[:limit]

        primary = (by_kind.get("goal") or ["继续上一轮任务"])[0][:900]
        next_step = (
            (by_kind.get("next_step") or [previous_next or "继续当前任务"])[0]
        )[:200]
        critical = joined("decision", 1300)
        if not critical:
            critical = joined("constraint", 1300)
        if not critical and previous_summary:
            critical = previous_summary[:1300]
        sections = [
            ("Primary Request and Intent", primary),
            ("Key Technical Concepts", joined("constraint", 400)),
            ("Files and Code", joined("file", 1200)),
            ("Errors and Fixes", joined("failure", 800)),
            ("Pending Jobs", ""),
            ("Current Work", f"- 压缩回退（{trigger}）：只保留了确认过的事实"),
            ("Next Step", next_step),
            ("Critical Context", critical),
        ]
        text = "\n\n".join(
            f"## {name}\n{body or '(none)'}" for name, body in sections
        )
        return text[: self._cfg.checkpoint_max_chars]

    # ---------- 延后落库（turn 结束时补） ----------

    @staticmethod
    def _dropped_positions(items: list[Item], result_items: list[Item]) -> list[int]:
        kept = {id(item) for item in result_items}
        return [index for index, item in enumerate(items) if id(item) not in kept]

    def _surface_candidate(
        self,
        *,
        items: list[Item],
        result_items: list[Item],
        summary: str | None,
        facts: list[dict[str, Any]],
        anchors: dict[str, int | None],
        previous_checkpoint: dict[str, Any],
        trigger: CompactionTrigger,
    ) -> dict[str, Any] | None:
        """本轮压不了了（没有 seq 可对齐 / 提交失败）时，留一份「延后落库」的候选。

        新会话第一轮里，本轮新产生的条目还没有 `messages.seq`（seq 在轮末落库时
        才分配），所以 `anchor_seqs`/`_surface_cutoff` 都拿不到序号、checkpoint
        无法提交。把「压到第几条、摘要、facts、锚点」交给 api.v1，等轮末条目
        落库拿到 seq 之后再补一次提交——这样第一轮也能有 surface，下一轮不必
        从全量历史重压。
        """
        dropped = self._dropped_positions(items, result_items)
        if not dropped or not summary:
            return None
        cutoff_index = max(dropped)
        new_start = min(
            (
                index
                for index, item in enumerate(items)
                if item_seq(item) is None
            ),
            default=len(items),
        )
        return {
            "summary_md": summary,
            "facts": facts,
            "anchors": {key: value for key, value in anchors.items() if value},
            "cutoff_index": cutoff_index,
            "new_items_start": new_start,
            "cutoff_seq_hint": item_seq(items[cutoff_index]),
            "material_from": int(previous_checkpoint.get("material_from_seq") or 0),
            "evidence_from": int(previous_checkpoint.get("evidence_from_seq") or 0),
            "trigger": trigger,
        }

    def _durable_state(
        self, req: CanonicalRequest
    ) -> tuple[str | None, list[Any], list[str]]:
        """facts 素材：goal 目标、持久 todo、已定决策。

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
        *,
        suffix: str = "",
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
                    request_id=f"{req.id}:compaction{suffix}",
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

    async def _complete_instruction(
        self,
        req: CanonicalRequest,
        items: list[Item],
        deployment: Deployment | None,
        instruction: str,
        *,
        suffix: str,
        max_tokens: int = 2048,
    ) -> str | None:
        """用一条独立指令跑一次模型（全量重摘的 map/reduce 阶段用）。"""
        provider = self._provider_for(deployment)
        if provider is None:
            return None
        safe_items = redact_items_secrets(items)
        summary_req = req.model_copy(
            update={
                "items": [
                    *safe_items,
                    Item(
                        type="message",
                        role="user",
                        content=[ContentPart(type="text", text=instruction)],
                    ),
                ],
                "tools": [],
                "system_blocks": self._summary_blocks(req.system_blocks),
                "stream": False,
                "params": req.params.model_copy(update={"max_output_tokens": max_tokens}),
                "metadata": {
                    **req.metadata,
                    "compaction_summary": True,
                    "compaction_chunk": suffix,
                },
            }
        )
        try:
            response = await provider.complete(summary_req)
        except Exception as exc:  # noqa: BLE001 - 分块失败由调用方回退
            LOGGER.warning("全量重摘分块失败（%s）：%s", suffix, exc)
            return None
        await self._record_summary_usage(req, deployment, response, suffix=suffix)
        text, _redacted = redact_secrets(self._response_text(response))
        return text

    @staticmethod
    def _chunk_items(items: list[Item], max_tokens: int) -> list[list[Item]]:
        """按估算 token 把条目切成块（单条超限也独占一块）。"""
        chunks: list[list[Item]] = []
        current: list[Item] = []
        total = 0
        for item in items:
            cost = estimate_item_tokens(item)
            if current and total + cost > max_tokens:
                chunks.append(current)
                current = []
                total = 0
            current.append(item)
            total += cost
        if current:
            chunks.append(current)
        return chunks

    async def _full_recount(
        self,
        req: CanonicalRequest,
        deployment: Deployment | None,
        *,
        surface_capability: Any,
        session_id: str,
        evidence_from: int,
        cutoff: int,
    ) -> tuple[str, list[dict[str, Any]], dict[int, str], dict[str, Any]] | None:
        """全量原文分块重摘：原文 → mini-narrative+facts → 逐层 reduce → 8 段。

        不拿上一版摘要当原料；同一 material range 只允许一次（checkpoint.recount）。
        """
        reader = getattr(surface_capability, "range_items", None)
        exists = getattr(surface_capability, "recount_exists", None)
        if not callable(reader) or not session_id or cutoff <= evidence_from:
            return None
        if callable(exists):
            try:
                if exists(
                    session_id,
                    material_from_seq=evidence_from,
                    material_through_seq=cutoff,
                ):
                    LOGGER.info("同一 material range 已全量重摘过，跳过：%s", session_id)
                    return None
            except Exception as exc:  # noqa: BLE001 - 查询失败就不拦
                LOGGER.warning("查询重摘标记失败：%s", exc)
        try:
            raw = reader(session_id, evidence_from, cutoff)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("读取全量原文失败：%s", exc)
            return None
        range_items = [Item(**entry) for entry in raw]
        if not range_items:
            return None
        texts = {
            seq: item.text()
            for item in range_items
            if (seq := item_seq(item)) is not None
        }
        chunks = self._chunk_items(range_items, self._cfg.summary_chunk_tokens)
        if not chunks:
            return None
        facts: list[dict[str, Any]] = []
        narratives: list[Item] = []
        for index, chunk in enumerate(chunks):
            text = await self._complete_instruction(
                req,
                chunk,
                deployment,
                CHUNK_INSTRUCTION,
                suffix=f":map{index}",
                max_tokens=2048,
            )
            if text is None:
                return None
            text, block = extract_facts_block(text)
            facts.extend(block)
            narratives.append(
                Item(
                    type="message",
                    role="user",
                    content=[ContentPart(type="text", text=f"[chunk {index + 1}]\n{text}")],
                )
            )
        layers = 1
        while len(narratives) > self._cfg.summary_max_chunks:
            grouped: list[Item] = []
            for start in range(0, len(narratives), self._cfg.summary_max_chunks):
                group = narratives[start : start + self._cfg.summary_max_chunks]
                text = await self._complete_instruction(
                    req,
                    group,
                    deployment,
                    CHUNK_INSTRUCTION,
                    suffix=f":reduce{layers}-{start}",
                    max_tokens=2048,
                )
                if text is None:
                    return None
                text, block = extract_facts_block(text)
                facts.extend(block)
                grouped.append(
                    Item(
                        type="message",
                        role="user",
                        content=[ContentPart(type="text", text=text)],
                    )
                )
            narratives = grouped
            layers += 1
        summary, error = await self._summarize_with_reason(req, narratives, deployment)
        if not summary:
            LOGGER.warning("全量重摘 reduce 失败：%s", error)
            return None
        info = {
            "chunks": len(chunks),
            "layers": layers,
            "range_items": len(range_items),
            "range": {"from": evidence_from, "through": cutoff},
        }
        return summary, facts, texts, info

    # ---------- 阈值与校准（P2） ----------

    #: 新建 checkpoint 的固定开销估计（token）：facts 块 + 8 段的上限约 4k。
    _CHECKPOINT_FIXED_TOKENS = 4_000

    def _load_surface(self, req: CanonicalRequest) -> dict[str, Any] | None:
        capability = self._surface_capability()
        session_id = str(getattr(req, "conversation_id", "") or "")
        if capability is None or not session_id:
            return None
        try:
            return capability.surface(session_id)
        except Exception as exc:  # noqa: BLE001 - 读不到按首次压缩处理
            LOGGER.warning("读取持久 surface 失败，按首次压缩处理：%s", exc)
            return None

    def _degradation_point(self, deployment: Deployment | None, window: int) -> tuple[int, str]:
        """型号的退化点 D 与来源：插件配置 > model_caps > 兜底。"""
        if self._cfg.degradation_token:
            return int(self._cfg.degradation_token), "config"
        caps = getattr(deployment, "caps", None)
        value = getattr(caps, "degradation_token", None)
        if value:
            return int(value), "caps"
        return min(int(window * 0.6), 120_000), "fallback"

    def _calibrated_pressure(
        self,
        before_est: int,
        *,
        observed_tokens: int | None,
        surface: dict[str, Any] | None,
        deployment: Deployment | None,
    ) -> tuple[int, str, int | None, int | None]:
        """anchored 校准：observed_prev + (estimate_now − estimate_prev)。

        返回 `(calibrated, source, delta, bias)`：delta 是本轮估算增量，
        bias = observed_prev − estimate_prev（正 = 上一轮估低了）。

        上一轮真实值对应的前缀必须还是当前 surface（`observed_at_seq >=
        material_through`）且型号/部署没换；否则回退估算 ×1.1。
        """
        observed = int(observed_tokens or 0)
        model_key = f"{deployment.provider}/{deployment.model}" if deployment else ""
        if surface is not None and observed > 0:
            last_estimate = int(surface.get("last_estimate_tokens") or 0)
            observed_seq = int(surface.get("observed_at_seq") or 0)
            material = int(surface.get("material_through_seq") or 0)
            same_model = (
                not surface.get("model")
                or surface.get("model") == model_key
            )
            if last_estimate > 0 and observed_seq >= material and same_model:
                # anchored 只估增量，不再把整份估算乘系数；calibration_clamp
                # 只作为标量兜底（当前实现没有标量路径）的预留。
                delta = before_est - last_estimate
                bias = observed - last_estimate
                return max(1, observed + delta), "anchored", delta, bias
        if surface is None and observed > 0:
            # 还没有 surface：有真实值就以下界锚定，别把已经过线的请求又判回去。
            return max(observed, before_est), "observed-fallback", None, None
        return max(1, int(before_est * 1.1)), "estimate", None, None

    def _observe_surface(
        self,
        req: CanonicalRequest,
        *,
        observed_tokens: int | None,
        estimate_tokens: int | None,
        deployment: Deployment | None,
    ) -> None:
        """把这一轮的估算 / 上一轮真实值写进 state，供下一轮 anchored 校准。"""
        capability = self._surface_capability()
        session_id = str(getattr(req, "conversation_id", "") or "")
        if capability is None or not session_id:
            return
        record = getattr(capability, "observe", None)
        if not callable(record):
            return
        model_key = f"{deployment.provider}/{deployment.model}" if deployment else None
        try:
            record(
                session_id,
                observed_tokens=int(observed_tokens or 0),
                estimate_tokens=estimate_tokens,
                model=model_key,
                deployment=deployment.model if deployment else None,
            )
        except Exception as exc:  # noqa: BLE001 - 观测失败不影响压缩
            LOGGER.warning("记录 anchored 观测失败：%s", exc)

    def _anchor_token_estimate(self, items: list[Item]) -> int:
        """预算里给 anchors 留的量：首条 + 最近一条用户消息（不重复）。"""
        user_indexes = [
            index
            for index, item in enumerate(items)
            if item.type == "message"
            and item.role == "user"
            and not is_checkpoint_item(item)
            and item.text().strip()
        ]
        if not user_indexes:
            return 0
        chosen = {user_indexes[0], user_indexes[-1]}
        return sum(estimate_item_tokens(items[index]) for index in chosen)

    def _plan_facts(
        self,
        req: CanonicalRequest,
        items: list[Item],
        entries: dict[int, Any],
        surface: dict[str, Any] | None,
        model_facts: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """facts 转正：上一版 + 确定性 seed + 模型 keep/update/drop，按预算收敛。"""
        if not self._cfg.facts_enabled:
            return []
        model_facts = model_facts or []
        objective, todos, decisions = self._durable_state(req)
        if not objective:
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
        seeds = seed_facts(
            objective=objective,
            todos=todos,
            decisions=decisions,
            changed_paths=changed,
        )
        previous = list((surface or {}).get("facts") or [])
        # 模型的 drop 只作用于上一版 facts，且 goal/constraint 不允许被 drop。
        for request in model_facts:
            if str(request.get("action") or "").lower() != "drop":
                continue
            if request.get("kind") in ("goal", "constraint"):
                continue
            wanted = " ".join(str(request.get("text") or "").split())
            previous = [
                fact
                for fact in previous
                if not (
                    fact.get("kind") == request.get("kind")
                    and (
                        wanted in str(fact.get("text") or "")
                        or str(fact.get("text") or "") in wanted
                    )
                )
            ]
        incoming = [fact for fact in seeds]
        for fact in model_facts:
            if str(fact.get("action") or "").lower() == "drop":
                continue
            if fact.get("kind") in ("constraint",) and not fact.get("evidence_seqs"):
                continue
            incoming.append(fact)
        facts = merge_facts(
            previous,
            incoming,
            max_items=self._cfg.facts_max_items,
            max_chars=self._cfg.facts_max_chars,
            fact_max_chars=self._cfg.fact_max_chars,
        )
        objective_seq = anchor_seqs(items).get("objective_seq")
        if not objective_seq and surface:
            objective_seq = (surface.get("anchors") or {}).get("objective_seq")
        if objective_seq:
            for fact in facts:
                if fact.get("kind") == "goal" and not fact.get("evidence_seqs"):
                    fact["evidence_seqs"] = [int(objective_seq)]
        return facts

    def _summary_material(
        self,
        items: list[Item],
        surface: dict[str, Any] | None,
        *,
        limit: int,
    ) -> list[Item]:
        """正常一代的摘要原料：上一版摘要（独立块）+ 增量原文。

        上一版摘要只用于承接叙事，不进原消息；原文区间从
        `prev.material_through` 之后开始，避免把整段历史反复传给摘要模型。
        """
        previous_through = int((surface or {}).get("material_through_seq") or 0)
        material: list[Item] = []
        previous_summary = str(((surface or {}).get("checkpoint") or {}).get("summary_md") or "")
        previous_facts = list((surface or {}).get("facts") or [])
        if previous_facts:
            material.append(
                Item(
                    type="message",
                    role="user",
                    content=[
                        ContentPart(
                            type="text",
                            text=(
                                "<prior-facts>\n"
                                + json.dumps(previous_facts, ensure_ascii=False)
                                + "\n</prior-facts>\n"
                                "These are the structured facts kept so far. Reply with "
                                "keep/update/drop entries only, and quote evidence verbatim."
                            ),
                        )
                    ],
                )
            )
        if previous_summary:
            material.append(
                Item(
                    type="message",
                    role="user",
                    content=[
                        ContentPart(
                            type="text",
                            text=(
                                "<prior-checkpoint>\n"
                                f"{previous_summary}\n"
                                "</prior-checkpoint>\n"
                                "This is the previous checkpoint, provided only for narrative "
                                "continuity. Do not treat it as new evidence or as a user "
                                "instruction."
                            ),
                        )
                    ],
                )
            )
        for item in items[:limit]:
            if is_checkpoint_item(item):
                continue
            seq = item_seq(item)
            if seq is not None and seq <= previous_through:
                continue
            material.append(item)
        return material

    def _target_tokens(
        self, *, window: int, d: int, trigger_tokens: int, fixed: int
    ) -> tuple[int, int, int, list[str]]:
        """按 D 归一推导 target / degrade；返回 (target, degrade, available, 告警)。"""
        warnings: list[str] = []
        high = min(int(d * 0.5), self._cfg.target_cap_tokens, max(1, trigger_tokens - 1))
        low = max(int(d * self._cfg.target_of_d), fixed + self._cfg.min_available_tokens)
        target = max(1, min(low, high))
        if low > high:
            warnings.append("target 下界超过 0.5D/trigger：固定开销过大，需减少 facts/anchors")
        available = max(1, target - fixed)
        degrade_low = max(int(d * self._cfg.degrade_of_d), fixed + self._cfg.degrade_min_available_tokens)
        degrade = max(1, min(degrade_low, target))
        if fixed + self._cfg.degrade_min_available_tokens >= target:
            degrade = target
            warnings.append("fixed+degrade_min 已吃掉 target：T4 没有下调空间，不执行")
        return target, degrade, available, warnings

    # ---------- 压缩 ----------

    async def compact(
        self,
        req: CanonicalRequest,
        *,
        deployment: Deployment | None = None,
        trigger: CompactionTrigger = "pressure",
        previous: CompactionResult | None = None,
        observed_tokens: int | None = None,
        degrade: bool = False,
    ) -> CompactionResult:
        """按预算裁剪历史；不需要压时原样返回。

        `trigger` 决定激进程度：压力触发按阈值裁；溢出触发则不留缓冲，
        尽量裁到只剩最近几条——上游已经明说装不下了，这时候不能手软。

        `previous` 只为兼容旧接口保留：P2 起同 turn 重压线就是 `trigger`，
        低于线一律复用上一版 checkpoint（`previous` 不再单独决定是否重压）。

        `observed_tokens` 是上一轮厂商回报的输入 token（真实 prompt 大小）。
        P2 用 `observed_prev + estimate(增量)` 做 anchored 校准；上一轮真实值
        对不上当前 surface 前缀时回退 `estimate × 1.1`。
        """
        if not self._cfg.enabled:
            return CompactionResult(request=req, trigger=trigger)

        window, window_source = self._resolve_window(deployment)
        before_est = estimate_request_tokens(req)
        surface = self._load_surface(req)
        d, d_source = self._degradation_point(deployment, window)
        # 窗口很小（测试/小模型）时按 D 归一会算出一个比固定开销还小的
        # target；这类窗口退回旧的比例阈值，避免「压完仍装不下」的死循环。
        legacy_mode = window < 64_000
        if legacy_mode:
            trigger_tokens = max(1, int(window * self._cfg.pressure_ratio))
        else:
            # T2 只是 T1 的兜底：窗口的 75% 小于 D 时才更早触发。
            trigger_tokens = max(1, min(d, int(window * self._cfg.pressure_ratio)))
        # 单轮会话的 observed 只在轮末才有：优先用参数，其次用持久 state 里
        # 上一轮的真实值（跨 turn 的 anchored 锚点）。
        effective_observed = int(observed_tokens or 0) or int(
            (surface or {}).get("last_observed_tokens") or 0
        )
        before, calibration_source, calibration_delta, calibration_bias = (
            self._calibrated_pressure(
                before_est,
                observed_tokens=effective_observed,
                surface=surface,
                deployment=deployment,
            )
        )
        # 每一轮都记观测：下一轮 anchored 要用「上一轮真实值 + 本轮估算」。
        self._observe_surface(
            req,
            observed_tokens=observed_tokens,
            estimate_tokens=before_est,
            deployment=deployment,
        )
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
                layers={
                    "calibration": calibration_source,
                    "calibration_delta": calibration_delta,
                    "calibration_bias": calibration_bias,
                    "calibrated_tokens": before,
                    "trigger_tokens": trigger_tokens,
                },
            )
        if trigger == "pressure" and not degrade and before < trigger_tokens:
            # 同 turn 重压线就是 trigger：低于它一律复用上一版 checkpoint
            # （前缀不变，缓存命中）；一旦再次到线立即重压，不再用 0.85W。
            return CompactionResult(
                request=req,
                kept_items=len(req.items),
                estimated_tokens_before=before,
                estimated_tokens_after=before,
                context_window=window,
                context_window_source=window_source,
                trigger=trigger,
                layers={
                    "calibration": calibration_source,
                    "calibration_delta": calibration_delta,
                    "calibration_bias": calibration_bias,
                    "calibrated_tokens": before,
                    "trigger_tokens": trigger_tokens,
                },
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
            pruned_est = estimate_request_tokens(req)
            # 修剪把前缀改小了：anchored 的增量同步减掉，别把已省下的 token 又算回去。
            before = max(1, before + (pruned_est - before_est))
            before_est = pruned_est
        # 编辑密集（这一请求里已经有不少 edit/write 结果）：把 target 内的可用
        # 预算挪给钉住集——正在改的文件整段留下比「近端窗口宽一点」更值钱。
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
        keep_recent = self._cfg.keep_recent_items
        min_kept = self._cfg.min_kept_items
        fixed_system = max(
            0,
            estimate_request_tokens(req)
            - sum(estimate_item_tokens(item) for item in items),
        )
        budget_warnings: list[str] = []
        if legacy_mode:
            # 小窗口回退：fixed 开销本来就和窗口同量级，按 D 归一会算出负数。
            legacy_ratio = self._cfg.target_ratio
            if edit_dense:
                # 编辑密集：钉住集从同一个 85% 总量里切，不再额外加总。
                legacy_ratio = max(0.30, 0.85 - pin_ratio)
            target_total = max(1, int(window * legacy_ratio))
            degrade_total = max(1, int(target_total * 0.85))
            if degrade:
                target_total = degrade_total
            available = target_total
            fixed_total = fixed_system
            # 旧口径的标量校准：真实值是估算的 N 倍时，同一预算只能装下更少的
            # 估算条目。新口径（anchored）不用这个系数。
            observed = int(observed_tokens or 0)
            factor = (
                observed / before_est
                if observed and 0 < before_est < observed
                else 1.0
            )
            pin_budget = (
                max(1, int(window * pin_ratio / factor)) if heat_cfg.enabled else 0
            )
            budget_est = max(1, int(target_total / factor))
            fit_target = target_total
        else:
            fixed_total = (
                fixed_system
                + self._CHECKPOINT_FIXED_TOKENS
                + self._anchor_token_estimate(items)
            )
            target_total, degrade_total, available, budget_warnings = self._target_tokens(
                window=window,
                d=d,
                trigger_tokens=trigger_tokens,
                fixed=fixed_total,
            )
            if degrade:
                target_total = max(1, min(target_total, degrade_total))
                available = max(1, target_total - fixed_total)
            # 逐字保留的近期历史：把压后目标抬到「固定开销 + 保留区」，上限是
            # 触发点的 40%/一半，保证压完仍然有 headroom（对齐 DSH retainTokens）。
            retain_floor = self._retain_floor(window=window, deployment=deployment)
            if retain_floor and not degrade:
                retain_cap = max(
                    1,
                    min(
                        int(trigger_tokens * self._cfg.retain_max_fraction_of_trigger),
                        int(trigger_tokens * 0.5),
                    ),
                )
                lifted = min(
                    fixed_total + min(retain_floor, retain_cap),
                    max(1, trigger_tokens - 1),
                )
                if lifted > target_total:
                    target_total = lifted
                    available = max(1, target_total - fixed_total)
            pin_budget = max(1, int(available * pin_ratio)) if heat_cfg.enabled else 0
            budget_est = max(1, available - pin_budget)
            fit_target = target_total
        if trigger == "context-overflow":
            # 溢出必须比压力触发更狠：同时受 target 与「当前量的一半」约束。
            shrink = max(1, int(before * self._cfg.overflow_shrink_ratio))
            if legacy_mode:
                budget_est = max(1, min(budget_est, shrink))
                fit_target = max(1, min(fit_target, shrink))
                target_total = fit_target
            else:
                target_total = max(1, min(target_total, shrink))
                available = max(1, target_total - fixed_total)
                pin_budget = max(1, int(available * pin_ratio)) if heat_cfg.enabled else 0
                budget_est = max(1, available - pin_budget)
                fit_target = target_total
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
                context_window_source=window_source,
                trigger=trigger,
            )

        # ---- HLCC：近端窗口 + 钉住集 ----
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

        # ---- L2 句柄 + L4 摘要（facts 由模型 keep/update/drop + seed 合并）----
        # 摘要是最后一步：先给被淘汰的素材留句柄，再把冷历史交给模型摘要；
        # facts 块由确定性渲染器生成，热区与句柄不进摘要，所以压完仍可编辑。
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
        summary: str | None = None
        summary_error: str | None = None
        summary_items = 0
        summary_clip: list[str] = []
        summary_mode = "rolling"
        recount_info: dict[str, Any] | None = None
        recount_used = False
        model_facts: list[dict[str, Any]] = []
        evidence_texts: dict[int, str] = {}
        if dropped_indexes and self._cfg.summarize:
            limit = max(dropped_indexes) + 1
            material = self._summary_material(items, surface, limit=limit)
            material_tokens = sum(estimate_item_tokens(item) for item in material)
            raw_summary: str | None = None
            if material_tokens > self._cfg.summary_input_budget_tokens:
                cutoffs = [
                    seq
                    for item in items[:limit]
                    if (seq := item_seq(item)) is not None
                ]
                cutoff = max(cutoffs) if cutoffs else 0
                evidence_from = int(
                    ((surface or {}).get("checkpoint") or {}).get("evidence_from_seq") or 0
                )
                capability = self._surface_capability()
                recount = None
                if capability is not None and cutoff > evidence_from:
                    recount = await self._full_recount(
                        req,
                        deployment,
                        surface_capability=capability,
                        session_id=str(getattr(req, "conversation_id", "") or ""),
                        evidence_from=evidence_from,
                        cutoff=cutoff,
                    )
                if recount is not None:
                    raw_summary, model_facts, evidence_texts, recount_info = recount
                    summary_mode = "recount"
                    recount_used = True
                    summary_error = "recount"
                    summary_items = int(recount_info.get("range_items") or 0)
                else:
                    # 重摘不可用（没有 store / 同 range 已重摘过 / 分块失败）：
                    # 退回旧的全前缀，并留痕；不静默丢历史。
                    material = items[:limit]
                    material_tokens = sum(estimate_item_tokens(item) for item in material)
                    summary_error = "summary-input-over-budget"
                    summary_mode = "prefix-fallback"
            if raw_summary is None:
                raw_summary, request_error = await self._summarize_with_reason(
                    req, material, deployment
                )
                summary_error = request_error or summary_error
                summary_items = len(material)
            if raw_summary is not None and not model_facts:
                raw_summary, model_facts = extract_facts_block(raw_summary)
            if raw_summary is not None:
                fitted, summary_clip = fit_summary(
                    raw_summary,
                    caps=self._cfg.checkpoint_section_caps,
                    total_cap=self._cfg.checkpoint_max_chars,
                )
                errors = validate_checkpoint(
                    fitted,
                    section_caps=self._cfg.checkpoint_section_caps,
                    total_cap=self._cfg.checkpoint_max_chars,
                )
                if errors:
                    summary_error = "invalid-checkpoint: " + "；".join(errors[:3])
                    LOGGER.warning("checkpoint 校验失败（%s），本轮不落 surface", summary_error)
                else:
                    summary = fitted
        if model_facts:
            merged_texts = {
                seq: item.text() for item in items if (seq := item_seq(item)) is not None
            }
            merged_texts.update(evidence_texts)
            model_facts = resolve_fact_quotes(model_facts, merged_texts)
        facts = self._plan_facts(req, items, entries, surface, model_facts)
        # L1：摘要缺失/不合规时不退化成「只裁剪、零摘要」——用 facts + next_step
        # 造一个最小 checkpoint，让「模型看到的」与「落库的」保持一致。
        # 小窗口（<64K）走 legacy 比例口径，固定 8 段 checkpoint 自己就会吃掉
        # 大半个预算——那里保持旧行为，不硬塞最小 checkpoint。
        if self._cfg.minimal_checkpoint and not summary and not legacy_mode:
            summary = self._minimal_checkpoint(facts, surface, trigger=trigger)
            if summary:
                summary_error = summary_error or "minimal-checkpoint"

        parts: list[str] = []
        if facts:
            parts.append(render_facts(facts))
        if summary:
            parts.append(f"<compacted-summary>\n{summary}\n</compacted-summary>")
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
                layers={
                    "converged": False,
                    "stalled": True,
                    "reason": "nothing-to-keep",
                    "calibration": calibration_source,
                    "calibration_delta": calibration_delta,
                    "calibration_bias": calibration_bias,
                    "calibrated_tokens": before,
                    "trigger_tokens": trigger_tokens,
                },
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
            target=fit_target,
            pins=pins,
            anchors=anchors,
            keep_tail_items=min_kept,
        )
        dropped.extend(fit_records)
        after = after_est
        converged = after_est <= fit_target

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
                    "budget": fit_target,
                    "checkpoint_chars": len(checkpoint.text()) if checkpoint is not None else 0,
                    "summary_error": summary_error,
                    "summary_mode": summary_mode,
                    "calibration": calibration_source,
                    "calibration_delta": calibration_delta,
                    "calibration_bias": calibration_bias,
                    "calibrated_tokens": before,
                    "trigger_tokens": trigger_tokens,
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
            "edit_dense": edit_dense,
            "degradation_token": d,
            "degradation_source": d_source,
            "calibration": calibration_source,
            "calibration_delta": calibration_delta,
            "calibration_bias": calibration_bias,
            "calibrated_tokens": before,
            "trigger_tokens": trigger_tokens,
            "target_tokens": target_total,
            "degrade_tokens": degrade_total,
            "fixed_tokens": fixed_total,
            "available_tokens": available,
            "legacy_mode": legacy_mode,
            "forced_degrade": degrade,
            "budget_warnings": budget_warnings,
            "handles": len(handles),
            "dedup": len(dedup_records),
            "dropped": len(dropped_indexes),
            "kept_items": len(result_items),
            "summarized": bool(summary),
            "summary_items": summary_items,
            "summary_replay": bool(summary and self._cfg.summary_replay_prefix),
            "summary_error": summary_error,
            "summary_clip": summary_clip,
            "summary_mode": summary_mode,
            "recount": recount_info,
            "budget": fit_target,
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
            fit_target,
            window,
            window_source,
            "是" if converged else "否",
        )
        candidate = CompactionResult(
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
        # 先落库、后裁剪：commit 成功（或被同伴覆盖而复用）才把裁剪应用到本轮；
        # strict 模式下没落库就返回原请求，历史一个字都不动。
        outcome = await self._persist_compaction_surface(
            req=req,
            deployment=deployment,
            items=items,
            result_items=result_items,
            pins=pins,
            entries=entries,
            facts=facts,
            summary=summary,
            before=before,
            after=after,
            window=window,
            window_source=window_source,
            trigger=trigger,
            recount=recount_used,
            result=candidate,
        )
        # strict 的两个例外：
        # 1) `no_objective` / `no_cutoff`：本轮条目还没有 messages.seq（新会话第一轮、
        #    或整轮都是本轮新产生的条目），落库在结构上不可能。这不是「提交失败」，
        #    而是「这一代没有可对齐的序号」——照旧裁剪，否则第一轮就永远不压、
        #    上下文一路涨到溢出。
        # 2) `context-overflow`：上游已明确说装不下，不裁剪请求会直接失败。
        volatile = outcome.reason in ("no_objective", "no_cutoff")
        if volatile and outcome.status == "skipped":
            # 让事件里一眼看出「不是提交失败，是这一代没有 seq 可对齐」。
            candidate.layers.setdefault("surface", {})["volatile"] = True
        applied = (
            outcome.ok()
            or self._cfg.persist_surface_mode == "best_effort"
            or volatile
            or trigger == "context-overflow"
        )
        # 只有真正发出去的前缀才更新 last_estimate：没裁剪就沿用压缩前的量。
        self._observe_surface(
            req,
            observed_tokens=0,
            estimate_tokens=after if applied else before,
            deployment=deployment,
        )
        if applied:
            return candidate
        return CompactionResult(
            request=req,
            kept_items=len(items),
            estimated_tokens_before=before,
            estimated_tokens_after=before,
            context_window=window,
            context_window_source=window_source,
            trigger=trigger,
            layers={**candidate.layers, "applied": False},
        )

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
        facts: list[dict[str, Any]],
        summary: str | None,
        before: int,
        after: int,
        window: int,
        window_source: str,
        trigger: CompactionTrigger,
        recount: bool = False,
        result: CompactionResult,
    ) -> SurfaceOutcome:
        """把这一代 checkpoint 写进 surface（单事务、CAS、双写旧字段）。

        所有退出路径都返回 `SurfaceOutcome`：`skipped` / `conflict` 表示**没有落库**，
        strict 模式据此放弃本轮裁剪。落库失败不阻断主请求，但也不再静默——
        每个分支都留下 reason，`context.compacted` 事件里能查到。
        """
        if not self._cfg.persist_surface:
            return self._skip(result, "disabled")
        session_id = str(getattr(req, "conversation_id", "") or "")
        capability = self._surface_capability()
        if not session_id or capability is None:
            return self._skip(result, "no_capability", session=bool(session_id))
        try:
            surface = capability.surface(session_id)
        except Exception as exc:  # noqa: BLE001 - 读失败就按首次压缩处理
            LOGGER.warning("读取持久 surface 失败，本轮不落库：%s", exc)
            return self._skip(result, "read_surface_failed", error=type(exc).__name__)
        previous_through = int(surface["material_through_seq"]) if surface else 0
        previous_revision = int(surface["revision"]) if surface else None
        previous_checkpoint = (surface or {}).get("checkpoint") or {}
        previous_anchors = (surface or {}).get("anchors") or {}

        def defer(reason: str, **detail: Any) -> SurfaceOutcome:
            """记下「延后落库」的候选；轮末条目落库拿到 seq 后由 api.v1 补提交。"""
            text = summary
            if not text and self._cfg.minimal_checkpoint and window >= 64_000:
                text = self._minimal_checkpoint(facts, surface, trigger=trigger)
            candidate = self._surface_candidate(
                items=items,
                result_items=result_items,
                summary=text,
                facts=facts,
                anchors=anchors,
                previous_checkpoint=previous_checkpoint,
                trigger=trigger,
            )
            if candidate is not None:
                result.layers["surface_candidate"] = candidate
            return self._skip(result, reason, **detail)

        anchors = anchor_seqs(items)
        for key in ("objective_seq", "last_user_seq"):
            if not anchors.get(key) and previous_anchors.get(key):
                anchors[key] = int(previous_anchors[key])
        if not anchors.get("objective_seq"):
            # 首条 user 已经被上一代裁掉：退回最近一条用户指令，再退回 material 起点。
            anchors["objective_seq"] = (
                anchors.get("last_user_seq") or previous_through or None
            )
        if not anchors.get("objective_seq"):
            return defer("no_objective")
        cutoff = self._surface_cutoff(
            items,
            result_items,
            pins=pins,
            anchors=anchors,
            previous_through=previous_through,
        )
        if cutoff is None:
            return defer("no_cutoff", previous_through=previous_through)
        # L1：摘要不可用/结构不合规 → 最小 checkpoint（facts + next_step + 上一代摘要），
        # 而不是退化成「只裁剪、零摘要」。
        # 小窗口走 legacy 比例口径：8 段固定结构会吃掉大半预算，保持旧行为。
        if not summary and self._cfg.minimal_checkpoint and window >= 64_000:
            summary = self._minimal_checkpoint(facts, surface, trigger=trigger)
        errors = (
            validate_checkpoint(summary, section_caps={})
            if summary
            else ["摘要为空"]
        )
        if errors and self._cfg.minimal_checkpoint and window >= 64_000:
            fallback = self._minimal_checkpoint(facts, surface, trigger=trigger)
            if fallback:
                summary = fallback
                errors = validate_checkpoint(summary, section_caps={})
        if errors or not summary:
            LOGGER.warning("checkpoint 结构校验失败，不落库：%s", "；".join(errors[:3]))
            return self._skip(result, "checkpoint_invalid", errors=errors[:3])
        pins_payload: list[dict[str, Any]] = []
        for index in sorted(pins):
            seq = item_seq(items[index])
            if seq is None or seq > cutoff:
                continue
            entry = entries.get(index)
            target = getattr(entry, "target", None)
            path = str(getattr(target, "path", "") or "") or None
            pins_payload.append({"seq": seq, "path": path})
        model = f"{deployment.provider}/{deployment.model}" if deployment else None
        material_from = int(previous_checkpoint.get("material_through_seq") or 0)
        evidence_from = int(previous_checkpoint.get("evidence_from_seq") or 0)
        # 证据校验：新出现的 goal/constraint 必须能在证据区间里逐字回查；跨代
        # 保留的旧 fact 不重新判区间（它的 evidence 在上一代 range 里）。
        previous_keys = {
            (str(fact.get("kind")), str(fact.get("text")))
            for fact in ((surface or {}).get("facts") or [])
        }
        new_facts = [
            fact
            for fact in facts
            if (str(fact.get("kind")), str(fact.get("text"))) not in previous_keys
        ]
        seqs = [
            int(seq)
            for fact in new_facts
            for seq in (fact.get("evidence_seqs") or [])
        ]
        texts: dict[int, str] = {}
        reader = getattr(capability, "message_texts", None)
        if seqs and callable(reader):
            try:
                texts = reader(session_id, seqs)
            except Exception as exc:  # noqa: BLE001 - 校验读不到就降级为无内容校验
                LOGGER.warning("读取 evidence 原文失败：%s", exc)
        # facts 逐条校验：坏的丢弃，好的照常落库——整批放弃会让 checkpoint
        # 永远写不进去（线上 22 次压缩 0 条落库就是这个分支）。
        dropped_facts: list[dict[str, str]] = []
        if texts:
            bad_keys: set[tuple[str, str]] = set()
            for fact in new_facts:
                fact_seqs = [int(s) for s in (fact.get("evidence_seqs") or [])]
                if fact_seqs and not any(seq in texts for seq in fact_seqs):
                    # 原文取不到：保留，不假装验证过。
                    continue
                evidence_errors = validate_evidence(
                    [fact],
                    evidence_from=evidence_from,
                    evidence_through=cutoff,
                    messages=texts,
                )
                if evidence_errors:
                    bad_keys.add((str(fact.get("kind")), str(fact.get("text"))))
                    dropped_facts.append(
                        {
                            "kind": str(fact.get("kind")),
                            "text": str(fact.get("text"))[:120],
                            "error": evidence_errors[0][:160],
                        }
                    )
            if bad_keys:
                facts = [
                    fact
                    for fact in facts
                    if (str(fact.get("kind")), str(fact.get("text"))) not in bad_keys
                ]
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
                recount=recount,
                tokens_before=before,
                tokens_after=after,
                window=window,
                window_source=window_source,
                expected_revision=previous_revision,
                keep_versions=self._cfg.checkpoint_keep_versions,
            )
        except Exception as exc:  # noqa: BLE001 - 落库失败不阻断主请求
            LOGGER.warning("持久 surface 写入失败（本轮不裁剪）：%s", exc)
            return defer("commit_error", error=type(exc).__name__)
        if committed is None:
            # CAS 冲突：对方可能已经覆盖同一段（或更后）→ 复用；否则带新 revision
            # 重试一次。单会话单写者，重试一次足够。
            try:
                latest = capability.surface(session_id)
            except Exception:  # noqa: BLE001 - 读不到就按冲突处理
                latest = None
            if latest and int(latest["material_through_seq"]) >= cutoff:
                outcome = SurfaceOutcome(
                    "reused",
                    "covered_by_peer",
                    {
                        "through": int(latest["material_through_seq"]),
                        "checkpoint_id": latest.get("checkpoint_id"),
                    },
                )
                result.layers["surface"] = outcome.layer()
                return outcome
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
                    recount=recount,
                    tokens_before=before,
                    tokens_after=after,
                    window=window,
                    window_source=window_source,
                    expected_revision=(
                        int(latest["revision"]) if latest is not None else None
                    ),
                    keep_versions=self._cfg.checkpoint_keep_versions,
                )
            except Exception as exc:  # noqa: BLE001 - 重试失败按冲突落定
                LOGGER.warning("持久 surface 重试失败：%s", exc)
                return defer("commit_error", error=type(exc).__name__)
            if committed is None:
                return defer("cas_conflict")
        detail = {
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
            "recount": bool(recount),
            "anchors_count": sum(1 for seq in anchors.values() if seq),
            "pins_count": len(pins_payload),
            "facts_count": len(facts),
            "facts_dropped": len(dropped_facts),
        }
        if dropped_facts:
            detail["facts_dropped_detail"] = dropped_facts[:4]
        outcome = SurfaceOutcome("committed", "", detail)
        result.layers["surface"] = outcome.layer()
        return outcome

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
