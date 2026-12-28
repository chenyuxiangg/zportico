"""上下文脱敏：工具输出 / 历史回放 / 压缩摘要里的明文凭据。

线上真实事故：5 个会话的 `messages` 里各留了一份
`PORTICO_GIT_TOKEN=github_pat_…` 与 `PORTICO_AUTH_PASSWORD=…`（`cat deploy/.env`、
`docker inspect` 打出来的），随每一轮请求发给了厂商。这里守三件事：能遮、不误伤、
幂等。
"""

from __future__ import annotations

from portico.kernel.redaction import redact_item_secrets, redact_items_secrets, redact_secrets
from portico.kernel.types import ContentPart, Item

LEAKED_TOKEN = "PORTICO_GIT_TOKEN=github_pat_11AFU53TA0q0tFxVr315RR_Rw6TxS0jmgtHPHgOkN"
LEAKED_PASSWORD = "PORTICO_AUTH_PASSWORD=NYM71iPRabcdefghijklmn"


def test_env_style_assignments_are_masked():
    for line in (LEAKED_TOKEN, LEAKED_PASSWORD, "export SIM_TOKEN=fc63f4c6f3dfce8861"):
        cleaned, hits = redact_secrets(line)
        assert hits == 1
        assert "***" in cleaned
        assert "github_pat_" not in cleaned
        assert "NYM71" not in cleaned


def test_known_token_prefixes_are_masked_without_a_key():
    cases = {
        "github_pat_11ABCDEFG0123456789XY": "github_pat_***",
        "ghp_abcdefghijklmnopqrstuvwx": "ghp_***",
        "sk-abcdefghijklmnopqrstuvwx": "sk-***",
        "AKIAIOSFODNN7EXAMPLE": "AKIA***",
    }
    for raw, expected in cases.items():
        cleaned, hits = redact_secrets(f"这个值 {raw} 是泄漏的")
        assert hits == 1, raw
        assert expected in cleaned, cleaned
        assert raw not in cleaned


def test_bearer_url_credentials_and_private_keys_are_masked():
    bearer, hits = redact_secrets("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9abcdefgh")
    assert hits == 1 and "Bearer ***" in bearer
    url, hits = redact_secrets("git clone https://user:supersecret@example.com/x.git")
    assert hits == 1 and "user:***@example.com" in url
    key, hits = redact_secrets(
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
    )
    assert hits == 1 and "MIIEow" not in key


def test_references_and_plain_config_are_not_touched():
    for text in (
        "PORTICO_AUTH_PASSWORD=${PORTICO_AUTH_PASSWORD:-}",
        "TOKEN=$SOME_TOKEN",
        "MAX_TOKENS=4096",
        "AUTH_MODE=partition",
        "TOKEN_URL=https://api.example.com/token",
        "password=***",
        "正常文本：这里没有任何凭据。",
    ):
        assert redact_secrets(text) == (text, 0), text


def test_redaction_is_idempotent():
    once, _ = redact_secrets(LEAKED_TOKEN + "\n" + LEAKED_PASSWORD)
    twice, hits = redact_secrets(once)
    assert hits == 0 and twice == once


def test_item_redaction_only_touches_text_parts():
    item = Item(
        type="message",
        role="tool",
        call_id="call_1",
        content=[
            ContentPart(type="text", text=LEAKED_TOKEN),
            ContentPart(type="image", url="https://example.com/a.png"),
        ],
    )
    cleaned = redact_item_secrets(item)
    assert cleaned is not item
    assert cleaned.call_id == "call_1"
    assert "github_pat_" not in cleaned.text()
    assert cleaned.content[1].url == "https://example.com/a.png"
    # 没有命中时原样返回同一个对象（不做无谓复制）
    clean = Item(type="message", role="user", content=[ContentPart(type="text", text="你好")])
    assert redact_item_secrets(clean) is clean


def test_batch_redaction_keeps_order_and_identity():
    items = [
        Item(type="message", role="user", content=[ContentPart(type="text", text=LEAKED_TOKEN)]),
        Item(type="message", role="assistant", content=[ContentPart(type="text", text="好")]),
    ]
    cleaned = redact_items_secrets(items)
    assert [item.role for item in cleaned] == ["user", "assistant"]
    assert "github_pat_" not in cleaned[0].text()
    assert cleaned[1].text() == "好"


def test_code_and_config_values_that_look_like_secrets_are_not_masked():
    """读源码时不能把代码行遮坏：值里有括号/引号/空格、纯数字的都放行。"""
    for text in (
        'password = os.environ.get("E2E_PASSWORD", "")',
        "token = page.goto('/')",
        '"input_cost_per_token": 0.28',
        "PASSWORD_FIELD = 1024",
        "output_cost_per_token: 1.32e-05",
        "input_cost_per_token: 3.0000000000000004e-06",
        "secret_masks = [str(path) for path in paths]",
    ):
        assert redact_secrets(text) == (text, 0), text
    # 真口令（字母 + 数字 + 口令字符集）照遮
    cleaned, hits = redact_secrets("PORTICO_AUTH_PASSWORD=NYM71iPRabc123xyz")
    assert hits == 1 and cleaned == "PORTICO_AUTH_PASSWORD=***"
