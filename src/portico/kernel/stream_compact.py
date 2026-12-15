"""DSH 风格的无损 compact stream：把逐 token 的 delta 打包成数组记录。

DSH 的 `assistant/message` 内嵌 `AssistantStreamRecord[]`：连续的
`text-delta` / `reasoning-delta` / `tool-call-delta` 合并成一条记录，
用 `dt[]` 保留每个分片相对前一片的毫秒间隔、用 `texts[]`/`args[]`
保留原文。这样一行事件就能无损还原原始流，不需要每个 token 一行。

这里只实现「打包 / 展开」两个纯函数；落库位置由 api.v1 的
`_record_events` 决定。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

DELTA_TYPES = ("text.delta", "reasoning.delta", "tool_call.delta")


def _gap(previous: int, current: int) -> int | None:
    gap = current - previous
    if not isinstance(gap, int) or not isinstance(previous + gap, int):
        return None
    return gap


@dataclass
class StreamPacker:
    """把一次模型尝试的 delta 包成 compact records。"""

    records: list[dict[str, Any]] = field(default_factory=list)
    #: 第一条 delta 的 SSE seq，用来给 compact 事件一个落在帧 id 集合里的 seq。
    first_seq: int | None = None

    def push(self, event: Any, time_ms: int) -> None:
        """吸收一个 delta 事件；非 delta 直接忽略。"""
        kind = str(getattr(event, "type", ""))
        if kind not in DELTA_TYPES:
            return
        seq = int(getattr(event, "seq", 0) or 0)
        if self.first_seq is None:
            self.first_seq = seq
        index = int(getattr(event, "index", 0) or 0)
        text = str(getattr(event, "text", "") or "")
        previous = self.records[-1] if self.records else None
        last_time = int(previous.get("_last", 0)) if previous else 0
        gap = _gap(last_time, time_ms) if previous else None

        if kind in ("text.delta", "reasoning.delta"):
            record_type = "text-chunks" if kind == "text.delta" else "reasoning-chunks"
            if (
                previous is not None
                and previous.get("type") == record_type
                and int(previous.get("index", -1)) == index
                and gap is not None
            ):
                previous["dt"].append(gap)
                previous["texts"].append(text)
                previous["_last"] = time_ms
                return
            self.records.append(
                {
                    "type": record_type,
                    "time0": time_ms,
                    "index": index,
                    "dt": [],
                    "texts": [text],
                    "_last": time_ms,
                }
            )
            return

        # tool_call.delta
        call_id = str(getattr(event, "call_id", "") or "")
        name = str(getattr(event, "name", "") or "")
        record = {
            "type": "tool-call-chunks",
            "time0": time_ms,
            "index": index,
            "dt": [],
            "id": call_id,
            "args": [text],
            "_last": time_ms,
        }
        if (
            previous is not None
            and previous.get("type") == "tool-call-chunks"
            and int(previous.get("index", -1)) == index
            and str(previous.get("id") or "") == call_id
            and str(previous.get("name") or "") == name
            and gap is not None
        ):
            previous["dt"].append(gap)
            previous["args"].append(text)
            previous["_last"] = time_ms
            return
        if name:
            record["name"] = name
        self.records.append(record)

    def snapshot(self) -> list[dict[str, Any]]:
        """返回可 JSON 序列化的副本（去掉内部 `_last`）。"""
        out: list[dict[str, Any]] = []
        for record in self.records:
            clean = {key: value for key, value in record.items() if key != "_last"}
            clean["dt"] = list(clean.get("dt") or [])
            if clean["type"] == "tool-call-chunks":
                clean["args"] = list(clean.get("args") or [])
            else:
                clean["texts"] = list(clean.get("texts") or [])
            out.append(clean)
        return out

    def clear(self) -> None:
        self.records.clear()
        self.first_seq = None


def expand_stream_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 compact records 展开成带 time 的原始 delta 列表（便于测试/审计）。"""
    chunks: list[dict[str, Any]] = []
    for record in records:
        kind = str(record.get("type") or "")
        if kind == "text-chunks" or kind == "reasoning-chunks":
            texts = list(record.get("texts") or [])
            dt = list(record.get("dt") or [])
            time = int(record.get("time0") or 0)
            for position, text in enumerate(texts):
                if position > 0:
                    time += int(dt[position - 1] if position - 1 < len(dt) else 0)
                chunks.append(
                    {
                        "type": "text.delta" if kind == "text-chunks" else "reasoning.delta",
                        "index": int(record.get("index") or 0),
                        "text": str(text),
                        "time": time,
                    }
                )
        elif kind == "tool-call-chunks":
            args = list(record.get("args") or [])
            dt = list(record.get("dt") or [])
            time = int(record.get("time0") or 0)
            for position, text in enumerate(args):
                if position > 0:
                    time += int(dt[position - 1] if position - 1 < len(dt) else 0)
                chunks.append(
                    {
                        "type": "tool_call.delta",
                        "index": int(record.get("index") or 0),
                        "call_id": str(record.get("id") or ""),
                        "name": str(record.get("name") or ""),
                        "text": str(text),
                        "time": time,
                    }
                )
    return chunks


def stream_text(records: list[dict[str, Any]]) -> str:
    """compact records 里所有正文拼起来（测试/摘要用）。"""
    return "".join(
        chunk["text"]
        for chunk in expand_stream_records(records)
        if chunk["type"] == "text.delta"
    )


__all__ = ["StreamPacker", "expand_stream_records", "stream_text"]
