"""契约测试：上下文压缩与溢出恢复。

分两层：

- 内核层（`portico.kernel.compaction`）：预算计算、保留区间选择、工具配对；
- 插件层（`context.compaction`）：按预算裁剪、被裁内容留痕、溢出后重试。
"""

from __future__ import annotations

from pathlib import Path

from helpers import collect, make_rc, make_request

from portico.kernel.compaction import (
    CHECKPOINT_KIND,
    CHECKPOINT_PREAMBLE_PREFIX,
    OBJECTIVE_KIND,
    CompactionPolicy,
    CompactionResult,
    dropped_records,
    estimate_item_tokens,
    estimate_request_tokens,
    estimate_text_tokens,
    is_checkpoint_item,
    select_keep_slice,
    truncate_oversized_items,
)
from portico.kernel.errors import UpstreamError
from portico.kernel.harness import PluginHarness
from portico.kernel.plugins import PluginState
from portico.kernel.prompt import build_behavior_blocks
from portico.kernel.types import (
    ContentPart,
    Deployment,
    Item,
    ModelCaps,
    SystemBlock,
    ToolDef,
)

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "context_compaction"
PRUNER_DIR = Path(__file__).resolve().parents[3] / "plugins" / "tool_result_pruner"

MODELS = """
models:
  small:
    - { provider: fake, model: fake-small, priority: 1, caps: { context_window: 1000 } }
  big:
    - { provider: fake, model: fake-big, priority: 1, caps: { context_window: 200000 } }
routing:
  default: big
"""


async def _boot(tmp_path: Path, *, models: str = MODELS, **config):
    """起内核并加载 context.compaction，返回 (harness, 压缩能力)。"""
    models_path = tmp_path / "models.yaml"
    models_path.write_text(models, encoding="utf-8")
    harness = PluginHarness(root=tmp_path)
    harness.kernel.config.models_file = models_path
    await harness.start()
    record = await harness.load(PLUGIN_DIR, config=config or None)
    assert record.state is PluginState.ACTIVE, record.error
    pruner = await harness.load(PRUNER_DIR)
    assert pruner.state is PluginState.ACTIVE, pruner.error
    compactor = harness.kernel.capabilities.get("context_compactor")
    assert compactor is not None
    return harness, compactor


def _msg(role: str, text: str) -> Item:
    return Item(type="message", role=role, content=[ContentPart(type="text", text=text)])


# ---------- 内核：token 估算 ----------


def test_estimate_text_tokens_counts_cjk_per_char():
    """CJK 与 ASCII 的估算口径（标定值见下方注释）。"""
    assert estimate_text_tokens("") == 0
    assert estimate_text_tokens("你好世界") == 3
    assert estimate_text_tokens("abcd") == 1
    assert estimate_text_tokens("abcdefgh") == 2


def test_estimate_text_tokens_matches_measured_vendor_ratio():
    """估算要贴近厂商真实口径。

    实测（智谱 glm-4.7，真实 usage 对比估算），样本与标定时完全一致：
    7000 中文字 → 真实 4218 token；48800 ASCII 字符 → 真实 11308 token。
    估算应当落在真实值的 0.9~1.3 倍内：估高了会白丢上下文，估低了会撞窗口。
    """
    chinese = "上下文压缩是把超出模型窗口的历史折叠成更短的表示，并保留最近几轮原文。" * 200
    estimated = estimate_text_tokens(chinese)
    real = 4218
    assert 0.9 * real <= estimated <= 1.3 * real, f"估算 {estimated} 与真实 {real} 偏离过多"

    english = (
        "Context compaction folds history beyond the model context window into a shorter form "
        "while keeping recent turns verbatim. " * 400
    )
    estimated_en = estimate_text_tokens(english)
    real_en = 11308
    assert 0.9 * real_en <= estimated_en <= 1.3 * real_en, (
        f"英文估算 {estimated_en} 与真实 {real_en} 偏离过多"
    )


def test_estimate_request_tokens_includes_system_blocks_and_tools():
    req = make_request(
        items=[_msg("user", "你好世界")],
        system_blocks=[{"name": "s", "text": "一二三四五"}],
        tools=[{"name": "t", "description": "abcdefgh"}],
    )
    # 消息 3（4 个中文字 × 0.6）+ 系统块 3 + 工具名 1 + 描述 2
    assert estimate_request_tokens(req) == 9


def test_estimate_item_tokens_counts_image_parts_heavily():
    """图片比文字贵得多，不能按字符数算。"""
    text_item = _msg("user", "x" * 100)
    image_item = Item(type="message", role="user", content=[ContentPart(type="image", url="http://x/y.png")])
    assert estimate_item_tokens(image_item) > estimate_item_tokens(text_item)


# ---------- 内核：保留区间 ----------


def test_select_keep_slice_keeps_recent_items():
    """超预算时从最旧的开始丢，保住最近的。"""
    items = [_msg("user", "x" * 100) for _ in range(20)]
    # 每条约 25 token，20 条共 500；预算 250 装不下全部。
    start, tokens = select_keep_slice(items, budget=250, keep_recent_items=4, min_kept_items=2)
    assert start > 0
    assert len(items) - start >= 2
    assert tokens <= 250 + estimate_item_tokens(items[0])


def test_select_keep_slice_keeps_everything_when_within_budget():
    """没超预算就一条都不丢。"""
    items = [_msg("user", "x" * 100) for _ in range(20)]
    start, tokens = select_keep_slice(items, budget=500, keep_recent_items=4, min_kept_items=2)
    assert start == 0
    assert tokens == 20 * estimate_item_tokens(items[0])


def test_select_keep_slice_respects_min_kept_items():
    """压得太狠时至少留下 min_kept_items 条。"""
    items = [_msg("user", "x" * 100) for _ in range(10)]
    start, _ = select_keep_slice(items, budget=1, keep_recent_items=2, min_kept_items=4)
    assert len(items) - start >= 4


def test_select_keep_slice_keeps_tool_call_and_result_together():
    """工具调用与结果必须成对：切点不能把它们分开。"""
    items = [
        _msg("user", "旧消息" * 50),
        Item(type="function_call", call_id="c1", name="search", arguments={"q": "x"}),
        Item(type="function_call_output", call_id="c1", content=[ContentPart(type="text", text="结果" * 50)]),
        _msg("user", "最新问题"),
    ]
    start, _ = select_keep_slice(items, budget=10, keep_recent_items=1, min_kept_items=1)
    kept = items[start:]
    # 留下来的部分里，function_call 与它的结果要么都在，要么都不在。
    call_ids = {i.call_id for i in kept if i.type == "function_call"}
    out_ids = {i.call_id for i in kept if i.type == "function_call_output"}
    assert call_ids == out_ids


def test_select_keep_slice_never_leaves_orphan_tool_call():
    """穷举各种布局：留下的部分里不能有落单的 function_call。

    上游收到没有对应结果的 function_call 会直接报错，所以这个不变式必须成立。
    """

    def call(cid: str = "c1") -> Item:
        return Item(type="function_call", call_id=cid, name="search", arguments={"q": "x"})

    def out(cid: str = "c1") -> Item:
        return Item(type="function_call_output", call_id=cid, content=[ContentPart(type="text", text="结果")])

    layouts = {
        "调用在前": [call(), out()],
        "结果在前": [out(), call()],
        "调用单独在后": [out(), _msg("user", "中间"), call()],
        "调用单独在前": [call(), _msg("user", "中间"), out()],
    }
    for label, pair in layouts.items():
        for prefix in range(3):
            for budget in (1, 3, 10, 50):
                items = [_msg("user", "旧" * 200) for _ in range(prefix)] + pair + [_msg("user", "最新")]
                start, _ = select_keep_slice(
                    items, budget=budget, keep_recent_items=1, min_kept_items=1
                )
                kept = items[start:]
                call_ids = {i.call_id for i in kept if i.type == "function_call"}
                out_ids = {i.call_id for i in kept if i.type == "function_call_output"}
                assert call_ids == out_ids, f"{label} prefix={prefix} budget={budget} 切出了落单的工具调用"


