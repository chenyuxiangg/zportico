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
from collections import Counter

#: 同一字符连续多少算退化。正常代码/表格里偶尔会有长分隔线，80 足够保守。
MAX_SAME_CHAR_RUN = 80

#: 整段正文里全角冒号超过这个数量，且没有任何其他信息量，也按退化处理。
MAX_COLON_COUNT = 80

#: 短行复读判据：正文长度上限。**不能太小**：线上 sess_af504f650fd04a21 在
#: 2026-12-30 21:53 那两轮复读分别有 1,578 和 2,166 字（206 / 341 行，99% 是
#: 「（调用）/（发）/好。我调用。」），旧上限 1,400 让它们在判据第一行就被放过了。
FILLER_MAX_CHARS = 8_000

#: 超过这个长度就需要额外证据：短行还得是「同一小撮词在反复」，
#: 否则正常的长回答（每行短但各不相同）会被误判。
FILLER_LONG_SAMPLE = 1_400

#: 长样本的词汇重复下限：出现次数最多的 8 条短行至少覆盖短行的这个比例。
FILLER_VOCAB_COVERAGE = 0.6

#: 算「词汇重复」时取前几名。
FILLER_VOCAB_TOP = 8

#: 多短算「动作碎片」。
FILLER_SHORT_LINE = 8

#: 至少多少行碎片才判退化。
FILLER_MIN_SHORT_LINES = 6

#: 碎片行占非空行的比例下限。
FILLER_SHORT_RATIO = 0.7

#: 折叠后的占位正文：只给人看，不该再发给模型。
FILLER_PLACEHOLDER = "（模型在复述动作，这段正文已折叠）"

#: 照抄占位符达到这么多行就直接判复读。正常折叠一条消息只留 1 行占位；
#: 模型照抄时一条里有 100+ 行（线上 sess_af504f650fd04a21 的 133 行 / 12,789 字），
#: 占位是 16 字的长行，混在正文里会把短行占比从 ≥0.7 稀释到 0.49 —— 旧判据
#: 因此在第一次折叠之后整轮放过，模型越抄越多。
FILLER_PLACEHOLDER_COPY_MIN = 3

#: 折叠占位的变体：模型会改写占位措辞（「（模型在复述动作，故折叠）」等），
#: 这些行同样只该给人看、不该回灌模型。
FILLER_PLACEHOLDER_VARIANT = re.compile(
    r"^[（(][^）)\n]{0,40}(?:折叠|复述动作|复述)[^）)\n]{0,40}[）)]$"
)


def is_filler_placeholder_line(line: str) -> bool:
    """这一行是不是折叠占位（精确文案或已知变体）。"""
    text = line.strip()
    if not text:
        return False
    if text == FILLER_PLACEHOLDER:
        return True
    return bool(FILLER_PLACEHOLDER_VARIANT.match(text))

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
    if not text:
        return None
    # 折叠占位（16 字、长于短行阈值）会被模型照抄，照抄占位既稀释短行占比、
    # 又可能把正文顶过长度上限。这里先单独认「照抄占位」，再把占位行剥掉
    # 按正文重新判——否则第一次折叠之后就再也命中不了（sess_af504f650fd04a21）。
    placeholder_lines = sum(
        1 for line in text.splitlines() if is_filler_placeholder_line(line)
    )
    if placeholder_lines >= FILLER_PLACEHOLDER_COPY_MIN:
        return f"动作复读：照抄折叠占位符 {placeholder_lines} 次"
    if placeholder_lines:
        text = "\n".join(
            line for line in text.splitlines() if not is_filler_placeholder_line(line)
        )
    if len(text) > FILLER_MAX_CHARS:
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
    # 长正文要额外证明「是复读」而不是「行都很短」：线上那两条 1,578 / 2,166 字的
    # 复读里，前 8 条短行（「（调用）」「（发）」「好。我调用。」…）覆盖了 100%。
    if len(text) > FILLER_LONG_SAMPLE:
        top = sum(count for _, count in Counter(short).most_common(FILLER_VOCAB_TOP))
        if top / len(short) < FILLER_VOCAB_COVERAGE:
            return None
    return (
        f"动作复读：{len(short)}/{len(lines)} 行是 ≤{FILLER_SHORT_LINE} 字的碎片"
        f"（占 {ratio:.0%}）"
    )


__all__ = [
    "FILLER_MAX_CHARS",
    "FILLER_MIN_SHORT_LINES",
    "FILLER_PLACEHOLDER",
    "FILLER_PLACEHOLDER_COPY_MIN",
    "FILLER_PLACEHOLDER_VARIANT",
    "is_filler_placeholder_line",
    "FILLER_SHORT_LINE",
    "FILLER_SHORT_RATIO",
    "FILLER_LONG_SAMPLE",
    "FILLER_VOCAB_COVERAGE",
    "MAX_COLON_COUNT",
    "MAX_SAME_CHAR_RUN",
    "degenerate_output",
    "filler_loop",
]
