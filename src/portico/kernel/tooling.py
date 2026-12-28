"""工具运行时契约：工具规格、调用、结果、审批与参数校验。

这一层只放**纯数据与纯函数**，不依赖任何插件，也不碰存储——插件与管线都按这里的
形状互相说话。真正的执行器、审批表与内置工具在 `plugins/tool_runtime/`。

对标 deepseek-harness 的 `packages/interaction` + `packages/guard`：工具调用不是
「转发给前端就完事」，而是要经过「判定 → 校验 → 执行 → 回填」四步，其中判定这一步
可能挂起等人工确认。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, Field

from .redaction import redact_secrets
from .types import ContentPart, Item

#: 工具运行时的能力名：管线靠它找到「谁来判定与执行」。
TOOL_RUNTIME_CAPABILITY = "tool_runtime"
#: 工具提供者的能力名：任何插件都能通过它把自己的一组工具交给运行时。
TOOL_PROVIDER_CAPABILITY = "tool_provider"
#: 技能目录的能力名：api.v1 与设置页靠它列技能、改启停；没装 skills 插件时为空。
SKILLS_CAPABILITY = "skills"

#: 审批决定。`always` = 批准这一次，并且本会话内同名工具不再问。
ApprovalDecision = Literal["approve", "deny", "always"]
#: 审批记录的状态。`expired` 不是时间过期：审批不设过期时间，
#: 它只表示「用户没管就发了新消息，这条悬空的调用被收口作废」。
ApprovalStatus = Literal["pending", "approved", "denied", "expired"]
#: 一次工具执行的结果状态。
ToolStatus = Literal["ok", "error", "invalid", "denied", "timeout"]
#: 待用户回答的问题的状态。`answered` = 用户给了答案（选项或自由文本）；
#: `denied` = 没有人能回答这条（子 Agent 没有人工入口）；`expired` = 悬空被收口。
HumanInputStatus = Literal["pending", "answered", "denied", "expired"]

#: 工具失败的结构化错误码（判据 11）。前半段与 DSH 的码表逐项对齐；后半段是
#: Portico 侧自己的扩展——DSH 把「参数不合 schema」「工具自己抛异常」放在工具实现
#: 内部消化，不作为 outcome 码，但 Portico 的运行时必须把这两类回灌给模型。
ToolErrorCode = Literal[
    # —— 与 DSH 对齐 ——
    "APPROVAL_REJECTED",
    "APPROVAL_CANCELLED",
    "APPROVAL_UNAVAILABLE",
    "ABORTED",
    "ABORTED_BEFORE_DISPATCH",
    "TOOL_TIMEOUT",
    "UNKNOWN_TOOL",
    "TOOL_CONTEXT_UNAVAILABLE",
    # —— Portico 扩展 ——
    "INVALID_ARGUMENTS",
    "TOOL_FAILED",
    "PERMISSION_DENIED",
    #: 提问（`ask_user`）没等到回答就被新消息顶掉：它与「审批取消」是两条通道，
    #: 混用会让界面上一条提问显示成审批被取消。
    "HUMAN_INPUT_CANCELLED",
]


class ToolFailure(BaseModel):
    """一次工具失败的结构化错误：`{ name, code, reason? }`（判据 11）。

    `name` 是工具名（同一个码在不同工具上含义不同），`reason` 是给人看的补充说明。
    落库与事件流都带这份结构，界面按 `code` 判别失败原因，不再解析错误文本。
    """

    name: str
    code: ToolErrorCode
    reason: str | None = None

#: 网关对一次调用采取的动作。
ToolAction = Literal["execute", "suspend", "passthrough"]


class ToolSpec(BaseModel):
    """一个已注册的工具。"""

    name: str
    description: str = ""
    #: 参数的 JSON Schema。
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})
    #: 调它之前要不要人工确认。
    requires_approval: bool = False
    #: 执行超时（秒）。
    timeout_s: float = 30.0
    #: 回灌给模型的输出最多多少字符，超了截断。
    max_output_chars: int = 20000
    #: 提供者插件 id（注册时由运行时填）。
    provider: str = ""
    vendor: dict[str, Any] = Field(default_factory=dict)


class ToolCall(BaseModel):
    """模型请求的一次工具调用。"""

    call_id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolOutcome(BaseModel):
    """一次工具执行的结果。`output` 是回灌给模型的文本。

    `meta` 是**给界面看的展示元数据**（path / diff / exit_code / duration_ms /
    sha256 …），不回灌给模型；它随结果条目落到 `messages.meta_json`，
    刷新后工具卡还能按它渲染。
    """

    call_id: str
    name: str
    status: ToolStatus = "ok"
    output: str = ""
    #: 失败时的结构化错误（`{ name, code, reason? }`）；成功时为 None。
    error: ToolFailure | None = None
    duration_ms: int = 0
    truncated: bool = False
    meta: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    """工具提供者的返回包装：`value` 回灌给模型，`meta` 只给界面。

    提供者也可以直接返回裸值（字符串 / dict），等价于没有 meta 的 ToolResult。
    """

    value: Any = None
    meta: dict[str, Any] = Field(default_factory=dict)


class ToolApproval(BaseModel):
    """一条审批记录：某个调用在等谁点头。"""

    call_id: str
    session_id: str
    request_id: str = ""
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    status: ApprovalStatus = "pending"
    decision: ApprovalDecision | None = None
    created_at: str = ""
    decided_at: str | None = None

    def is_pending(self) -> bool:
        return self.status == "pending"


class HumanInput(BaseModel):
    """一条待用户回答的问题：某个调用在等一个答案。

    与 `ToolApproval` 是两条独立通道——审批问的是「要不要执行」，这里问的是
    「你选哪个 / 你说什么」。`options` 是给用户点选的候选项；空表示只收自由文本。
    """

    input_id: str
    call_id: str
    session_id: str
    request_id: str = ""
    name: str
    question: str
    options: list[str] = Field(default_factory=list)
    status: HumanInputStatus = "pending"
    answer: str | None = None
    created_at: str = ""
    decided_at: str | None = None

    def is_pending(self) -> bool:
        return self.status == "pending"


class ToolDecision(BaseModel):
    """运行时对一次调用的判定。"""

    action: ToolAction
    reason: str = ""
    approval: ToolApproval | None = None
    #: 提问通道的记录：这次调用在等一个**答案**，不是在等「准不准执行」。
    #: 与审批分开，是因为两件事的语义不同——审批带粘性授权（始终允许），
    #: 提问是一次性输入，把两者塞进同一张表会让「常驻许可」和「这次就这么答」混淆。
    human_input: HumanInput | None = None


# ---------- 参数校验 ----------

#: 明确支持的 JSON Schema 关键字。其余关键字（`format`、`not`、`if/then/else`、
#: `multipleOf`、`uniqueItems`、`$ref` …）按 JSON Schema「未知关键字不生效」的语义
#: 忽略——工具真正的安全边界在提供者自己的实现里，这里只挡掉「模型把参数写坏了」。
_SUPPORTED_KEYWORDS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "const",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "pattern",
        "minItems",
        "maxItems",
        "anyOf",
        "oneOf",
        "allOf",
        "description",
        "title",
        "default",
        "examples",
    }
)

_TYPE_CHECKS: dict[str, Any] = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def _type_name(value: Any) -> str:
    for name, check in _TYPE_CHECKS.items():
        if check(value):
            return name
    return type(value).__name__


def _validate(schema: Any, value: Any, path: str, errors: list[str]) -> None:
    if not isinstance(schema, dict):
        return
    expected = schema.get("type")
    if isinstance(expected, str) and expected in _TYPE_CHECKS:
        if not _TYPE_CHECKS[expected](value):
            errors.append(f"{path} 应为 {expected}，实际是 {_type_name(value)}")
            return
    elif isinstance(expected, list):
        if not any(_TYPE_CHECKS.get(t, lambda _v: False)(value) for t in expected):
            errors.append(f"{path} 应为 {'/'.join(map(str, expected))}，实际是 {_type_name(value)}")
            return

    if "const" in schema and value != schema["const"]:
        errors.append(f"{path} 必须等于 {schema['const']!r}")
    if "enum" in schema and isinstance(schema["enum"], list) and value not in schema["enum"]:
        errors.append(f"{path} 必须是 {schema['enum']!r} 之一")

    if isinstance(value, str):
        _validate_string(schema, value, path, errors)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        _validate_number(schema, value, path, errors)
    if isinstance(value, list):
        _validate_array(schema, value, path, errors)
    if isinstance(value, dict):
        _validate_object(schema, value, path, errors)

    for key in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(key)
        if not isinstance(branches, list) or not branches:
            continue
        branch_errors: list[list[str]] = []
        for branch in branches:
            sub: list[str] = []
            _validate(branch, value, path, sub)
            branch_errors.append(sub)
        passed = sum(1 for errs in branch_errors if not errs)
        if key == "allOf":
            for errs in branch_errors:
                errors.extend(errs)
        elif key == "anyOf" and passed == 0:
            errors.append(f"{path} 不满足 anyOf 中的任何一个分支")
        elif key == "oneOf" and passed != 1:
            errors.append(f"{path} 必须恰好满足 oneOf 中的一个分支（满足 {passed} 个）")


def _validate_string(schema: dict[str, Any], value: str, path: str, errors: list[str]) -> None:
    min_length, max_length = schema.get("minLength"), schema.get("maxLength")
    if isinstance(min_length, int) and len(value) < min_length:
        errors.append(f"{path} 至少 {min_length} 个字符")
    if isinstance(max_length, int) and len(value) > max_length:
        errors.append(f"{path} 最多 {max_length} 个字符")
    pattern = schema.get("pattern")
    if isinstance(pattern, str):
        try:
            if re.search(pattern, value) is None:
                errors.append(f"{path} 不匹配 {pattern!r}")
        except re.error:
            errors.append(f"{path} 的 pattern 不是合法正则：{pattern!r}")


def _validate_number(schema: dict[str, Any], value: Any, path: str, errors: list[str]) -> None:
    bounds = (
        ("minimum", ">="),
        ("maximum", "<="),
        ("exclusiveMinimum", ">"),
        ("exclusiveMaximum", "<"),
    )
    for key, op in bounds:
        bound = schema.get(key)
        if not isinstance(bound, (int, float)) or isinstance(bound, bool):
            continue
        ok = {
            ">=": value >= bound,
            "<=": value <= bound,
            ">": value > bound,
            "<": value < bound,
        }[op]
        if not ok:
            errors.append(f"{path} 必须 {op} {bound}")


def _validate_array(schema: dict[str, Any], value: list[Any], path: str, errors: list[str]) -> None:
    min_items, max_items = schema.get("minItems"), schema.get("maxItems")
    if isinstance(min_items, int) and len(value) < min_items:
        errors.append(f"{path} 至少 {min_items} 项")
    if isinstance(max_items, int) and len(value) > max_items:
        errors.append(f"{path} 最多 {max_items} 项")
    item_schema = schema.get("items")
    if isinstance(item_schema, dict):
        for index, item in enumerate(value):
            _validate(item_schema, item, f"{path}[{index}]", errors)


def _validate_object(
    schema: dict[str, Any], value: dict[str, Any], path: str, errors: list[str]
) -> None:
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    for name in required:
        if isinstance(name, str) and name not in value:
            errors.append(f"{path}.{name} 是必填项" if path else f"{name} 是必填项")
    additional = schema.get("additionalProperties", True)
    for name, item in value.items():
        child = f"{path}.{name}" if path else str(name)
        if name in properties:
            _validate(properties[name], item, child, errors)
        elif additional is False:
            errors.append(f"{child} 不是允许的参数")
        elif isinstance(additional, dict):
            _validate(additional, item, child, errors)


def validate_arguments(schema: dict[str, Any] | None, arguments: Any) -> list[str]:
    """按 JSON Schema 子集校验参数，返回人类可读的错误列表（空 = 通过）。

    支持：type / properties / required / additionalProperties / items / enum / const /
    数值与长度边界 / pattern / minItems / maxItems / allOf / anyOf / oneOf。
    不支持的关键字按「未知关键字不生效」忽略，见 `_SUPPORTED_KEYWORDS`。
    """
    if not isinstance(schema, dict) or not schema:
        return []
    if not isinstance(arguments, dict):
        return [f"参数必须是对象，实际是 {_type_name(arguments)}"]
    errors: list[str] = []
    _validate(schema, arguments, "", errors)
    return errors


def unsupported_keywords(schema: dict[str, Any] | None) -> list[str]:
    """schema（含嵌套）里出现了但校验器不认的关键字（只用于自检与测试）。"""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("properties", "patternProperties") and isinstance(value, dict):
                    for sub in value.values():
                        walk(sub)
                    continue
                if key not in _SUPPORTED_KEYWORDS:
                    found.add(key)
                walk(value)
        elif isinstance(node, list):
            for sub in node:
                walk(sub)

    walk(schema)
    return sorted(found)


# ---------- 输出与回填 ----------


def render_output(value: Any, *, max_chars: int = 20000) -> tuple[str, bool]:
    """把工具返回值变成回灌给模型的文本；超长截断并标记。"""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    head = text[:max_chars]
    return f"{head}\n…[输出已截断，共 {len(text)} 字符]", True


def tool_result_item(outcome: ToolOutcome) -> Item:
    """结果 → 回灌给模型的条目（`function_call_output`）。

    `meta` 只进条目的 `vendor`（给界面与事件流），不进正文——模型不需要 diff。
    """
    vendor: dict[str, Any] = {"status": outcome.status}
    if outcome.error is not None:
        vendor["error"] = outcome.error.model_dump(exclude_none=True)
    if outcome.meta:
        vendor["meta"] = outcome.meta
    # 工具输出是凭据进上下文的头号入口（线上：`cat deploy/.env`、`docker inspect`）。
    # 在变成条目的这一刻就把值遮掉——界面、模型、压缩摘要看到的是同一份脱敏文本。
    output, redacted = redact_secrets(outcome.output)
    if redacted:
        vendor["redacted"] = redacted
    return Item(
        type="function_call_output",
        call_id=outcome.call_id,
        name=outcome.name,
        content=[ContentPart(type="text", text=output)],
        vendor=vendor,
    )


def denied_item(
    call: ToolCall, reason: str, *, code: ToolErrorCode = "APPROVAL_REJECTED"
) -> Item:
    """调用被拒绝时回填的条目：模型要知道「没执行」，否则会一直重试。"""
    return tool_result_item(
        ToolOutcome(
            call_id=call.call_id,
            name=call.name,
            status="denied",
            output=reason,
            error=ToolFailure(name=call.name, code=code, reason=reason),
        )
    )


def pending_calls(items: list[Item]) -> list[ToolCall]:
    """items 里还没拿到结果的工具调用。

    配对不变式：每个 `function_call` 后面必须跟同 `call_id` 的 `function_call_output`。
    这里只认「还没配对」的那些——恢复挂起的回合、以及把悬空调用收口时都用它。
    先扫一遍结果再看调用：结果总是排在调用后面，边走边记会把已配对的也当成待处理。
    """
    answered = {
        item.call_id for item in items if item.type == "function_call_output" and item.call_id
    }
    return [
        ToolCall(call_id=item.call_id, name=item.name or "", arguments=item.arguments or {})
        for item in items
        if item.type == "function_call" and item.call_id and item.call_id not in answered
    ]


def close_dangling_calls(
    items: list[Item],
    *,
    reason: str,
    code: ToolErrorCode = "ABORTED_BEFORE_DISPATCH",
    outcome_for: Callable[[ToolCall], tuple[str, ToolErrorCode]] | None = None,
) -> tuple[list[Item], list[ToolCall]]:
    """给没拿到结果的调用补上「已取消」的结果，返回（新条目列表，被收口的调用）。

    模型侧不接受「有 tool_calls 却没有 tool 结果」的历史——厂商会直接 400。
    用户没管审批就发了新消息时，必须先把悬空的调用收口，否则整段历史作废。
    默认码是 `ABORTED_BEFORE_DISPATCH`：这些调用一次都没派发出去。

    `outcome_for` 按调用给出 `(说明, 错误码)`：审批与提问是两条通道，收口时不能
    共用一条「审批取消」。不传时全部用 `reason` + `code`。
    """
    dangling = pending_calls(items)
    if not dangling:
        return list(items), []
    out = list(items)
    for call in dangling:
        text, call_code = outcome_for(call) if outcome_for is not None else (reason, code)
        out.append(denied_item(call, text, code=call_code))
    return out, dangling


__all__ = [
    "SKILLS_CAPABILITY",
    "TOOL_PROVIDER_CAPABILITY",
    "TOOL_RUNTIME_CAPABILITY",
    "ApprovalDecision",
    "ApprovalStatus",
    "HumanInput",
    "HumanInputStatus",
    "ToolAction",
    "ToolApproval",
    "ToolCall",
    "ToolDecision",
    "ToolErrorCode",
    "ToolFailure",
    "ToolOutcome",
    "ToolResult",
    "ToolSpec",
    "ToolStatus",
    "close_dangling_calls",
    "denied_item",
    "pending_calls",
    "render_output",
    "tool_result_item",
    "unsupported_keywords",
    "validate_arguments",
]