def test_dropped_records_describe_what_was_cut():
    """留痕要能说清裁掉了什么。"""
    items = [_msg("user", "第一段"), _msg("assistant", "第二段"), _msg("user", "第三段")]
    records = dropped_records(items, 2)
    assert len(records) == 2
    assert records[0]["action"] == "drop"
    assert records[0]["index"] == 0
    assert records[0]["role"] == "user"
    assert records[0]["chars"] == 3
    assert records[0]["estimated_tokens"] > 0


def test_policy_budget_reserves_room_for_output():
    policy = CompactionPolicy(output_reserve_ratio=0.2)
    assert policy.budget_for(1000) == 800


def test_policy_should_compact_only_above_threshold():
    policy = CompactionPolicy(pressure_ratio=0.75)
    assert policy.should_compact(750, 1000) is True
    assert policy.should_compact(700, 1000) is False
    assert policy.should_compact(0, 1000) is False
    assert policy.should_compact(100, 0) is False


# ---------- 内核：超长消息截断 ----------


def test_truncate_oversized_items_cuts_message_bigger_than_window():
    """单条消息比整个窗口还大时，丢历史也没用，只能截它的正文。"""
    items = [
        _msg("user", "旧" * 50000),
        _msg("assistant", "答"),
        _msg("user", "最新"),
    ]
    out, truncated = truncate_oversized_items(items, budget=1000, keep_tail_items=2)
    assert truncated, "超长消息应当被截断"
    assert estimate_request_tokens(make_request(items=out)) <= 1000
    # 留痕要说清截了多少
    assert truncated[0]["chars_before"] > truncated[0]["chars_after"]
    assert truncated[0]["estimated_tokens_after"] < truncated[0]["estimated_tokens_before"]


def test_truncate_oversized_items_leaves_small_messages_alone():
    """都装得下时不动任何东西。"""
    items = [_msg("user", "小一"), _msg("assistant", "小二")]
    out, truncated = truncate_oversized_items(items, budget=1000, keep_tail_items=2)
    assert truncated == []
    assert out == items


def test_truncate_oversized_items_keeps_recent_turn_intact():
    """最近的一条（用户刚问的）不能被截掉。"""
    items = [
        _msg("user", "旧" * 50000),
        _msg("user", "这个问题请认真回答"),
    ]
    out, _ = truncate_oversized_items(items, budget=1000, keep_tail_items=1)
    assert out[-1].text() == "这个问题请认真回答"


# ---------- 内核：分层截断（任务锚点 vs 载荷） ----------


def _attachment_item(instruction: str, *, count: int = 20, size: int = 40000) -> Item:
    """线上那条用户消息的形状：20 字指令 + 一堆大附件正文。"""
    parts = [ContentPart(type="text", text=instruction)]
    for index in range(count):
        parts.append(
            ContentPart(
                type="text",
                text=f'<attachment name="doc{index}.html">\n{"x" * size}\n</attachment>',
            )
        )
    return Item(type="message", role="user", content=parts)


def test_truncate_keeps_task_instruction_and_cuts_attachment_payload():
    """任务指令要活下来：削减量由附件正文承担。

    线上踩过：一条消息 = 20 字指令 + 20 份 HTML 时，按「整条一个比例」截断
    会把指令砍到只剩 3 个字（「将这些…」），几百 KB 的材料却只砍掉 15%——
    留下的全是材料，丢掉的恰好是任务本身。
    """
    instruction = "将这些文档归档到doc目录下的合适路径下"
    items = [_attachment_item(instruction)]
    out, truncated = truncate_oversized_items(items, budget=1000, keep_tail_items=2)
    assert truncated, "超长消息应当被截断"
    assert out[0].content[0].text == instruction, "任务指令必须原样保留"
    assert len(out[0].content[1].text or "") < len(items[0].content[1].text or ""), "载荷要被砍"
    assert estimate_request_tokens(make_request(items=out)) <= 1000


def test_truncate_keeps_short_notes_next_to_the_instruction():
    """指令旁边的短备注也值得留（它比附件便宜得多）。"""
    items = [
        Item(
            type="message",
            role="user",
            content=[
                ContentPart(type="text", text="把这些文档归档"),
                ContentPart(type="text", text="顺带看看版本号"),
                ContentPart(type="text", text="x" * 40000),
            ],
        )
    ]
    out, _ = truncate_oversized_items(items, budget=1000, keep_tail_items=2)
    assert out[0].content[0].text == "把这些文档归档"
    assert out[0].content[1].text == "顺带看看版本号"


def test_protected_item_is_shrunk_only_as_last_resort():
    """保护区里的条目最后才动；动的时候走的还是分层规则，指令不丢。"""
    instruction = "把这些文档归档"
    items = [_attachment_item(instruction, count=5)]
    out, truncated = truncate_oversized_items(
        items, budget=1000, keep_tail_items=2, protected_indexes={0}
    )
    assert truncated, "装不下时保护区里的条目也得让位"
    assert out[0].content[0].text == instruction


def test_long_task_description_is_not_cut_while_payload_can_absorb():
    """长任务描述不该在还有余量时被砍：载荷够吸收时就不动它。"""
    instruction = "任务：" + "详情" * 10000  # 两万字的任务描述
    items = [_attachment_item(instruction, count=3, size=40000)]
    out, _ = truncate_oversized_items(items, budget=20000, keep_tail_items=2)
    assert out[0].content[0].text == instruction, "任务描述必须原样保留"
    assert estimate_request_tokens(make_request(items=out)) <= 20000


def test_single_huge_message_still_fits_the_budget():
    """只有一条超长消息（没有载荷可砍）时，也必须压进预算。"""
    items = [_msg("user", "旧" * 50000)]
    out, truncated = truncate_oversized_items(items, budget=1000, keep_tail_items=2)
    assert truncated
    assert estimate_request_tokens(make_request(items=out)) <= 1000


# ---------- 插件：按预算裁剪 ----------


async def test_plugin_registers_compactor_capability(tmp_path):
    harness, _ = await _boot(tmp_path)
    try:
        providers = harness.kernel.capabilities.providers("context_compactor")
        assert providers and providers[0].plugin_id == "context.compaction"
    finally:
        await harness.stop()


async def test_plugin_leaves_short_requests_untouched(tmp_path):
    """没超预算就不裁。"""
    harness, compactor = await _boot(tmp_path)
    try:
        req = make_request(items=[_msg("user", "你好")])
        result = await compactor.compact(req, deployment=None, trigger="pressure")
        assert isinstance(result, CompactionResult)
        assert result.compacted is False
        assert result.dropped == []
        assert len(result.request.items) == len(req.items)
    finally:
        await harness.stop()


