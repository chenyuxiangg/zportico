"""契约测试：识别「模型把工具调用写成了文本标记」。

线上真实案例：收件箱派发的一轮没带工具定义，DeepSeek 在正文里吐了一整段
`<｜｜DSML｜｜ calls>`，内核当成正常正文收下、这一轮还报了 completed。
"""

from __future__ import annotations

from portico.kernel.tool_markup import find_tool_markup


def test_dsml_fullwidth_marker_is_detected():
    text = (
        "<｜｜DSML｜｜ calls>\n"
        '<｜｜DSML｜｜ invoke name="bash">\n'
        '<｜｜DSML｜｜ parameter name="command" string="true">ls</｜｜DSML｜｜ parameter>\n'
        "</｜｜DSML｜｜ invoke>\n"
        "</｜｜DSML｜｜ calls>"
    )
    assert find_tool_markup(text) == "dsml-fullwidth"


def test_dsml_halfwidth_and_legacy_markers_are_detected():
    assert find_tool_markup("<|DSML|> calls") == "dsml-halfwidth"
    assert find_tool_markup("<｜tool▁calls▁begin｜>") == "deepseek-tool-calls"


def test_tool_call_tag_counts_only_with_a_json_payload():
    assert find_tool_markup('<tool_call>{"name": "bash"}</tool_call>') == "tool_call-json"
    # 正文里只是提到这个标签：不是缺陷，不能误判成失败
    assert find_tool_markup("有些模型会输出 <tool_call> 这样的标签") is None


def test_plain_text_and_empty_are_clean():
    assert find_tool_markup("") is None
    assert find_tool_markup("正常回答，这一轮没有工具调用。") is None
