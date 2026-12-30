"""模型输出质量的轻量护栏。

检测两类退化：

- **字符级**：同一字符连续过长，或整段助手正文被同一种分隔符淹没。线上真实案例
  是 `sess_6919fb7f6a884494` 的第 118 轮：模型在「现在直接验证测试路径：」之后
  连续吐了 508 个全角冒号，下一轮又把这条退化消息当上下文，继续复制，最终 317 轮、
  3.2 万个冒号。
- **语义级**：助手正文退化成「一串没有宾语的短动作词」。线上真实案例是
  `sess_af504f650fd04a21`（zos 特性开发1）第 350 轮后：8 条
  「现在调用。执行。好。调用。」连发，每条后面都跟着**合法的**工具调用，
  所以字符级判据（冒号/连续字符）与悬空计划判据（无工具调用 + 冒号结尾）都不命中；
  真正的伤害是它进了历史、被下一轮再读一遍，形成自我强化。

这里只做检测，不尝试修复模型输出；怎么处置由调用方决定。
"""

from __future__ import annotations

import re

#: 同一字符连续多少算退化。正常代码/表格里偶尔会有长分隔线，80 足够保守。
MAX_SAME_CHAR_RUN = 80

#: 整段正文里全角冒号超过这个数量，且没有任何其他信息量，也按退化处理。
MAX_COLON_COUNT = 80

#: 短行复读判据：正文长度上限（再长就不像「动作碎片」）。
FILLER_MAX_CHARS = 1400

#: 多短算「动作碎片」。
FILLER_SHORT_LINE = 8

#: 至少多少行碎片才判退化。
FILLER_MIN_SHORT_LINES = 6

#: 碎片行占非空行的比例下限。
FILLER_SHORT_RATIO = 0.7

#: 结构行（列表/标题/表格/引用）即使很短也不算「动作碎片」：正常回答里的
#: 编号清单（`1. 读文件`）不该被当成退化。
_STRUCTURED_LINE = re.compile(r"^(?:[-*+#|>]|\d+[.)、]|[一二三四五六七八九十]+、|[（(]\d+[)）])")

#: 围栏代码块：短代码行不是「动作碎片」，先整块剔掉再看正文。
_FENCED_CODE = re.compile(r"```.*?```", re.DOTALL)


def degenerate_output(text: str) -> str | None:
    """返回退化原因；正常文本返回 None。"""
    if not text:
        return None
    longest = 0
    run_char = ""
    current = 0
    previous = ""
    for char in text:
        if char == previous:
            current += 1
        else:
            current = 1
            previous = char
        if current > longest:
            longest = current
            run_char = char
    if longest >= MAX_SAME_CHAR_RUN:
        return f"连续 {longest} 个「{run_char}」"
    colons = text.count("：")
    if colons >= MAX_COLON_COUNT and colons >= len(text) // 3:
        return f"全角冒号 {colons} 个（占正文 {colons / len(text):.0%}）"
    return None


def filler_loop(text: str) -> str | None:
    """助手正文退化成「一串短动作词」时返回原因；正常文本返回 None。

    判据是「行短且密」而不是关键词：正常长回答、表格、列表的行通常远长于 8 字，
    而退化文本是一行一个「调用。/执行。/好。」。中文里一行 8 字以内的**连续多行**
    基本只出现在这种碎片里。

    已验证（`sess_af504f650fd04a21` 的 151 条 assistant 正文）：8 条退化命中 7 条，
    其余 144 条零误报；第 8 条是「…现在调用 read。」的悬空计划型，由
    `pipeline._looks_like_dangling_plan` 的另一条路径处理。
    """
    if not text or len(text) > FILLER_MAX_CHARS:
        return None
    prose = _FENCED_CODE.sub("", text)
    lines = [line.strip() for line in prose.splitlines() if line.strip()]
    if len(lines) < FILLER_MIN_SHORT_LINES:
        return None
    short = [
        line
        for line in lines
        if len(line) <= FILLER_SHORT_LINE and not _STRUCTURED_LINE.match(line)
    ]
    if len(short) < FILLER_MIN_SHORT_LINES:
        return None
    ratio = len(short) / len(lines)
    if ratio < FILLER_SHORT_RATIO:
        return None
    return (
        f"动作复读：{len(short)}/{len(lines)} 行是 ≤{FILLER_SHORT_LINE} 字的碎片"
        f"（占 {ratio:.0%}）"
    )


__all__ = [
    "FILLER_MAX_CHARS",
    "FILLER_MIN_SHORT_LINES",
    "FILLER_SHORT_LINE",
    "FILLER_SHORT_RATIO",
    "MAX_COLON_COUNT",
    "MAX_SAME_CHAR_RUN",
    "degenerate_output",
    "filler_loop",
]