async def test_plugin_trims_old_items_when_over_budget(tmp_path):
    """超预算时裁掉最旧的消息，保住最近的。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "旧消息" * 200) for _ in range(20)]
        items.append(_msg("user", "最新问题"))
        req = make_request(items=items)
        deployment = Deployment(provider="fake", model="fake-small", caps=ModelCaps(context_window=1000))
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted is True
        assert len(result.dropped) > 0
        # 最近的这条必须留着
        assert result.request.items[-1].text() == "最新问题"
        assert result.estimated_tokens_after < result.estimated_tokens_before
        assert result.context_window == 1000
    finally:
        await harness.stop()


async def test_plugin_keeps_system_blocks_and_tools(tmp_path):
    """裁剪只动消息：系统块与工具定义原样保留。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "旧消息" * 200) for _ in range(20)]
        req = make_request(
            items=items,
            system_blocks=[{"name": "mem", "text": "记住这条"}],
            tools=[{"name": "search", "description": "搜"}],
        )
        deployment = Deployment(provider="fake", model="fake-small", caps=ModelCaps(context_window=1000))
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted is True
        assert result.request.system_blocks[0].text == "记住这条"
        assert result.request.tools[0].name == "search"
    finally:
        await harness.stop()


async def test_plugin_overflow_trigger_compacts_harder(tmp_path):
    """溢出触发比压力触发更激进：留得更少。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "旧消息" * 100) for _ in range(20)]
        items.append(_msg("user", "最新问题"))
        req = make_request(items=items)
        deployment = Deployment(provider="fake", model="fake-small", caps=ModelCaps(context_window=1000))

        pressure = await compactor.compact(req, deployment=deployment, trigger="pressure")
        overflow = await compactor.compact(req, deployment=deployment, trigger="context-overflow")
        assert overflow.trigger == "context-overflow"
        assert overflow.compacted is True
        assert len(overflow.request.items) <= len(pressure.request.items)
    finally:
        await harness.stop()


async def test_plugin_overflow_shrinks_by_current_size_not_configured_window(tmp_path):
    """溢出时按当前请求的实际大小收敛，不信配置里的窗口。

    配置的窗口可能本来就填错了（实测智谱官方 128K，配置写成 500K 时
    网关以为装得下，上游直接拒绝）。这时只有按实际量收敛才救得回来。
    """
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "旧消息" * 1000) for _ in range(20)]
        req = make_request(items=items)
        # 窗口故意配得很大：按配置不该压，但上游已经报溢出了
        deployment = Deployment(provider="fake", model="fake-small", caps=ModelCaps(context_window=500000))

        result = await compactor.compact(req, deployment=deployment, trigger="context-overflow")
        assert result.compacted is True
        # 目标：压到原来的一半以内（overflow_shrink_ratio 默认 0.5）
        assert result.estimated_tokens_after <= result.estimated_tokens_before * 0.5 + 1
    finally:
        await harness.stop()


async def test_plugin_uses_configured_context_window_override(tmp_path):
    """LiteLLM 查不到的型号靠配置写窗口。"""
    harness, compactor = await _boot(
        tmp_path,
        context_windows={"minimax/MiniMax-M4": 1000000},
    )
    try:
        deployment = Deployment(provider="minimax", model="MiniMax-M4")
        req = make_request(items=[_msg("user", "你好")])
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.context_window == 1000000
    finally:
        await harness.stop()


async def test_compaction_keeps_original_and_latest_user_task(tmp_path):
    """压缩不能把用户任务裁掉：首条原始任务和最新指令都必须保留。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "原始任务：给对话界面加轮次跳转")] + [
            _msg("assistant", "中间工具输出" * 80) for _ in range(20)
        ] + [_msg("user", "最新指令：先看 DSH 的实现")]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted
        texts = [item.text() for item in result.request.items]
        assert "原始任务：给对话界面加轮次跳转" in texts
        assert "最新指令：先看 DSH 的实现" in texts
    finally:
        await harness.stop()


async def test_compaction_uses_dsh_style_summary_checkpoint(tmp_path):
    """参考 DSH：旧跨度替换成模型生成的结构化 checkpoint，而不是直接丢掉任务。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = """## Primary Request and Intent
- Add turn jump navigation to the chat UI, following DSH.
## Key Technical Concepts
- React, MessageList, DSH turn outline.
## Files and Code
- web/src/features/chat/MessageList.tsx
## Errors and Fixes
- (none)
## Pending Jobs
- Implement the turn outline.
## Current Work
- Read the existing chat UI and DSH behavior.
## Next Step
- Add the turn navigation component.
## Critical Context
- User asked to reference DSH."""
        items = [_msg("user", "给对话界面加轮次跳转，参考 DSH")] + [
            _msg("assistant", "中间工具输出" * 80) for _ in range(20)
        ]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.summary_text
        assert result.request.items[0].text().startswith("This is an automatically generated checkpoint")
        assert "<compacted-summary>" in result.request.items[0].text()
        # 落库诊断：结果里带一份「模型真正看到的 checkpoint」全文。
        assert result.checkpoint_text
        assert result.checkpoint_text.startswith("This is an automatically generated checkpoint")
        assert "<compacted-summary>" in result.checkpoint_text
        assert result.estimated_tokens_after < result.estimated_tokens_before
        # 原始任务是锚点：现在它不再被裁掉，而是逐字留在请求里（比塞进摘要更强）。
        kept_texts = [item.text() for item in result.request.items]
        assert any("给对话界面加轮次跳转，参考 DSH" in text for text in kept_texts), (
            "首条用户任务必须逐字留下（锚点），不能只出现在摘要里"
        )
    finally:
        await harness.stop()


async def test_prunes_oversized_tool_result_before_summary(tmp_path):
    """DSH pruner：超长 tool result 先削 head/tail，仍保留调用配对。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [
            _msg("user", "执行一个会返回大量输出的命令"),
            Item(type="function_call", call_id="c1", name="bash", arguments={"command": "x"}),
            Item(
                type="function_call_output",
                call_id="c1",
                content=[ContentPart(type="text", text="A" * 4000 + "B" * 12000)],
            ),
        ]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        # 小窗口先触发压缩，再由 pruner 削工具输出
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted
        output = next(i for i in result.request.items if i.type == "function_call_output")
        assert "[... tool result middle pruned ...]" in output.text()
        assert len(output.text()) < 4000 + 12000
        assert any(record["action"] == "prune_tool_result" for record in result.dropped)
    finally:
        await harness.stop()


async def test_plugin_falls_back_when_window_unknown(tmp_path):
    """窗口查不到时用兜底值，不会崩。"""
    harness, compactor = await _boot(tmp_path, fallback_context_window=64000)
    try:
        deployment = Deployment(provider="mystery", model="unknown-model")
        req = make_request(items=[_msg("user", "你好")])
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.context_window == 64000
    finally:
        await harness.stop()


async def test_plugin_reports_where_the_window_came_from(tmp_path):
    """窗口这个数字的来源要能查：查得到的与猜的，处置方式不一样。"""
    harness, compactor = await _boot(tmp_path)
    try:
        deployment = Deployment(provider="fake", model="fake-small", caps=ModelCaps(context_window=1000))
        req = make_request(items=[_msg("user", "你好")])
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.context_window == 1000
        assert result.context_window_source == "caps"
    finally:
        await harness.stop()


