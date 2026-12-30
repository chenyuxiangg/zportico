"""识别、清洗并尽量还原「模型把工具调用写成了文本标记」。

DSH 靠 host 按步骤捕获工具集、并在 header 里记录活跃工具来避免这种退化；
Portico 侧仍然可能遇到——线上真实案例有两类：

- 收件箱派发的一轮没带工具定义，DeepSeek 在正文里吐了一整段
  `<｜｜DSML｜｜ calls>`；
- 更隐蔽的一类：只吐了闭标签（`</｜｜DSML｜｜ parameter>`）就被当成正常
  回答收下，残片留在上下文里，下一轮模型照着写，整轮作废
  （sess_2029c86c820842b0，2026-12-28 22:38 → 22:49）。

三条职责，逐级降低要求：
- `find_tool_markup`：命中返回标记名（判据用，开/闭标签都算）；
- `parse_dsml_calls`：完整的块能解析就还原成真正的工具调用（零成本、确定性）；
- `redact_tool_markup`：把标记换成占位（清洗用）——**坏范例不许进历史**。

解析刻意保守：判据（配平、单一 invoke、工具名在白名单、参数在 schema 里、
块内除了已识别的标签只剩空白、块后面没有正文、不在代码围栏里、引子里没有
元语言）任意一条不满足就返回 None，由调用方退回「清洗 + 重试」。
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .types import ToolDef

#: 引号：半角单双 + 全角单双（线上真实输出用的是全角 `“bash”`，且开闭不成对）。
_QUOTE = r"[\"'“”]"

#: 命中即判「这一轮不是正常回答」。开标签与闭标签都要认：只认 `<｜｜DSML`
#: 会把「只有闭标签」的半截输出漏成 completed（线上漏判案例）。
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("dsml-fullwidth", re.compile(r"</?｜\s*｜\s*DSML\s*｜\s*｜")),
    ("dsml-halfwidth", re.compile(r"</?\|DSML\|>")),
    ("deepseek-tool-calls", re.compile(r"</?｜tool▁calls▁(?:begin|end)｜>")),
    ("tool_call-json", re.compile(r"<tool_call>\s*\{", re.IGNORECASE)),
)

#: 整块（开标签 … 闭标签）：清洗时连参数正文一起换掉，别把命令留在上下文里。
_BLOCK = re.compile(
    r"<｜\s*｜\s*DSML\s*｜\s*｜\s*(?:tool_?)?calls?\s*>"
    r".*?"
    r"</｜\s*｜\s*DSML\s*｜\s*｜\s*(?:tool_?)?calls?\s*>",
    re.DOTALL | re.IGNORECASE,
)
#: 零散标记：半截块里残留的开/闭标签（参数正文由 `_OPEN` 截断处理）。
_TOKEN = re.compile(
    r"</?｜\s*｜\s*DSML\s*｜\s*｜\s*[A-Za-z_]*\s*>"
    r"|</?\|DSML\|>"
    r"|</?｜tool▁calls▁(?:begin|end)｜>",
    re.IGNORECASE,
)
#: 只有开标签（没有闭标签）时，从它往后都是调用载荷。
_OPEN = re.compile(r"<｜\s*｜\s*DSML\s*｜\s*｜", re.IGNORECASE)

#: 裸闭合标签残片：厂商把模型原生的 DSML 块解析成结构化 tool_call 之后，正文里
#: 剩下的尾巴（`</parameter>`、`</invoke>`、`</tool_calls>`）。它不带 DSML 字样，
#: `find_tool_markup` 认不出来；线上 sess_af504f650fd04a21 一轮 14 条残片里
#: 12 条是这种，原样进历史就是下一轮的坏范例。
_RESIDUE_TAIL = re.compile(
    r"</\s*(?:parameter|invoke|tool_?calls?|function_call)\s*>\s*$", re.IGNORECASE
)
#: 同样的残片出现在正文中间时**只在已知是标记轮**里删（见 `redact_tool_markup`）：
#: 线上原文 `…目录：</parameter>\n\n</｜｜DSML｜｜ calls>` 的裸标签落在占位前面。
_RESIDUE_ANY = re.compile(
    r"</\s*(?:parameter|invoke|tool_?calls?|function_call)\s*>", re.IGNORECASE
)

#: 占位文案：只在「这段调用确实被丢弃」时插一句。**不能**写进助手自己的正文：
#: 线上 sess_af504f650fd04a21 就是把这句塞进 assistant 消息之后，模型把它当成
#: 新的标记形态照抄（12-30 20:54 一轮里每段正文后面都跟一条），比原来的残片
#: 更难清。调用已经由结构化通道执行时一律静默删除（`note=None`）。
REDACTED = "［工具调用标记已丢弃：模型把调用写成了文本，本段未执行］"
#: 历史里已经存在的占位（含模型照抄出来的）：整句删掉，连同一并的空行。
_PLACEHOLDER = re.compile(r"[ \t]*［工具调用标记已丢弃[^］]*］[ \t]*\n?")

#: 解析用：整块 / invoke / parameter。
_CALLS_BLOCK = re.compile(
    r"<｜\s*｜\s*DSML\s*｜\s*｜\s*tool_?calls?\s*>(?P<body>.*?)"
    r"</｜\s*｜\s*DSML\s*｜\s*｜\s*tool_?calls?\s*>",
    re.DOTALL | re.IGNORECASE,
)
_INVOKE = re.compile(
    r"<｜\s*｜\s*DSML\s*｜\s*｜\s*invoke\s+name\s*=\s*"
    + _QUOTE
    + r"(?P<name>[^\"'“”]+)"
    + _QUOTE
    + r"\s*>(?P<body>.*?)</｜\s*｜\s*DSML\s*｜\s*｜\s*invoke\s*>",
    re.DOTALL | re.IGNORECASE,
)
_PARAM = re.compile(
    r"<｜\s*｜\s*DSML\s*｜\s*｜\s*parameter\s+name\s*=\s*"
    + _QUOTE
    + r"(?P<name>[^\"'“”]+)"
    + _QUOTE
    + r"(?P<attrs>[^>]*)>(?P<value>.*?)</｜\s*｜\s*DSML\s*｜\s*｜\s*parameter\s*>",
    re.DOTALL | re.IGNORECASE,
)
#: `string="true"`：这一项即使长得像 JSON 也按字符串原样收。
_FORCED_STRING = re.compile(r"string\s*=\s*[\"'“”]?\s*true", re.IGNORECASE)

#: 引子里的元语言：说明它是在「讲」标记，不是在「用」标记。
_META_WORDS = (
    "示例",
    "例子",
    "举例",
    "文档",
    "格式",
    "写法",
    "这种",
    "这类",
    "标记",
    "长这样",
    "quote",
    "example",
)


@dataclass(frozen=True)
class ParsedCall:
    """从文本标记里复原出来的一次工具调用。"""

    name: str
    arguments: dict[str, Any]


def find_tool_markup(text: str) -> str | None:
    """命中返回标记名（如 `dsml-fullwidth`），否则返回 None。"""
    if not text:
        return None
    for name, pattern in _PATTERNS:
        if pattern.search(text):
            return name
    return None


def redact_tool_markup(text: str, *, note: str | None = REDACTED) -> str:
    """把正文里的调用标记换成占位说明，保留正常正文。

    `note` 是「调用确实被丢弃」时插入的说明；调用已经由结构化通道执行过时传
    `None`，只静默删掉标记（那一段本来就执行了，再插一句话纯属噪音，而且模型
    会把这句话当成新标记照抄）。

    - 完整块：整块替换（含参数正文）；
    - 只有开标签：从开标签往后截断（后面是工具名/参数）；
    - 只有闭标签：只删标签并补一句占位，避免句子悬空；
    - 没有任何标记、只在末尾挂着裸闭合标签残片：只剥残片、不补占位
      （那一轮本来就有真正的调用，见 `strip_markup_residue`）。
    """
    if not text or find_tool_markup(text) is None:
        cleaned = strip_markup_residue(text)
        # 已经被洗过一轮的旧条目：占位还在、裸标签顶在它前面（旧版 redact 的产物）。
        # 见到自己的占位就说明这条是标记轮，裸标签可以放心删。
        if REDACTED in cleaned and _RESIDUE_ANY.search(cleaned):
            cleaned = _RESIDUE_ANY.sub("", cleaned).rstrip()
        return cleaned
    filler = note or ""
    cleaned = _BLOCK.sub(filler, text)
    opening = _OPEN.search(cleaned)
    if opening is not None:
        cleaned = cleaned[: opening.start()] + filler
    if _TOKEN.search(cleaned):
        cleaned = _TOKEN.sub("", cleaned).rstrip()
        # 这一轮已经确定是标记轮：正文里剩下的裸闭合标签一并删掉，否则它会顶着
        # 占位留在历史里（`…目录：</parameter>\n\n［工具调用标记已丢弃…］`）。
        cleaned = _RESIDUE_ANY.sub("", cleaned).rstrip()
        if filler:
            cleaned = f"{cleaned}\n\n{filler}" if cleaned else filler
    return cleaned


def strip_markup_placeholder(text: str) -> str:
    """删掉我们自己的「已丢弃」占位（含模型照抄出来的那一份）。

    这句话只该出现在事件里给人看，不该出现在 assistant 正文里：模型会把它当成
    新的标记形态照抄（线上 sess_af504f650fd04a21，12-30 20:54 那一轮）。
    """
    if not text or "已丢弃" not in text:
        return text
    cleaned = _PLACEHOLDER.sub("", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def strip_markup_residue(text: str) -> str:
    """剥掉正文末尾的「裸闭合标签」残片，其余一个字不动。

    只认消息最后一段只剩闭合标签的情况（`…先验证：</parameter>`），因为：

    - 正文中间的 `</parameter>` 可能是在讨论/引用标签，删掉会破坏原意；
    - 代码围栏里的不算残片（那是在写示例）；
    - 剥完保留原来的行尾（例如以「：」结尾的悬空句），后续判据正需要看到它。

    线上 sess_af504f650fd04a21：厂商把 DSML 块转成结构化调用后把开标签吃掉、
    闭合标签留在正文，14 条残片里 12 条是这种，会原样进历史被下一轮照抄。
    """
    if not text or "</" not in text:
        return text
    current = text
    while True:
        stripped = current.rstrip()
        match = _RESIDUE_TAIL.search(stripped)
        if match is None:
            return current
        if _inside_code_fence(current, match.start()):
            return current
        current = stripped[: match.start()].rstrip()


def parse_dsml_calls(text: str, tools: Sequence[ToolDef]) -> list[ParsedCall] | None:
    """把**完整**的文本标记块解析成工具调用；任何一条判据不满足就返回 None。

    调用方（管线）在拿到结果后仍走正常的工具阶段：审批、沙箱、白名单一条不少。
    这里的保守只解决「这段文字到底是调用还是在讲调用」。
    """
    if not text or not tools:
        return None
    blocks = list(_CALLS_BLOCK.finditer(text))
    if len(blocks) != 1:
        return None
    block = blocks[0]
    # 块必须是消息的最后一段：后面还跟着解释，说明这是在讲标记，不是要用它。
    if text[block.end() :].strip():
        return None
    lead = text[: block.start()]
    if _inside_code_fence(text, block.start()):
        return None
    if lead.rstrip().endswith("`"):
        return None
    if any(word in lead for word in _META_WORDS):
        return None

    body = block.group("body")
    invokes = list(_INVOKE.finditer(body))
    if len(invokes) != 1:
        return None
    if _INVOKE.sub("", body).strip():
        # 块里除了这一个 invoke 还有别的东西（多余正文 / 伪造标签）：不猜。
        return None
    invoke = invokes[0]
    name = invoke.group("name").strip()
    by_name = {tool.name: tool for tool in tools}
    tool = by_name.get(name)
    if tool is None:
        return None
    schema = tool.parameters or {}
    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    if not properties and invoke.group("body").strip():
        return None

    arguments: dict[str, Any] = {}
    param_body = invoke.group("body")
    params = list(_PARAM.finditer(param_body))
    if _PARAM.sub("", param_body).strip():
        return None
    for param in params:
        key = param.group("name").strip()
        if key not in properties:
            return None
        arguments[key] = _coerce(param.group("value"), param.group("attrs"), properties.get(key))
    if any(key not in arguments for key in required):
        return None
    return [ParsedCall(name=name, arguments=arguments)]


def _inside_code_fence(text: str, index: int) -> bool:
    """`index` 处是否落在 ``` 代码围栏里（围栏数奇偶判断）。"""
    return text.count("```", 0, index) % 2 == 1


def _coerce(raw: str, attrs: str, spec: Any) -> Any:
    """parameter 的正文 → 参数值；`string="true"` 或被 schema 要求字符串时原样保留。"""
    value = raw
    if value.startswith("\n"):
        value = value[1:]
    if value.endswith("\n"):
        value = value[:-1]
    expected = str((spec or {}).get("type") or "") if isinstance(spec, dict) else ""
    if expected == "string" or _FORCED_STRING.search(attrs):
        return value
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return value
    if isinstance(decoded, (dict, list)):
        return decoded
    if isinstance(decoded, (bool, int, float)) or decoded is None:
        # 命令里出现裸数字不该被当成 JSON 数字：schema 没说是 number 就按原文收。
        return value if expected not in ("integer", "number", "boolean") else decoded
    return value
