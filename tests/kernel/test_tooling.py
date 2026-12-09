"""契约测试：工具运行时的纯数据与纯函数（`portico.kernel.tooling`）。

这里不碰插件、不碰存储——只钉住「判定 → 校验 → 回填」里不依赖外部世界的部分：
参数校验的边界、输出截断、工具调用与结果的配对不变式。
"""

from __future__ import annotations

import pytest

from portico.kernel.tooling import (
    ToolCall,
    ToolOutcome,
    close_dangling_calls,
    denied_item,
    pending_calls,
    render_output,
    tool_result_item,
    unsupported_keywords,
    validate_arguments,
)
from portico.kernel.types import ContentPart, Item


def _call(call_id: str, name: str = "echo", **arguments) -> Item:
    return Item(type="function_call", call_id=call_id, name=name, arguments=arguments)


def _output(call_id: str, text: str = "ok") -> Item:
    return Item(type="function_call_output", call_id=call_id, content=[ContentPart(type="text", text=text)])


# ---------- 参数校验 ----------


def test_empty_schema_accepts_anything():
    assert validate_arguments(None, {"a": 1}) == []
    assert validate_arguments({}, {"a": 1}) == []


def test_non_object_arguments_rejected():
    errors = validate_arguments({"type": "object"}, ["nope"])
    assert errors and "必须是对象" in errors[0]


def test_required_and_additional_properties():
    schema = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    }
    assert validate_arguments(schema, {"text": "hi"}) == []
    missing = validate_arguments(schema, {})
    assert missing == ["text 是必填项"]
    extra = validate_arguments(schema, {"text": "hi", "nope": 1})
    assert extra == ["nope 不是允许的参数"]


def test_type_mismatch_names_the_actual_type():
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    errors = validate_arguments(schema, {"n": "1"})
    assert errors == ["n 应为 integer，实际是 string"]
    # bool 不是 integer：模型常把 true 当 1 传进来，必须挡住
    assert validate_arguments(schema, {"n": True})


def test_enum_const_and_bounds():
    schema = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["a", "b"]},
            "fixed": {"const": 7},
            "ratio": {"type": "number", "minimum": 0, "exclusiveMaximum": 1},
            "name": {"type": "string", "minLength": 2, "maxLength": 4, "pattern": "^[a-z]+$"},
        },
    }
    assert validate_arguments(schema, {"mode": "a", "fixed": 7, "ratio": 0.5, "name": "abc"}) == []
    assert validate_arguments(schema, {"mode": "c"}) == ["mode 必须是 ['a', 'b'] 之一"]
    assert validate_arguments(schema, {"fixed": 8}) == ["fixed 必须等于 7"]
    assert validate_arguments(schema, {"ratio": 1}) == ["ratio 必须 < 1"]
    assert validate_arguments(schema, {"name": "AB"}) == ["name 不匹配 '^[a-z]+$'"]
    assert validate_arguments(schema, {"name": "a"}) == ["name 至少 2 个字符"]


def test_nested_objects_and_arrays_report_paths():
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            }
        },
    }
    assert validate_arguments(schema, {"items": [{"path": "a"}]}) == []
    errors = validate_arguments(schema, {"items": [{}]})
    assert errors == ["items[0].path 是必填项"]
    assert validate_arguments(schema, {"items": []}) == ["items 至少 1 项"]


def test_combinators():
    def field(inner: dict) -> dict:
        return {"type": "object", "properties": {"v": inner}}

    any_of = field({"anyOf": [{"type": "string"}, {"type": "integer"}]})
    assert validate_arguments(any_of, {"v": "x"}) == []
    assert validate_arguments(any_of, {"v": 3}) == []
    assert validate_arguments(any_of, {"v": []}) == ["v 不满足 anyOf 中的任何一个分支"]

    one_of = field({"oneOf": [{"type": "number", "maximum": 5}, {"type": "number", "minimum": 3}]})
    assert validate_arguments(one_of, {"v": 1}) == []
    assert validate_arguments(one_of, {"v": 9}) == []
    assert validate_arguments(one_of, {"v": 4})  # 两个分支都满足 → 违规

    all_of = field({"allOf": [{"type": "string"}, {"minLength": 3}]})
    assert validate_arguments(all_of, {"v": "abcd"}) == []
    assert validate_arguments(all_of, {"v": "ab"}) == ["v 至少 3 个字符"]


def test_unknown_keywords_are_ignored_not_rejected():
    """不支持的关键字按「未知关键字不生效」忽略——否则真实世界的 schema 全部用不了。"""
    schema = {"type": "object", "properties": {"x": {"type": "string", "format": "email", "$ref": "#/defs/x"}}}
    assert validate_arguments(schema, {"x": "not-an-email"}) == []
    assert unsupported_keywords(schema) == ["$ref", "format"]


def test_bad_pattern_is_reported_not_raised():
    schema = {"type": "object", "properties": {"x": {"type": "string", "pattern": "["}}}
    errors = validate_arguments(schema, {"x": "y"})
    assert errors and "不是合法正则" in errors[0]


# ---------- 输出与回填 ----------


def test_render_output_keeps_strings_and_serializes_objects():
    assert render_output("hi") == ("hi", False)
    assert render_output({"a": 1}) == ('{"a": 1}', False)


def test_render_output_truncates_and_marks():
    text, truncated = render_output("x" * 50, max_chars=10)
    assert truncated is True
    assert text.startswith("x" * 10)
    assert "共 50 字符" in text


def test_tool_result_item_pairs_by_call_id():
    item = tool_result_item(ToolOutcome(call_id="c1", name="echo", output="hi"))
    assert item.type == "function_call_output"
    assert item.call_id == "c1"
    assert item.text() == "hi"
    assert item.vendor["status"] == "ok"


def test_denied_item_carries_the_reason():
    item = denied_item(ToolCall(call_id="c1", name="read_text_file"), "用户拒绝")
    assert item.vendor["status"] == "denied"
    assert item.text() == "用户拒绝"


# ---------- 配对不变式 ----------


def test_pending_calls_only_returns_unanswered():
    items = [_call("c1"), _output("c1"), _call("c2", name="now")]
    calls = pending_calls(items)
    assert [c.call_id for c in calls] == ["c2"]
    assert calls[0].name == "now"


def test_pending_calls_ignores_calls_without_id():
    """没有 call_id 的调用无法配对，不算待处理。"""
    assert pending_calls([Item(type="function_call", name="echo")]) == []


def test_close_dangling_calls_appends_denied_outputs():
    items = [_call("c1"), _output("c1"), _call("c2")]
    closed, dangling = close_dangling_calls(items, reason="已取消")
    assert [c.call_id for c in dangling] == ["c2"]
    assert [i.type for i in closed] == ["function_call", "function_call_output", "function_call", "function_call_output"]
    assert pending_calls(closed) == []
    # 原列表不动
    assert len(items) == 3


def test_close_dangling_calls_is_a_noop_when_paired():
    items = [_call("c1"), _output("c1")]
    closed, dangling = close_dangling_calls(items, reason="已取消")
    assert closed == items
    assert dangling == []


@pytest.mark.parametrize(
    "value",
    [1, 1.5, True, None, {"a": [1, 2]}, "text"],
)
def test_validate_arguments_never_raises(value):
    """校验器对任何输入都只返回错误列表，不抛异常——工具坏了不能打断整轮对话。"""
    assert isinstance(validate_arguments({"type": "object", "properties": {"x": {"type": "string"}}}, value), list)