async def test_compaction_window_wins_over_the_full_context_window(tmp_path):
    """flash 类模型：真实窗口 200K，但压缩按 1K 的保守窗口算。"""
    harness, compactor = await _boot(tmp_path)
    try:
        deployment = Deployment(
            provider="fake",
            model="fake-small",
            caps=ModelCaps(context_window=200_000, compaction_window=1_000),
        )
        items = [_msg("user", "旧" * 200) for _ in range(20)]
        req = make_request(items=items)
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted is True
        assert result.context_window == 1_000
        assert result.context_window_source == "caps.compaction"
        assert len(result.request.items) < len(items)
    finally:
        await harness.stop()


async def test_config_override_still_wins_over_compaction_window(tmp_path):
    """人工覆盖的 context_windows 优先级最高。"""
    harness, compactor = await _boot(
        tmp_path, context_windows={"fake/fake-small": 1_000}
    )
    try:
        deployment = Deployment(
            provider="fake",
            model="fake-small",
            caps=ModelCaps(context_window=200_000, compaction_window=5_000),
        )
        items = [_msg("user", "旧" * 200) for _ in range(20)]
        req = make_request(items=items)
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted is True
        assert result.context_window == 1_000
        assert result.context_window_source == "config"
    finally:
        await harness.stop()


async def test_compaction_window_larger_than_context_window_is_clamped(tmp_path):
    """配置写反（压缩窗口 > 真实窗口）时按真实窗口收敛。"""
    harness, compactor = await _boot(tmp_path)
    try:
        deployment = Deployment(
            provider="fake",
            model="fake-small",
            caps=ModelCaps(context_window=1_000, compaction_window=2_000),
        )
        items = [_msg("user", "旧" * 200) for _ in range(20)]
        req = make_request(items=items)
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted is True
        assert result.context_window == 1_000
        assert result.context_window_source == "caps.compaction"
    finally:
        await harness.stop()


async def test_unknown_window_does_not_truncate_on_pressure(tmp_path):
    """窗口查不到时（兜底值是猜的），不拿猜的阈值去裁用户的内容。

    线上踩过：新型号查不到窗口 → 兜底 128K → 38 万 token 的请求被判成超窗
    三倍 → 20 字的指令被砍到只剩 3 个字。窗口是猜的就不能据此销毁内容，
    等上游真的报装不下（overflow）再压。
    """
    harness, compactor = await _boot(tmp_path, fallback_context_window=1000)
    try:
        deployment = Deployment(provider="mystery", model="unknown-model")
        items = [_msg("user", "任务：把文档归档" + "旧" * 50000)]
        req = make_request(items=items)
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted is False
        assert result.context_window_source == "fallback"
        assert result.request.items[0].text() == items[0].text()
    finally:
        await harness.stop()


async def test_unknown_window_still_compacts_on_overflow_and_keeps_the_task(tmp_path):
    """上游真的说装不下时才压；压完任务指令还在。"""
    harness, compactor = await _boot(tmp_path, fallback_context_window=1000)
    try:
        deployment = Deployment(provider="mystery", model="unknown-model")
        items = [_msg("user", "任务：把文档归档" + "旧" * 50000)]
        req = make_request(items=items)
        result = await compactor.compact(req, deployment=deployment, trigger="context-overflow")
        assert result.compacted is True
        assert result.request.items[0].text().startswith("任务：把文档归档")
    finally:
        await harness.stop()


async def test_compaction_keeps_task_instruction_when_attachments_are_huge(tmp_path):
    """线上那条消息的形状：20 字指令 + 20 份大文档。压完指令必须还在。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_attachment_item("将这些文档归档到doc目录下的合适路径下")]
        req = make_request(items=items)
        deployment = Deployment(provider="fake", model="fake-small", caps=ModelCaps(context_window=1000))
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted is True
        assert result.request.items[0].content[0].text == "将这些文档归档到doc目录下的合适路径下"
    finally:
        await harness.stop()


async def test_plugin_disabled_does_not_compact(tmp_path):
    """插件关掉就不压。"""
    harness, compactor = await _boot(tmp_path, enabled=False)
    try:
        items = [_msg("user", "旧消息" * 500) for _ in range(20)]
        req = make_request(items=items)
        deployment = Deployment(provider="fake", model="fake-small", caps=ModelCaps(context_window=1000))
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted is False
        assert len(result.request.items) == len(items)
    finally:
        await harness.stop()


# ---------- 插件：按厂商真实 token 校准 ----------


async def test_observed_tokens_trigger_pressure_compaction(tmp_path):
    """字符估算偏小、但厂商真实 token 已经过线时，照样压。

    线上实测：压缩到「估算 9 万」的请求，厂商实际计费 11.3 万~12.6 万
    （中文字符估算 0.6 token/字偏低）。只看估算的话压力阈值会被放大 27%~40%，
    flash 类模型已经在退化区里打转还没触发压缩。
    """
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "旧消息" * 5) for _ in range(20)]
        items.append(_msg("user", "最新问题"))
        req = make_request(items=items)
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )

        estimated = estimate_request_tokens(req)
        assert estimated < int(1000 * 0.75), "前提：估算值本身还没过压力线"

        # 没有真实值：不压。
        baseline = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert baseline.compacted is False

        # 厂商回报的真实 token 过了压力线：压，并且留痕用真实值。
        result = await compactor.compact(
            req,
            deployment=deployment,
            trigger="pressure",
            observed_tokens=800,
        )
        assert result.compacted is True
        assert result.estimated_tokens_before == 800
        assert result.estimated_tokens_after < 800
        assert result.request.items[-1].text() == "最新问题"
    finally:
        await harness.stop()


async def test_observed_tokens_scale_the_keep_budget(tmp_path):
    """校准后按真实口径裁：同样的估算值，真实 token 越大留得越少。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "旧消息" * 20) for _ in range(40)]
        items.append(_msg("user", "最新问题"))
        req = make_request(items=items)
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )

        plain = await compactor.compact(req, deployment=deployment, trigger="pressure")
        calibrated = await compactor.compact(
            req,
            deployment=deployment,
            trigger="pressure",
            observed_tokens=2000,
        )
        assert plain.compacted is True and calibrated.compacted is True
        assert calibrated.kept_items < plain.kept_items
        assert calibrated.request.items[-1].text() == "最新问题"
    finally:
        await harness.stop()


async def test_observed_tokens_do_not_inflate_below_estimate(tmp_path):
    """真实值比估算还小（英文为主）时不要反向放大估算。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "old message " * 400) for _ in range(10)]
        items.append(_msg("user", "latest"))
        req = make_request(items=items)
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        estimated = estimate_request_tokens(req)
        result = await compactor.compact(
            req,
            deployment=deployment,
            trigger="pressure",
            observed_tokens=10,
        )
        assert result.estimated_tokens_before == estimated
    finally:
        await harness.stop()


async def test_recompact_ratio_allows_repack_before_cache_friendly_ceiling(tmp_path):
    """同一轮里重压线是 0.85：过了就重压，没过就复用旧 checkpoint。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "旧消息" * 5) for _ in range(24)]
        items.append(_msg("user", "最新问题"))
        req = make_request(items=items)
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        # 已经在本轮压过一次：previous.compacted=True 让插件走「复用」分支。
        previous = CompactionResult(request=req, dropped=[{"action": "drop", "index": 0}])

        # 900 ≥ 0.85×1000：重压。
        repacked = await compactor.compact(
            req,
            deployment=deployment,
            trigger="pressure",
            previous=previous,
            observed_tokens=900,
        )
        assert repacked.compacted is True

        # 800 < 0.85×1000：沿用旧 checkpoint，不再改写前缀。
        reused = await compactor.compact(
            req,
            deployment=deployment,
            trigger="pressure",
            previous=previous,
            observed_tokens=800,
        )
        assert reused.compacted is False
        assert reused.request is req
    finally:
        await harness.stop()


