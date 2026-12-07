from __future__ import annotations

from helpers import collect, make_rc, make_request

from portico.kernel.types import StreamEvent


async def test_stream_chat_emits_ordered_events_and_finalizes(harness):
    kernel = harness.kernel
    seen: list = []
    kernel.events.subscribe("request.*", lambda name, payload: seen.append(name))
    kernel.events.subscribe("llm.completed", lambda name, payload: seen.append((name, payload["status"])))

    events = await collect(kernel.stream_chat(make_request(), make_rc()))
    assert [e.type for e in events] == ["start", "text.delta", "usage", "end"]
    assert [e.seq for e in events] == [1, 2, 3, 4]
    assert all(e.request_id == "req_1" for e in events)
    assert "request.started" in seen and "request.finished" in seen
    assert ("llm.completed", "completed") in seen

    bound = harness.fake_llm.requests[0]
    assert bound.model == "fake/fake-model"
    assert bound.deployment is not None


async def test_closing_stream_cancels_upstream_and_records_cancelled(harness):
    kernel = harness.kernel
    completed: list[dict] = []
    kernel.events.subscribe("llm.completed", lambda name, payload: completed.append(payload))
    harness.fake_llm.delay = 0.01

    agen = kernel.stream_chat(make_request(), make_rc())
    first = await agen.__anext__()
    assert first.type == "start"
    await agen.aclose()
    assert harness.fake_llm.closed is True

    await kernel.drain()
    assert completed and completed[0]["status"] == "cancelled"


async def test_unknown_model_yields_no_candidate_error(harness):
    events = await collect(harness.kernel.stream_chat(make_request(model="ghost"), make_rc()))
    assert [e.type for e in events] == ["error", "end"]
    assert events[0].code == "no_candidate"


async def test_required_caps_filter_candidates(harness):
    events = await collect(
        harness.kernel.stream_chat(make_request(model="novision", required_caps={"vision"}), make_rc())
    )
    assert events[0].code == "no_candidate"

    events = await collect(
        harness.kernel.stream_chat(make_request(model="novision", required_caps={"tools"}), make_rc())
    )
    assert events[0].code == "no_candidate"


async def test_same_conversation_allows_only_one_generation(harness):
    harness.fake_llm.delay = 0.05
    first = harness.kernel.stream_chat(make_request(conversation_id="c1"), make_rc())
    await first.__anext__()

    events = await collect(
        harness.kernel.stream_chat(
            make_request(id="req_2", conversation_id="c1"), make_rc(request_id="req_2")
        )
    )
    assert events[0].code == "conflict"

    await first.aclose()
    await harness.kernel.drain()


async def test_complete_chat_returns_assembled_response(harness):
    resp = await harness.kernel.complete_chat(make_request(), make_rc())
    assert resp.status == "completed"
    assert resp.usage.output_tokens == 2
    assert resp.items[0].text() == "你好"
    assert resp.provider == "fake" and resp.model == "fake-model"


async def test_fake_llm_script_can_be_customized(harness):
    harness.fake_llm.script = [
        StreamEvent(type="text.delta", index=0, text="hi"),
        StreamEvent(type="end", finish_reason="stop"),
    ]
    events = await collect(harness.kernel.stream_chat(make_request(), make_rc()))
    assert [e.type for e in events] == ["text.delta", "end"]
