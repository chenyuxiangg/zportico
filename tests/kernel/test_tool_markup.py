"""契约测试：识别、清洗并（尽量）还原「模型把工具调用写成了文本标记」。

线上真实案例有两个：
- 收件箱派发的一轮没带工具定义，DeepSeek 在正文里吐了一整段
  `<｜｜DSML｜｜ calls>`，内核当成正常正文收下、这一轮还报了 completed；
- 同一只模型在超长回合尾部只吐闭标签（`</｜｜DSML｜｜ parameter>`），旧正则
  只认开标签于是漏判成 completed，残片留在上下文里，下一轮模型照着写整段
  标记，整轮被 ToolCallMarkup 判死（sess_2029c86c820842b0，22:38 → 22:49）。

本文件守三条：命中判据（开/闭标签都要认）、清洗（坏范例不进历史）、解析
（完整块复原成调用，判据不满足就不猜）。
"""

from __future__ import annotations

from portico.kernel.tool_markup import (
    REDACTED,
    ParsedCall,
    find_tool_markup,
    parse_dsml_calls,
    redact_tool_markup,
    strip_markup_placeholder,
    strip_markup_residue,
)
from portico.kernel.types import ToolDef

#: 线上原文（sess_2029c86c820842b0 seq 893，2026-12-28 22:38）：只有闭标签。
CLOSING_ONLY = (
    "这两处都需要修正：</｜｜DSML｜｜ parameter>\n"
    "</｜｜DSML｜｜ invoke>\n"
    "</｜｜DSML｜｜ calls>"
)

#: 线上原文（同会话 seq 930，22:49）：完整块，全角引号、parameter 无 string 属性。
FULL_BLOCK = (
    "提交内容已经干净：共 6 个文件，没有 `.commit-msg.txt`。现在清理临时文件并复核：\n"
    "\n"
    "<｜｜DSML｜｜tool_calls>\n"
    "<｜｜DSML｜｜invoke name=“bash”>\n"
    "<｜｜DSML｜｜parameter name=“command”>rm -f .msg.txt; git status --short</｜｜DSML｜｜parameter>\n"
    "</｜｜DSML｜｜invoke>\n"
    "</｜｜DSML｜｜tool_calls>"
)


