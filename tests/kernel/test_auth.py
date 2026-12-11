"""登录鉴权的签名/过期语义。"""

from __future__ import annotations

from portico.kernel import auth


def test_issue_and_verify_session(monkeypatch):
    monkeypatch.setenv("PORTICO_AUTH_PASSWORD", "s3cret")
    token, max_age = auth.issue_session()
    assert max_age == int(auth.DEFAULT_SESSION_HOURS * 3600)
    assert auth.verify_session(token)
    assert auth.verify_session(token, "s3cret")
    assert not auth.verify_session(token, "wrong")
    assert not auth.verify_session("garbage")
    assert not auth.verify_session(None)


def test_expired_session_is_rejected(monkeypatch):
    monkeypatch.setenv("PORTICO_AUTH_PASSWORD", "s3cret")
    monkeypatch.setattr(auth.time, "time", lambda: 1_000_000)
    token, _ = auth.issue_session()
    monkeypatch.setattr(auth.time, "time", lambda: 1_000_000 + 25 * 3600)
    assert not auth.verify_session(token)


def test_tampered_signature_is_rejected(monkeypatch):
    monkeypatch.setenv("PORTICO_AUTH_PASSWORD", "s3cret")
    token, _ = auth.issue_session()
    expiry, _, signature = token.partition(".")
    flipped = "0" if signature[0] != "0" else "1"
    assert not auth.verify_session(f"{expiry}.{flipped}{signature[1:]}")


def test_auth_disabled_without_password(monkeypatch):
    monkeypatch.delenv("PORTICO_AUTH_PASSWORD", raising=False)
    assert not auth.auth_enabled()
    assert auth.issue_session("whatever")[1] > 0
