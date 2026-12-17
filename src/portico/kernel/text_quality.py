"""模型输出质量的轻量护栏。

只检测最明显的退化：同一字符连续过长，或整段助手正文被同一种分隔符淹没。
线上真实案例是 `sess_6919fb7f6a884494` 的第 118 轮：模型在「现在直接验证
测试路径：」之后连续吐了 508 个全角冒号，下一轮又把这条退化消息当上下文，
继续复制，最终 317 轮、3.2 万个冒号。这里只做检测，不尝试修复模型输出。
"""

from __future__ import annotations

#: 同一字符连续多少算退化。正常代码/表格里偶尔会有长分隔线，80 足够保守。
MAX_SAME_CHAR_RUN = 80

#: 整段正文里全角冒号超过这个数量，且没有任何其他信息量，也按退化处理。
MAX_COLON_COUNT = 80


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


__all__ = ["MAX_COLON_COUNT", "MAX_SAME_CHAR_RUN", "degenerate_output"]
