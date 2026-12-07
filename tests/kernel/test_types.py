from __future__ import annotations

from portico.kernel.types import CanonicalRequest, ContentPart, Deployment, Item


def _req() -> CanonicalRequest:
    return CanonicalRequest(
        id="r",
        trace_id="t",
        model="smart",
        items=[
            Item(type="message", role="user", content=[ContentPart(type="text", text="第一条")]),
            Item(type="message", role="assistant", content=[ContentPart(type="text", text="回答")]),
            Item(type="message", role="user", content=[ContentPart(type="text", text="第二条")]),
        ],
    )


def test_last_user_text_returns_latest_user_message():
    assert _req().last_user_text() == "第二条"


def test_with_system_block_is_stable_and_does_not_mutate():
    req = _req()
    out = (
        req.with_system_block("memory", "m", order=60)
        .with_system_block("kb", "k", order=60)
        .with_system_block("skills", "s", order=10)
    )
    assert [b.name for b in out.system_blocks] == ["skills", "kb", "memory"]
    assert req.system_blocks == []

    again = out.with_system_block("kb", "k2", order=60)
    assert [b.name for b in again.system_blocks] == ["skills", "kb", "memory"]
    assert next(b for b in again.system_blocks if b.name == "kb").text == "k2"


def test_for_deployment_binds_model_and_deployment():
    req = _req()
    bound = req.for_deployment(Deployment(provider="anthropic", model="claude-x"))
    assert bound.model == "anthropic/claude-x"
    assert bound.deployment is not None and bound.deployment.model == "claude-x"
    assert req.deployment is None


def test_usage_record_defaults():
    from portico.kernel.types import Usage, UsageRecord

    record = UsageRecord(request_id="r", provider="fake", model="fake-model", usage=Usage(input_tokens=1))
    assert record.status == "completed" and record.retries == 0 and record.ts.tzinfo is not None
