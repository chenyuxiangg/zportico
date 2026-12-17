"""识别「模型把工具调用写成了文本标记」。

DSH 靠 host 按步骤捕获工具集、并在 header 里记录活跃工具来避免这种退化；
Portico 侧仍然可能遇到——线上真实案例：收件箱派发的一轮没带工具定义，
DeepSeek 在正文里吐了一整段 `<｜｜DSML｜｜ calls>`，内核把它当正常正文收下，
这一轮还报了 `completed`。

命中时这一轮不能算完成：要么解析成真正的 tool_call，要么判失败并写明原因。
本批先做后者（见 `ToolCallMarkup`）。
"""

from __future__ import annotations

import re

# 全角竖线（U+FF5C）是 DeepSeek 的 DSML 标记；半角变体与旧式 tool▁calls 标记
# 一并覆盖。`<tool_call>` 只在后面紧跟 JSON 载荷时才算命中，避免把正文里
# 提到的标签当缺陷。
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("dsml-fullwidth", re.compile(r"<｜\s*｜\s*DSML\s*｜\s*｜")),
    ("dsml-halfwidth", re.compile(r"<\|DSML\|>")),
    ("deepseek-tool-calls", re.compile(r"<｜tool▁calls▁begin｜>")),
    ("tool_call-json", re.compile(r"<tool_call>\s*\{", re.IGNORECASE)),
)


def find_tool_markup(text: str) -> str | None:
    """命中返回标记名（如 `dsml-fullwidth`），否则返回 None。"""
    if not text:
        return None
    for name, pattern in _PATTERNS:
        if pattern.search(text):
            return name
    return None