# ---------- 管线集成：溢出恢复 ----------


async def test_pipeline_publishes_compaction_trace(tmp_path):
    """被裁内容进事件流（只写日志，不进模型）。"""
    harness, _ = await _boot(tmp_path)
    try:
        seen: list[dict] = []
        harness.kernel.events.subscribe("context.compacted", lambda name, payload: seen.append(payload))

        items = [_msg("user", "旧消息" * 300) for _ in range(20)]
        items.append(_msg("user", "最新问题"))
        req = make_request(items=items, model="small")
        await collect(harness.kernel.stream_chat(req, make_rc()))

        assert seen, "应当发布压缩留痕"
        payload = seen[-1]
        assert payload["trigger"] == "pressure"
        assert payload["dropped_count"] > 0
        assert payload["kept_items"] > 0
        assert payload["estimated_tokens_after"] < payload["estimated_tokens_before"]
    finally:
        await harness.stop()


async def test_pipeline_retries_after_context_overflow(tmp_path):
    """上游报上下文溢出时，压缩后重试一次并成功。"""
    harness, _ = await _boot(tmp_path)
    try:
        fake = harness.fake_llm
        calls: list[int] = []

        async def stream(req):
            calls.append(len(req.items))
            if len(calls) == 1:
                raise UpstreamError("maximum context length exceeded")
            for ev in fake.script:
                yield ev.model_copy(deep=True)

        fake.stream = stream  # type: ignore[method-assign]

        items = [_msg("user", "旧消息" * 300) for _ in range(20)]
        items.append(_msg("user", "最新问题"))
        req = make_request(items=items, model="small")
        events = await collect(harness.kernel.stream_chat(req, make_rc()))

        assert len(calls) == 2, "应当压缩后重试一次"
        assert calls[1] < calls[0], "重试时带的消息应当更少"
        assert any(ev.type == "end" for ev in events)
        assert not any(ev.type == "error" for ev in events)
    finally:
        await harness.stop()


async def test_pipeline_does_not_retry_when_content_already_streamed(tmp_path):
    """已经吐过正文就不重试：客户端会收到两段内容。"""
    harness, _ = await _boot(tmp_path)
    try:
        fake = harness.fake_llm
        calls: list[int] = []

        async def stream(req):
            calls.append(len(req.items))
            yield fake.script[0]  # start
            yield fake.script[1]  # text.delta
            raise UpstreamError("maximum context length exceeded")

        fake.stream = stream  # type: ignore[method-assign]

        items = [_msg("user", "旧消息" * 300) for _ in range(20)]
        req = make_request(items=items, model="small")
        events = await collect(harness.kernel.stream_chat(req, make_rc()))

        assert len(calls) == 1, "吐过正文就不该重试"
        assert any(ev.type == "error" for ev in events)
    finally:
        await harness.stop()


async def test_pipeline_retries_repeatedly_until_it_fits(tmp_path):
    """上游连续报溢出时要多压几次，每次压得更狠，直到装得下。

    实测（智谱 glm-4.5-air，官方窗口 128K）：配错窗口时第一次压完仍超，
    第二次压完上游才接受——只压一次是不够的。
    """
    harness, _ = await _boot(tmp_path)
    try:
        fake = harness.fake_llm
        calls: list[int] = []

        async def stream(req):
            calls.append(len(req.items))
            # 前两次报溢出，第三次放行
            if len(calls) <= 2:
                raise UpstreamError("Prompt exceeds max length")
            for ev in fake.script:
                yield ev.model_copy(deep=True)

        fake.stream = stream  # type: ignore[method-assign]

        items = [_msg("user", "旧消息" * 300) for _ in range(20)]
        req = make_request(items=items, model="small")
        events = await collect(harness.kernel.stream_chat(req, make_rc()))

        assert len(calls) == 3, f"应当重试到第三次才成功，实际调用 {len(calls)} 次"
        assert any(ev.type == "end" for ev in events)
        assert not any(ev.type == "error" for ev in events)
    finally:
        await harness.stop()


async def test_pipeline_recognizes_real_vendor_overflow_wording(tmp_path):
    """上游各家措辞不同：智谱说的是 `Prompt exceeds max length`。

    漏认这个措辞，本该恢复的请求就会直接失败。
    """
    harness, _ = await _boot(tmp_path)
    try:
        fake = harness.fake_llm
        calls: list[int] = []

        async def stream(req):
            calls.append(len(req.items))
            if len(calls) == 1:
                raise UpstreamError(
                    "litellm.BadRequestError: ZaiException - Prompt exceeds max length"
                )
            for ev in fake.script:
                yield ev.model_copy(deep=True)

        fake.stream = stream  # type: ignore[method-assign]

        items = [_msg("user", "旧消息" * 300) for _ in range(20)]
        req = make_request(items=items, model="small")
        events = await collect(harness.kernel.stream_chat(req, make_rc()))

        assert len(calls) == 2, "识别到溢出就应当压缩后重试"
        assert any(ev.type == "end" for ev in events)
    finally:
        await harness.stop()


async def test_pipeline_passes_through_when_no_compactor_installed(tmp_path):
    """没装压缩插件时，管线行为不变（长请求照发）。"""
    models_path = tmp_path / "models.yaml"
    models_path.write_text(MODELS, encoding="utf-8")
    harness = PluginHarness(root=tmp_path)
    harness.kernel.config.models_file = models_path
    await harness.start()
    try:
        items = [_msg("user", "旧消息" * 300) for _ in range(20)]
        req = make_request(items=items, model="small")
        events = await collect(harness.kernel.stream_chat(req, make_rc()))
        assert any(ev.type == "end" for ev in events)
        assert harness.fake_llm.requests[0].items == items
    finally:
        await harness.stop()


# ---------- 一个 turn 只压一次：复用 checkpoint 才能保住提示缓存 ----------


async def test_previous_compaction_is_reused_until_window_is_tight(tmp_path):
    """带 previous 时，只有逼近窗口才允许改写前缀。"""
    harness, compactor = await _boot(tmp_path, models=MODELS)
    try:
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        # 50 × 25 token = 1250：超过 75% 压力线，第一次真的裁
        heavy = make_request(items=[_msg("user", "a" * 100) for _ in range(50)], model="small")
        first = await compactor.compact(heavy, deployment=deployment, trigger="pressure")
        assert first.compacted

        # 800 token（0.8×窗口）：没有 previous 时会裁；带 previous 且没到 85% 就复用 checkpoint
        reuse = make_request(items=[_msg("user", "a" * 100) for _ in range(32)], model="small")
        alone = await compactor.compact(reuse, deployment=deployment, trigger="pressure")
        assert alone.compacted
        second = await compactor.compact(
            reuse, deployment=deployment, trigger="pressure", previous=first
        )
        assert not second.compacted

        # 900 token（0.9×窗口）：超过 85%，允许再压一次
        tight = make_request(items=[_msg("user", "a" * 100) for _ in range(36)], model="small")
        third = await compactor.compact(
            tight, deployment=deployment, trigger="pressure", previous=first
        )
        assert third.compacted

        # 上游已经报装不下时不要犹豫：溢出触发不看 previous
        fourth = await compactor.compact(
            reuse, deployment=deployment, trigger="context-overflow", previous=first
        )
        assert fourth.compacted
    finally:
        await harness.stop()


