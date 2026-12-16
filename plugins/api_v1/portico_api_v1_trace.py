"""请求侧留痕的瘦身表示（只影响**落库**，不影响发给模型的内容）。

内核照旧在每个模型回合发布完整的 `request.bound` 摘要（系统块、全部工具 schema、
到那一刻的全部历史消息）；api.v1 在写库前换成这里的引用形式。动机是实测出来的：
一轮工具循环 N 个回合就是 N 份完整上下文，单行平均 331 KB、单轮最高 91 MB，
而会话历史在 `messages` 里已经有一份。

保留的判别力（换表示，不删能力）：

- 每条 item 留 `type` / `role` / `name` / `call_id` + 字符数 + 是否截断 + 内容摘要。
  「模型这一回合到底看没看到那条工具结果」仍然一眼可判（`call_id` 在不在）。
- header（工具集 + 系统块）留名字、字符数与摘要；**全量只在摘要首次出现时写一行**，
  其余各行用 `ref` 指向那一行（对齐 DSH 的 `request/header` 只在变化时追加）。
- 需要逐字回放时打开 api.v1 的 `request_trace_full`（默认关），新写入的行回到完整载荷。

本模块只依赖标准库：迁移脚本要在没有 portico 包的机器上直接跑。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

#: 摘要长度（sha1 前 12 位十六进制）：够判别，又不至于让每行多背 40 字节。
DIGEST_LEN = 12

#: 拼多个片段时用的分隔符：正文里几乎不会出现，避免「ab|c」与「a|bc」撞摘要。
_JOIN = "\x1f"

#: 请求摘要里属于 header 的两个键：它们只在摘要首次出现时写全量。
HEADER_KEYS = ("tools", "system_blocks")


def digest_text(text: str) -> str:
    """文本摘要：判别「是不是同一段内容」用，不用于还原。"""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:DIGEST_LEN]


def canonical(value: Any) -> str:
    """稳定的 JSON 文本：键排序，摘要才不受字段顺序影响。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def header_digest(tools: list[dict[str, Any]], system_blocks: list[dict[str, Any]]) -> str:
    """工具集 + 系统块的摘要：相同即视为「这一回合的 header 没变」。"""
    return digest_text(canonical({"tools": tools, "system_blocks": system_blocks}))


def slim_header(tools: list[dict[str, Any]], system_blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """header 的引用形式：每个工具 / 系统块留名字、规模与摘要。"""
    return {
        "digest": header_digest(tools, system_blocks),
        "tools": [
            {
                "name": tool.get("name"),
                "requires_approval": bool(tool.get("requires_approval")),
                "chars": len(canonical(tool)),
                "digest": digest_text(canonical(tool)),
            }
            for tool in tools
        ],
        "system_blocks": [
            {
                "name": block.get("name"),
                "order": block.get("order"),
                "source": block.get("source"),
                "chars": len(str(block.get("text") or "")),
                "digest": digest_text(str(block.get("text") or "")),
            }
            for block in system_blocks
        ],
    }


def slim_item(item: dict[str, Any]) -> dict[str, Any]:
    """一条消息的引用形式：丢掉正文，留类型、工具名、call_id、规模与摘要。

    `chars` 用内核摘要里的**原文长度**（不是截断后的长度），所以「这条原本多长」
    仍然可查；`digest` 算的是**存下来的那段文本**，写入路径与迁移脚本因此一致。
    """
    parts = item.get("parts") or []
    stored = [str(part.get("text") or "") for part in parts]
    out: dict[str, Any] = {
        "type": item.get("type"),
        "role": item.get("role"),
        "name": item.get("name"),
        "call_id": item.get("call_id"),
        "chars": sum(int(part.get("chars") or 0) for part in parts),
        "truncated": any(bool(part.get("truncated")) for part in parts),
        "digest": digest_text(_JOIN.join(stored)),
    }
    rich = [
        {"type": part.get("type"), "mime_type": part.get("mime_type")}
        for part in parts
        if part.get("type") != "text"
    ]
    if rich:
        # 图片等富内容只留类型与 MIME：字节本来就不进留痕（附件在磁盘上）。
        out["rich_parts"] = rich
    if item.get("id"):
        out["id"] = item["id"]
    return out


def slim_request(
    summary: dict[str, Any],
    *,
    header_full: bool,
    header_ref: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """完整请求摘要 → 落库用的瘦身形式。

    `header_full=True` 时这一行带上全量 `tools` / `system_blocks`（摘要首次出现）；
    否则只留 `header.ref`，指向带全量的那一行。
    """
    tools = list(summary.get("tools") or [])
    system_blocks = list(summary.get("system_blocks") or [])
    out = {key: value for key, value in summary.items() if key not in ("items", *HEADER_KEYS)}
    header = slim_header(tools, system_blocks)
    header["full"] = bool(header_full)
    header["ref"] = header_ref if not header_full else None
    out["header"] = header
    if header_full:
        out["tools"] = tools
        out["system_blocks"] = system_blocks
    items = [slim_item(item) for item in summary.get("items") or []]
    out["items"] = items
    out["items_count"] = len(items)
    out["items_digest"] = digest_text(_JOIN.join(str(item["digest"]) for item in items))
    out["slim"] = True
    return out


def is_slim(request: Any) -> bool:
    """这一行是不是已经瘦过身（迁移脚本据此保持幂等）。"""
    return bool(isinstance(request, dict) and request.get("slim") and "header" in request)


def full_header_ref(request: dict[str, Any]) -> dict[str, Any] | None:
    """从一行瘦身后的请求里取出「带全量 header 的那一行」的指针。"""
    header = request.get("header")
    if not isinstance(header, dict):
        return None
    if header.get("full"):
        return None  # 全量就在本行，由调用方用本行自己的位置
    ref = header.get("ref")
    return ref if isinstance(ref, dict) else None


__all__ = [
    "DIGEST_LEN",
    "HEADER_KEYS",
    "canonical",
    "digest_text",
    "full_header_ref",
    "header_digest",
    "is_slim",
    "slim_header",
    "slim_item",
    "slim_request",
]
