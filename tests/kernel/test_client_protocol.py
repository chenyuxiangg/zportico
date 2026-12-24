"""对话协议版本只有一份：网关内核与网页常量必须相等。

页面可能挂好几天不刷新，网关靠「页面报上来的协议版本」判断它是不是旧构建。
两边一旦不同步（改了网关、忘了改前端），用户就会在本该正常的页面上收到
`client_outdated`，或者反过来——旧页面继续把废弃字段发进来。这里把两个
字面量钉在一起，改一边不改另一边立刻失败。
"""

from __future__ import annotations

import re
from pathlib import Path

from portico.kernel.protocol import CHAT_PROTOCOL, MIN_CHAT_PROTOCOL

ROOT = Path(__file__).resolve().parents[2]
WEB_PROTOCOL = ROOT / "web" / "src" / "lib" / "protocol.ts"


def test_web_protocol_matches_kernel():
    """`web/src/lib/protocol.ts` 的 CHAT_PROTOCOL 必须等于内核那个值。"""
    assert WEB_PROTOCOL.is_file(), f"缺少前端协议常量：{WEB_PROTOCOL}"
    text = WEB_PROTOCOL.read_text(encoding="utf-8")
    match = re.search(r"CHAT_PROTOCOL\s*=\s*(\d+)", text)
    assert match is not None, "protocol.ts 里应有 `export const CHAT_PROTOCOL = <数字>`"
    assert int(match.group(1)) == CHAT_PROTOCOL, (
        f"前端 CHAT_PROTOCOL={match.group(1)} 与内核 {CHAT_PROTOCOL} 不一致；"
        "改协议要同步两边"
    )


def test_min_protocol_is_not_ahead_of_current():
    """接受下限不能高于当前版本：那会把所有正常客户端拒之门外。"""
    assert MIN_CHAT_PROTOCOL <= CHAT_PROTOCOL


def test_protocol_version_is_positive():
    """协议版本从 1 开始；0 留给「没上报」，不能被当成合法下限。"""
    assert CHAT_PROTOCOL >= 1
    assert MIN_CHAT_PROTOCOL >= 1