async def test_recompact_ratio_is_configurable(tmp_path):
    """recompact_ratio 调低后，第二次就会被允许重压（不想留太大余量时）。"""
    harness, compactor = await _boot(tmp_path, models=MODELS, recompact_ratio=0.5)
    try:
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        heavy = make_request(items=[_msg("user", "a" * 100) for _ in range(50)], model="small")
        first = await compactor.compact(heavy, deployment=deployment, trigger="pressure")
        assert first.compacted
        reuse = make_request(items=[_msg("user", "a" * 100) for _ in range(36)], model="small")
        second = await compactor.compact(
            reuse, deployment=deployment, trigger="pressure", previous=first
        )
        assert second.compacted
    finally:
        await harness.stop()


async def test_summary_request_advertises_no_tools_when_replay_off(tmp_path):
    """冷前缀模式：摘要轮 tools=[]，宣传工具的块必须一起去掉，散文块也不例外。

    以前只摘 `tool:*` 块，行为准则与技能目录照旧留着——那一轮模型被教着去调
    并不存在的工具，正是「提示词与请求工具同源」要防的形态。热前缀复用
    （`summary_replay_prefix`）关掉、或带 tools 的摘要请求失败回落时，走这条路。
    """
    harness, compactor = await _boot(tmp_path, summary_replay_prefix=False)
    try:
        harness.fake_llm.complete_text = """## Primary Request and Intent
- Add turn jump navigation to the chat UI, following DSH.
## Key Technical Concepts
- React, MessageList, DSH turn outline.
## Files and Code
- web/src/features/chat/MessageList.tsx
## Errors and Fixes
- (none)
## Pending Jobs
- Implement the turn outline.
## Current Work
- Read the existing chat UI and DSH behavior.
## Next Step
- Add the turn navigation component.
## Critical Context
- User asked to reference DSH."""
        items = [_msg("user", "给对话界面加轮次跳转，参考 DSH")] + [
            _msg("assistant", "中间工具输出" * 80) for _ in range(20)
        ]
        fragments = build_behavior_blocks(
            ["todo_write", "create_goal", "job_start", "job_output", "job_kill"]
        )
        req = make_request(
            items=items,
            model="small",
            system_blocks=[
                SystemBlock(
                    name="skills",
                    order=50,
                    text="以下技能可用（按需用 skill 工具加载正文）",
                    advertises=["skill"],
                ),
                *fragments,
                SystemBlock(
                    name="portico:web-dev",
                    order=10150,
                    text="## Developing Portico itself\n后台进程用 job_start",
                    advertises=["job_start"],
                ),
                SystemBlock(name="tool:bash", order=1000, text="## bash"),
                SystemBlock(name="runtime:context", order=9000, text="工作区：/tmp/demo"),
            ],
            tools=[ToolDef(name="bash"), ToolDef(name="todo_write")],
        )
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )

        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.summary_text

        summary_req = harness.fake_llm.requests[-1]
        assert summary_req.tools == []
        names = {block.name for block in summary_req.system_blocks}
        assert "tool:bash" not in names
        assert "skills" not in names
        assert "portico:web-dev" not in names
        # 行为片段整块去掉：它们通篇都在教模型调这一轮并不存在的工具。
        assert not any(name.startswith("behavior:") for name in names)
        # 与工具无关的块照旧保留
        assert "runtime:context" in names
        summary_behavior = next(
            block for block in summary_req.system_blocks if block.name == "agent:behavior"
        )
        assert "todo_write" not in summary_behavior.text
        assert "create_goal" not in summary_behavior.text
        assert "job_start" not in summary_behavior.text
        assert summary_behavior.advertises == []
    finally:
        await harness.stop()


# ---------- 插件：热区分层（HLCC） ----------

VALID_SUMMARY = """## Primary Request and Intent
- 实现分档价，按 todo 推进。
## Key Technical Concepts
- Python, YAML 价目表。
## Files and Code
- src/portico/kernel/pricing.py
## Errors and Fixes
- (none)
## Pending Jobs
- 选档逻辑。
## Current Work
- 正在写 tiers 解析。
## Next Step
- 落 price_for()。
## Critical Context
- 用户要求先算准再扩展。"""


def _read_pair(call_id: str, path: str, text: str, *, offset: int = 1, limit: int = 40) -> list[Item]:
    return [
        Item(type="function_call", call_id=call_id, name="read",
             arguments={"path": path, "offset": offset, "limit": limit}),
        Item(type="function_call_output", call_id=call_id,
             content=[ContentPart(type="text", text=text)]),
    ]


def _todo_item(text: str) -> Item:
    return Item(
        type="function_call",
        call_id="todo1",
        name="todo_write",
        arguments={"todos": [{"id": "p1", "content": text, "status": "in_progress"}]},
    )


async def test_compaction_pins_edit_target_named_by_todo(tmp_path):
    """todo 里 in_progress 的文件，压缩后原文必须还在（I2）。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "继续实现分档价")]
        items.append(_todo_item("P1-1 在 src/portico/kernel/pricing.py 加 tiers"))
        items += _read_pair("c1", "src/portico/kernel/pricing.py", "pricing 的核心代码" * 12)
        items += [_msg("assistant", "噪音" * 300) for _ in range(10)]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted
        assert result.layers.get("pins", 0) >= 1
        texts = [item.text() for item in result.request.items]
        assert any("pricing 的核心代码" in text for text in texts), "钉住的原文被压掉了"
    finally:
        await harness.stop()


async def test_repeated_read_folds_to_reference(tmp_path):
    """同一文件同一区间读两遍且内容一致：第二遍折成引用行（L0）。"""
    harness, compactor = await _boot(tmp_path)
    try:
        items = [_msg("user", "看看 pricing")] + [
            _msg("assistant", "填充" * 220) for _ in range(8)
        ]
        items += _read_pair("c1", "src/portico/kernel/pricing.py", "同样的二十行" * 10, offset=10)
        items += _read_pair("c2", "src/portico/kernel/pricing.py", "同样的二十行" * 10, offset=10)
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.layers.get("dedup") == 1
        texts = [item.text() for item in result.request.items]
        assert any("same as #" in text for text in texts), "重复读没有被折叠成引用"
        assert any("同样的二十行" in text for text in texts), "至少保留一份原文"
    finally:
        await harness.stop()


async def test_checkpoint_carries_ledger_and_handles(tmp_path):
    """压缩产出的 checkpoint 里要有决策账本与冷素材句柄（I1/I3）。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        items = [_msg("user", "继续实现分档价")]
        items += _read_pair("cold", "src/cold.py", "冷文件内容" * 10, offset=1, limit=50)
        # 让它变冷：十几个工具步之后热度衰减到句柄线以下
        for index in range(12):
            items.append(Item(type="function_call", call_id=f"g{index}", name="grep",
                              arguments={"pattern": "x"}))
            items.append(Item(type="function_call_output", call_id=f"g{index}",
                              content=[ContentPart(type="text", text="命中")]))
        items.append(_todo_item("P1-1 在 src/portico/kernel/pricing.py 加 tiers"))
        items += _read_pair("hot", "src/portico/kernel/pricing.py", "热区原文" * 10)
        items += [_msg("assistant", "噪音" * 300) for _ in range(8)]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted
        assert result.layers.get("handles", 0) >= 1, "冷素材应当留下句柄"
        checkpoint = result.request.items[0].text()
        assert "<decision-ledger>" in checkpoint
        assert "## 任务" in checkpoint
        assert "已淘汰的素材" in checkpoint
        # 账本只有一条（I1），不会随压缩次数增加
        assert sum("<decision-ledger>" in item.text() for item in result.request.items) == 1
    finally:
        await harness.stop()


