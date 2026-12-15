"""compact stream 的无损打包/展开测试（对齐 DSH AssistantStreamAccumulator）。"""

from __future__ import annotations

from types import SimpleNamespace

from portico.kernel.stream_compact import (
    StreamPacker,
    expand_stream_records,
    stream_text,
)


def ev(kind: str, *, index: int = 0, text: str = "", **extra: object) -> SimpleNamespace:
    return SimpleNamespace(type=kind, seq=extra.pop("seq", 1), index=index, text=text, **extra)


def test_packs_consecutive_text_deltas_into_one_record():
    packer = StreamPacker()
    packer.push(ev("text.delta", text="你", seq=3), 1000)
    packer.push(ev("text.delta", text="好", seq=4), 1012)
    packer.push(ev("text.delta", text="！", seq=5), 1030)
    records = packer.snapshot()

    assert records == [
        {
            "type": "text-chunks",
            "time0": 1000,
            "index": 0,
            "dt": [12, 18],
            "texts": ["你", "好", "！"],
        }
    ]
    assert packer.first_seq == 3
    assert stream_text(records) == "你好！"


def test_different_index_or_gap_starts_new_record():
    packer = StreamPacker()
    packer.push(ev("text.delta", index=0, text="a"), 100)
    packer.push(ev("text.delta", index=1, text="b"), 110)
    packer.push(ev("text.delta", index=1, text="c"), 120)
    records = packer.snapshot()

    assert [record["index"] for record in records] == [0, 1]
    assert records[0]["texts"] == ["a"]
    assert records[1]["texts"] == ["b", "c"]
    assert records[1]["dt"] == [10]


def test_packs_reasoning_and_tool_call_deltas_losslessly():
    packer = StreamPacker()
    packer.push(ev("reasoning.delta", text="想"), 10)
    packer.push(ev("reasoning.delta", text="一下"), 25)
    packer.push(
        ev("tool_call.delta", index=2, call_id="call_1", name="bash", text='{"comm'),
        40,
    )
    packer.push(
        ev("tool_call.delta", index=2, call_id="call_1", name="bash", text='and":"ls"}'),
        55,
    )
    records = packer.snapshot()

    assert records[0]["type"] == "reasoning-chunks"
    assert records[0]["dt"] == [15]
    assert records[1] == {
        "type": "tool-call-chunks",
        "time0": 40,
        "index": 2,
        "dt": [15],
        "id": "call_1",
        "name": "bash",
        "args": ['{"comm', 'and":"ls"}'],
    }

    expanded = expand_stream_records(records)
    assert [chunk["type"] for chunk in expanded] == [
        "reasoning.delta",
        "reasoning.delta",
        "tool_call.delta",
        "tool_call.delta",
    ]
    assert [chunk["time"] for chunk in expanded] == [10, 25, 40, 55]
    assert "".join(chunk["text"] for chunk in expanded[2:]) == '{"command":"ls"}'


def test_snapshot_is_detached_and_clear_resets():
    packer = StreamPacker()
    packer.push(ev("text.delta", text="a"), 1)
    records = packer.snapshot()
    records[0]["texts"].append("tampered")
    assert packer.snapshot()[0]["texts"] == ["a"]

    packer.clear()
    assert packer.snapshot() == []
    assert packer.first_seq is None