def _bash_tool() -> ToolDef:
    return ToolDef(
        name="bash",
        parameters={
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    )


def test_dsml_fullwidth_marker_is_detected():
    text = (
        "<｜｜DSML｜｜ calls>\n"
        '<｜｜DSML｜｜ invoke name="bash">\n'
        '<｜｜DSML｜｜ parameter name="command" string="true">ls</｜｜DSML｜｜ parameter>\n'
        "</｜｜DSML｜｜ invoke>\n"
        "</｜｜DSML｜｜ calls>"
    )
    assert find_tool_markup(text) == "dsml-fullwidth"


def test_closing_tag_only_fragment_is_detected():
    """只有闭标签的半截输出也要命中：线上就是它漏判成 completed。"""
    assert find_tool_markup(CLOSING_ONLY) == "dsml-fullwidth"


def test_dsml_halfwidth_and_legacy_markers_are_detected():
    assert find_tool_markup("<|DSML|> calls") == "dsml-halfwidth"
    assert find_tool_markup("</|DSML|> calls") == "dsml-halfwidth"
    assert find_tool_markup("<｜tool▁calls▁begin｜>") == "deepseek-tool-calls"
    assert find_tool_markup("</｜tool▁calls▁end｜>") == "deepseek-tool-calls"


def test_tool_call_tag_counts_only_with_a_json_payload():
    assert find_tool_markup('<tool_call>{"name": "bash"}</tool_call>') == "tool_call-json"
    # 正文里只是提到这个标签：不是缺陷，不能误判成失败
    assert find_tool_markup("有些模型会输出 <tool_call> 这样的标签") is None


def test_plain_text_and_empty_are_clean():
    assert find_tool_markup("") is None
    assert find_tool_markup("正常回答，这一轮没有工具调用。") is None
    assert find_tool_markup("文档里提到 DSML 这种标记格式。") is None


# ---------------------------------------------------------------------------
# 清洗：标记不许进下一轮上下文
# ---------------------------------------------------------------------------


def test_redaction_drops_full_block_including_arguments():
    cleaned = redact_tool_markup(FULL_BLOCK)
    assert find_tool_markup(cleaned) is None
    assert "清理临时文件并复核" in cleaned
    # 参数正文（真正的命令）也不能留在上下文里
    assert "rm -f" not in cleaned
    assert "git status" not in cleaned
    assert "已丢弃" in cleaned


def test_redaction_keeps_prose_for_closing_only_fragment():
    cleaned = redact_tool_markup(CLOSING_ONLY)
    assert find_tool_markup(cleaned) is None
    assert cleaned.startswith("这两处都需要修正")
    assert "已丢弃" in cleaned


def test_redaction_drops_unterminated_block_and_its_payload():
    """只有开标签（流被截断）：后面的载荷整段丢掉。"""
    text = "接着做：\n<｜｜DSML｜｜tool_calls>\n<｜｜DSML｜｜invoke name=“bash”>\nrm -rf build"
    cleaned = redact_tool_markup(text)
    assert find_tool_markup(cleaned) is None
    assert "rm -rf" not in cleaned
    assert "接着做" in cleaned


def test_redaction_leaves_normal_text_untouched():
    text = "文档里提到 DSML 这种标记格式，但没有尖括号包起来的调用。"
    assert redact_tool_markup(text) == text


# ---------------------------------------------------------------------------
# 清洗裸闭合标签残片：厂商把 DSML 块转成结构化调用后留在正文里的尾巴
# ---------------------------------------------------------------------------

#: 线上原文（sess_af504f650fd04a21，2026-12-30 17:46–17:51）：一轮 14 条残片里
#: 12 条是这种裸 `</parameter>`，没有 DSML 字样，旧判据认不出来，原样进历史。
_RESIDUE = "这些常量来自 softtimer 和 task 的头文件，因此需要补齐 include 目录：</parameter>"


def test_bare_closing_tag_residue_is_stripped_and_sentence_kept():
    cleaned = strip_markup_residue(_RESIDUE)
    assert "</parameter>" not in cleaned
    # 正文与「以冒号结尾」的真实结尾都要留着：后面的悬空计划判据靠它
    assert cleaned.endswith("include 目录：")


def test_residue_strips_every_trailing_tag():
    cleaned = strip_markup_residue("先验证：</parameter></invoke></tool_calls>")
    assert cleaned == "先验证："


def test_residue_leaves_midtext_and_fenced_tags_alone():
    """正文中间 / 代码围栏里的闭合标签可能是在讲标记，不能动。"""
    midtext = "写 `</parameter>` 会结束参数；这一条还没写完。"
    assert strip_markup_residue(midtext) == midtext
    fenced = "示例：\n\n```\n先验证：</parameter>\n```"
    assert strip_markup_residue(fenced) == fenced


def test_residue_leaves_plain_text_untouched():
    assert strip_markup_residue("正常结论：做完了。") == "正常结论：做完了。"
    assert strip_markup_residue("") == ""


def test_redaction_of_residue_only_text_adds_no_placeholder():
    """残片不是「整轮作废」的标记：只剥尾巴，不补「已丢弃」的占位。"""
    cleaned = redact_tool_markup(_RESIDUE)
    assert "</parameter>" not in cleaned
    assert "已丢弃" not in cleaned


# ---------------------------------------------------------------------------
# 解析：完整块复原成真正的调用；判据不满足就不猜
# ---------------------------------------------------------------------------


def test_parse_recovers_complete_block_with_fullwidth_quotes():
    """线上原文（全角引号、command 无 string 属性）必须能原样复原。"""
    parsed = parse_dsml_calls(FULL_BLOCK, [_bash_tool()])
    assert parsed == [
        ParsedCall(name="bash", arguments={"command": "rm -f .msg.txt; git status --short"})
    ]


def test_parse_honours_string_attribute():
    text = (
        '<｜｜DSML｜｜tool_calls><｜｜DSML｜｜invoke name="bash">'
        '<｜｜DSML｜｜parameter name="command" string="true">123</｜｜DSML｜｜parameter>'
        "</｜｜DSML｜｜invoke></｜｜DSML｜｜tool_calls>"
    )
    parsed = parse_dsml_calls(text, [_bash_tool()])
    assert parsed is not None and parsed[0].arguments == {"command": "123"}


def test_parse_decodes_json_object_parameter():
    tool = ToolDef(
        name="edit",
        parameters={
            "type": "object",
            "properties": {"patch": {"type": "object"}},
            "required": ["patch"],
        },
    )
    text = (
        '<｜｜DSML｜｜tool_calls><｜｜DSML｜｜invoke name="edit">'
        '<｜｜DSML｜｜parameter name="patch">{"a": 1}</｜｜DSML｜｜parameter>'
        "</｜｜DSML｜｜invoke></｜｜DSML｜｜tool_calls>"
    )
    parsed = parse_dsml_calls(text, [tool])
    assert parsed is not None and parsed[0].arguments == {"patch": {"a": 1}}


def test_parse_refuses_closing_only_fragment():
    """半截块复原不出名字与参数：交给重试，不猜。"""
    assert parse_dsml_calls(CLOSING_ONLY, [_bash_tool()]) is None


def test_parse_refuses_documentation_examples():
    """在讲标记（围栏 / 元语言 / 块后还有正文）时不能当调用执行。"""
    fenced = "文档里的示例：\n\n```\n" + FULL_BLOCK[FULL_BLOCK.index("<｜｜DSML") :] + "\n```"
    assert parse_dsml_calls(fenced, [_bash_tool()]) is None
    trailed = FULL_BLOCK + "\n以上是它写出来的样子。"
    assert parse_dsml_calls(trailed, [_bash_tool()]) is None


def test_parse_refuses_ambiguous_or_unregistered_calls():
    tools = [_bash_tool()]
    two_invokes = (
        "<｜｜DSML｜｜tool_calls>"
        '<｜｜DSML｜｜invoke name="bash"><｜｜DSML｜｜parameter name="command">ls</｜｜DSML｜｜parameter></｜｜DSML｜｜invoke>'
        '<｜｜DSML｜｜invoke name="bash"><｜｜DSML｜｜parameter name="command">pwd</｜｜DSML｜｜parameter></｜｜DSML｜｜invoke>'
        "</｜｜DSML｜｜tool_calls>"
    )
    assert parse_dsml_calls(two_invokes, tools) is None
    unknown_tool = FULL_BLOCK.replace("name=“bash”", "name=“lsp”")
    assert parse_dsml_calls(unknown_tool, tools) is None
    unknown_param = FULL_BLOCK.replace("name=“command”", "name=“cmd”")
    assert parse_dsml_calls(unknown_param, tools) is None


def test_parse_refuses_stray_markup_inside_block():
    """块里除了已识别的标签还有别的东西：可能是伪造/截断，不能执行。"""
    text = FULL_BLOCK.replace("</｜｜DSML｜｜invoke>", "多余的话</｜｜DSML｜｜invoke>")
    assert parse_dsml_calls(text, [_bash_tool()]) is None


def test_residue_before_placeholder_in_markup_round_is_removed():
    """标记轮里裸标签顶在占位/闭标签前面：一并删掉，历史里不留 `</parameter>`。"""
    raw = "这些常量来自头文件，因此需要补齐 include 目录：</parameter>\n\n</｜｜DSML｜｜ calls>"
    cleaned = redact_tool_markup(raw)
    assert "</parameter>" not in cleaned
    assert find_tool_markup(cleaned) is None
    assert "已丢弃" in cleaned


def test_old_redacted_entry_is_cleaned_again():
    """旧版清洗的产物（裸标签还在、占位已加）：重跑清洗要能补上。"""
    old = "…这是错误底座对外可用的关键：</parameter>\n\n" + REDACTED
    cleaned = redact_tool_markup(old)
    assert "</parameter>" not in cleaned
    assert "已丢弃" in cleaned


def test_silent_redaction_drops_block_without_placeholder():
    """调用已经由结构化通道执行过：只删标记，不插「已丢弃」（避免被照抄）。"""
    cleaned = redact_tool_markup(FULL_BLOCK, note=None)
    assert find_tool_markup(cleaned) is None
    assert "已丢弃" not in cleaned
    assert "清理临时文件并复核" in cleaned


def test_copied_placeholder_is_removed():
    text = "先确认：［工具调用标记已丢弃：模型把调用写成了文本，本段未执行］ 继续。"
    cleaned = strip_markup_placeholder(text)
    assert "已丢弃" not in cleaned
    assert cleaned.startswith("先确认：") and cleaned.endswith("继续。")
    # 没有占位的正常正文一个字不动
    plain = "正常结论：做完了。"
    assert strip_markup_placeholder(plain) == plain