async def test_pruner_skips_hot_results(tmp_path):
    """热区的超长结果不参与头尾裁剪（L1）。"""
    harness, _compactor = await _boot(tmp_path)
    try:
        pruner = harness.kernel.capabilities.get("tool_result_pruner")
        assert pruner is not None
        items = [
            Item(type="function_call_output", call_id="c1",
                 content=[ContentPart(type="text", text="x" * 20000)])
        ]
        kept, records = pruner.prune(items, heat={0: 100.0}, hot_threshold=60)
        assert records == []
        assert len(kept[0].text()) == 20000

        trimmed, trimmed_records = pruner.prune(items, heat={0: 0.0}, hot_threshold=60)
        assert trimmed_records and len(trimmed[0].text()) < 20000
    finally:
        await harness.stop()


async def test_heat_disabled_falls_back_to_plain_compaction(tmp_path):
    """关掉热度时行为回到「纯近端窗口」，不钉住、不给句柄。"""
    harness, compactor = await _boot(tmp_path, heat={"enabled": False})
    try:
        items = [_msg("user", "继续实现")] + [
            _msg("assistant", "旧" * 400) for _ in range(20)
        ]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted
        assert result.layers.get("pins") == 0
        assert result.layers.get("handles") == 0
        assert result.layers.get("dedup") == 0
    finally:
        await harness.stop()


# ---------- 摘要请求复用热前缀（D10） ----------


def _fingerprint(item: Item) -> tuple:
    return (item.type, item.role, item.call_id, item.name, item.text())


async def test_summary_request_replays_hot_prefix(tmp_path):
    """默认把 system 头与工具声明逐字回放：摘要调用是会话真前缀，缓存只断在指令处。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        items = [_msg("user", "继续实现分档价")] + [
            _msg("assistant", "中间输出" * 60) for _ in range(20)
        ]
        req = make_request(
            items=items,
            model="small",
            system_blocks=[{"name": "agent:behavior", "text": "谨慎"}, {"name": "runtime:context", "text": "工作区"}],
            tools=[{"name": "bash"}, {"name": "read"}],
        )
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.summary_text
        summary_req = harness.fake_llm.requests[-1]
        # 工具声明与 system 头原样回放（不再换成摘要版）
        assert [tool.name for tool in summary_req.tools] == ["bash", "read"]
        assert [block.name for block in summary_req.system_blocks] == [
            "agent:behavior",
            "runtime:context",
        ]
        assert result.layers.get("summary_replay") is True
        assert result.layers.get("summary_items", 0) > 0
    finally:
        await harness.stop()


async def test_summary_prefix_is_contiguous_from_session_start(tmp_path):
    """送的是「从第 0 条到最后一个被裁条目」的连续切片，否则前缀缓存一条都不命中。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        items = [_msg("user", "继续实现分档价")]
        items += [_read_pair("c1", "src/hot.py", "热区原文" * 10)[0]]
        items += [_read_pair("c1", "src/hot.py", "热区原文" * 10)[1]]
        items += [_msg("assistant", "中间输出" * 60) for _ in range(16)]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=2000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.summary_text
        summary_req = harness.fake_llm.requests[-1]
        sent = summary_req.items[:-1]
        assert sent, "摘要请求至少要带回一段会话前缀"
        assert [_fingerprint(item) for item in sent] == [
            _fingerprint(item) for item in req.items[: len(sent)]
        ], "摘要请求的 items 必须是会话开头的连续切片"
        assert summary_req.items[-1].text().startswith("You are now acting as a compaction engine")
    finally:
        await harness.stop()


async def test_summary_replay_falls_back_to_cold_prefix_on_error(tmp_path):
    """带 tools 的摘要请求被上游拒绝时，退回冷前缀再试一次，不把整轮压缩拖死。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        original = harness.fake_llm.complete
        seen: list = []

        async def flaky(req):
            seen.append(req)
            if req.tools:
                raise RuntimeError("provider rejects tools for text-only calls")
            return await original(req)

        harness.fake_llm.complete = flaky  # type: ignore[method-assign]
        items = [_msg("user", "继续实现分档价")] + [
            _msg("assistant", "中间输出" * 60) for _ in range(20)
        ]
        req = make_request(items=items, model="small", tools=[{"name": "bash"}])
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.summary_text, "回退后应当仍然拿到摘要"
        assert len(seen) >= 2
        assert seen[0].tools, "第一次应当带热前缀"
        assert seen[-1].tools == [], "回退后应当走冷前缀（tools=[]）"
    finally:
        await harness.stop()


# ---------- 回归：压缩不能把任务目标弄丢（线上 sess_a5cb4b6ad9974fd9） ----------


def _checkpoint(text: str = "旧摘要内容" * 2000) -> Item:
    """模拟一份历史 checkpoint（带 vendor 标记，内容里有任务章节）。"""
    return Item(
        type="message",
        role="user",
        vendor={"portico.kind": CHECKPOINT_KIND},
        content=[
            ContentPart(
                type="text",
                text=(
                    f"{CHECKPOINT_PREAMBLE_PREFIX} condensing an earlier span.\n\n"
                    f"<compacted-summary>\n## Primary Request and Intent\n- 原始任务\n{text}\n"
                    "</compacted-summary>"
                ),
            )
        ],
    )


def _tool_output(call_id: str, chars: int = 2000) -> Item:
    return Item(
        type="function_call_output",
        call_id=call_id,
        content=[ContentPart(type="text", text="工具输出" * (chars // 4))],
    )


def test_truncate_never_touches_immutable_checkpoint():
    """checkpoint 是不可截断的：超额再大也不能把它切成残片。"""
    checkpoint = _checkpoint()
    items = [
        checkpoint,
        _msg("user", "原始任务：把断点表跨镜像的问题查清楚"),
        _tool_output("c1", 20000),
        _tool_output("c2", 20000),
    ]
    out, records = truncate_oversized_items(
        items, budget=800, keep_tail_items=2, immutable_indexes={0}
    )
    assert out[0].text() == checkpoint.text(), "checkpoint 必须逐字保留"
    assert all(record["index"] != 0 for record in records), "留痕里不能有 checkpoint"


def test_truncate_shrinks_tool_results_before_user_messages():
    """超额应先由工具结果承担，而不是直接砍用户指令。"""
    items = [
        _msg("user", "原始任务：把断点表跨镜像的问题查清楚"),
        _tool_output("c1", 20000),
    ]
    out, records = truncate_oversized_items(items, budget=1200, keep_tail_items=2)
    assert out[0].text() == "原始任务：把断点表跨镜像的问题查清楚"
    assert "[... tool result middle pruned ...]" in out[1].text()
    assert any(record["action"] == "truncate_tool_result" for record in records)


async def test_compaction_never_truncates_checkpoint_or_objective(tmp_path):
    """摘要失败 + 严重超预算时：旧 checkpoint 被替换，任务目标逐字保留。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = "收到"  # 结构无效：走账本兜底
        objective = "原始任务：把断点表跨镜像保留的问题查清楚，并给出修复方案"
        items = [_checkpoint(), _msg("user", objective)] + [
            _tool_output(f"c{index}") for index in range(24)
        ]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=10000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")

        assert result.compacted
        texts = [item.text() for item in result.request.items]
        assert objective in texts, "任务目标必须逐字保留"
        assert not any("（内容已被压缩截断）" in text for text in texts), (
            "任何条目都不该被截成残片"
        )
        checkpoints = [item for item in result.request.items if is_checkpoint_item(item)]
        assert len(checkpoints) == 1, "只允许一份 checkpoint"
        tagged = [item for item in result.request.items if item.vendor.get("portico.kind") == OBJECTIVE_KIND]
        assert len(tagged) == 1 and tagged[0].text() == objective
        assert str(result.layers.get("summary_error", "")).startswith("invalid-structure")
    finally:
        await harness.stop()


async def test_old_checkpoint_is_replaced_not_accumulated(tmp_path):
    """连续两次压缩：旧 checkpoint 被替换，不会两份叠着复读。"""
    harness, compactor = await _boot(tmp_path, summarize=False)
    try:
        items = [_msg("user", "原始任务：实现分档价")] + [
            _msg("assistant", "中间输出" * 80) for _ in range(45)
        ]
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=10000)
        )
        first = await compactor.compact(
            make_request(items=items, model="small"), deployment=deployment, trigger="pressure"
        )
        assert first.compacted
        second = await compactor.compact(
            make_request(items=first.request.items, model="small"),
            deployment=deployment,
            trigger="pressure",
        )
        if second.compacted:
            checkpoints = [item for item in second.request.items if is_checkpoint_item(item)]
            assert len(checkpoints) == 1
    finally:
        await harness.stop()


async def test_summary_with_truncated_primary_request_is_rejected(tmp_path):
    """Primary Request 被截断的摘要不能当 checkpoint（线上就是这么丢的）。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = (
            "## Primary Request and Intent\n- Defect (v…（内容已被压缩截断）\n"
            "## Current Work\n- 中间\n## Next Step\n- 下一步\n" + "补充" * 100
        )
        items = [_msg("user", "原始任务：查断点表")] + [
            _msg("assistant", "中间输出" * 80) for _ in range(20)
        ]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.layers.get("summary_error", "").startswith("invalid-structure")
        # 回退成账本后，任务原文仍然逐字在请求里
        assert any("原始任务：查断点表" in item.text() for item in result.request.items)
    finally:
        await harness.stop()


async def test_overlong_summary_is_clipped_at_section_boundary(tmp_path):
    """超长摘要按章节边界截断，Primary Request 必须完整保留。"""
    harness, compactor = await _boot(tmp_path, checkpoint_max_chars=600)
    try:
        harness.fake_llm.complete_text = (
            VALID_SUMMARY + "\n## Critical Context\n" + "细节" * 2000
        )
        items = [_msg("user", "原始任务：实现分档价")] + [
            _msg("assistant", "中间输出" * 80) for _ in range(20)
        ]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.summary_text
        assert "## Primary Request and Intent" in result.summary_text
        assert "实现分档价" in result.summary_text
        assert "其余章节因摘要长度上限被省略" in result.summary_text
        assert len(result.summary_text) <= 700
    finally:
        await harness.stop()


async def test_compaction_reaches_its_target_with_checkpoint_overhead(tmp_path):
    """固定开销算进预算：压完应当落在 target 以内，而不是恒高 4~7 个百分点。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        items = [_msg("user", "原始任务：实现分档价")] + [
            _msg("assistant", "中间输出" * 200) for _ in range(20)
        ]
        req = make_request(items=items, model="small")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=10000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.compacted
        assert result.layers.get("converged") is True
        assert result.estimated_tokens_after <= int(10000 * 0.6)
    finally:
        await harness.stop()


class _LedgerState:
    """最小 agent_state：只提供账本要读的三样东西。"""

    def __init__(self, objective, todos, decisions):
        self.objective = objective
        self.todos = todos
        self.decisions = decisions

    def get_goal(self, session_id):
        return type("G", (), {"objective": self.objective, "phase": "active"})()

    def list_todos(self, session_id):
        return [type("T", (), {"content": c, "status": s})() for c, s in self.todos]

    def list_decisions(self, session_id):
        return [type("D", (), {"content": c})() for c in self.decisions]


async def test_checkpoint_ledger_reads_durable_state(tmp_path):
    """账本从持久状态折叠：items 里没有 todo_write，也要有任务/计划/决策。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        harness.kernel.capabilities.provide(
            "agent_state",
            "test.state",
            _LedgerState(
                "把 P2 的价目表分档做完",
                [("加 tiers 选档", "in_progress"), ("补迁移", "pending")],
                ["tiers 按 input 长度选档，不用 min_input"],
            ),
            priority=10,
        )
        items = [_msg("user", "继续做分档价")]
        items += [_msg("assistant", "噪音" * 300) for _ in range(10)]
        items += _read_pair("hot", "src/portico/kernel/pricing.py", "热区原文" * 10)
        req = make_request(items=items, model="small", conversation_id="s1")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        checkpoint = result.request.items[0].text()
        assert "把 P2 的价目表分档做完" in checkpoint, "任务应当来自 goal objective"
        assert "## 已定决策" in checkpoint and "tiers 按 input 长度选档" in checkpoint
        assert "加 tiers 选档" in checkpoint, "计划应当来自持久 todo"
    finally:
        await harness.stop()


def _edit_pair(call_id: str, path: str) -> list[Item]:
    return [
        Item(type="function_call", call_id=call_id, name="edit",
             arguments={"path": path, "old_string": "x", "new_string": "y"}),
        Item(type="function_call_output", call_id=call_id,
             content=[ContentPart(type="text", text=f"编辑 {path}")]),
    ]


async def test_edit_dense_turn_raises_pin_budget(tmp_path):
    """编辑密集的一轮：钉住预算 25% → 40%，近端窗口相应收窄，总和不超 85%。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        items = [_msg("user", "把三处调用点都改掉")]
        for index in range(3):
            items += _edit_pair(f"e{index}", f"src/caller_{index}.py")
        items += [_msg("assistant", "噪音" * 300) for _ in range(10)]
        items += _read_pair("hot", "src/caller_0.py", "热区原文" * 10)
        req = make_request(items=items, model="small", conversation_id="s1")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.layers.get("edit_dense") is True
        assert result.layers.get("pin_ratio") == 0.40
        assert result.layers.get("budget_ratio") <= 0.45
    finally:
        await harness.stop()


async def test_read_only_turn_keeps_default_pin_budget(tmp_path):
    """只读的一轮：钉住预算保持默认 25%。"""
    harness, compactor = await _boot(tmp_path)
    try:
        harness.fake_llm.complete_text = VALID_SUMMARY
        items = [_msg("user", "先看看实现")]
        items += [_msg("assistant", "噪音" * 300) for _ in range(10)]
        items += _read_pair("hot", "src/portico/kernel/pricing.py", "热区原文" * 10)
        req = make_request(items=items, model="small", conversation_id="s1")
        deployment = Deployment(
            provider="fake", model="fake-small", caps=ModelCaps(context_window=1000)
        )
        result = await compactor.compact(req, deployment=deployment, trigger="pressure")
        assert result.layers.get("edit_dense") is False
        assert result.layers.get("pin_ratio") == 0.25
    finally:
        await harness.stop()
