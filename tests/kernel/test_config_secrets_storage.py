from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest

from portico.kernel.config import KernelConfig, load_config
from portico.kernel.errors import ConfigError, PermissionDenied
from portico.kernel.fs import ScopedFS
from portico.kernel.http import EgressGuard
from portico.kernel.secrets import FileSecretStore, ScopedSecrets, SecretNotConfigured
from portico.kernel.storage import StorageFactory, migrate


def test_env_interpolation(tmp_path, monkeypatch):
    monkeypatch.setenv("PORTICO_TEST_PORT", "9999")
    path = tmp_path / "portico.yaml"
    path.write_text('server: { port: "${env:PORTICO_TEST_PORT}" }', encoding="utf-8")
    assert load_config(path).server.port == 9999


def test_missing_env_raises(tmp_path):
    path = tmp_path / "portico.yaml"
    path.write_text('server: { port: "${env:PORTICO_TEST_MISSING}" }', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_unknown_key_is_rejected(tmp_path):
    path = tmp_path / "portico.yaml"
    path.write_text("unknown_key: 1", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


def test_missing_config_file_returns_defaults(tmp_path):
    cfg = load_config(tmp_path / "nope.yaml")
    assert cfg.server.port == 8787


def test_file_secret_store_roundtrip_and_permissions(tmp_path):
    store = FileSecretStore(tmp_path / "secrets.yaml")
    store.set("OPENAI_API_KEY", "sk-test")
    assert store.get("OPENAI_API_KEY") == "sk-test"
    assert store.names() == ["OPENAI_API_KEY"]
    assert oct((tmp_path / "secrets.yaml").stat().st_mode & 0o777) == "0o600"


def test_file_secret_store_treats_empty_value_as_unset(tmp_path):
    """只写键名或写成空串等于「没配」，不能变成字符串 "None" 混进请求头。"""
    path = tmp_path / "secrets.yaml"
    path.write_text("A: 1\nB:\nC: ''\n", encoding="utf-8")
    store = FileSecretStore(path)
    assert store.get("A") == "1"
    assert store.get("B") is None
    assert store.get("C") is None
    assert store.names() == ["A"]


def test_scoped_secrets_denies_undeclared_names(tmp_path):
    store = FileSecretStore(tmp_path / "secrets.yaml")
    store.set("A", "1")
    scoped = ScopedSecrets(store, {"A"}, plugin_id="p")
    assert scoped.resolve("key=${secret:A}") == "key=1"
    with pytest.raises(PermissionDenied):
        scoped.get("B")
    with pytest.raises(PermissionDenied):
        scoped.resolve("${secret:B}")


def test_file_secret_store_reports_broken_yaml(tmp_path):
    """密钥文件写坏了要说清是哪个文件坏了，而不是抛原始的 YAML 异常。"""
    path = tmp_path / "secrets.yaml"
    path.write_text("BROKEN: [unclosed\n", encoding="utf-8")
    store = FileSecretStore(path)

    with pytest.raises(ConfigError) as exc:
        store.get("A")
    assert "secrets.yaml" in str(exc.value)
    assert "不是合法 YAML" in str(exc.value)


def test_file_secret_store_rereads_when_file_changes(tmp_path):
    """密钥文件改了要能立刻看到，不能一直吃启动时的缓存。"""
    path = tmp_path / "secrets.yaml"
    path.write_text("A: first-key\n", encoding="utf-8")
    store = FileSecretStore(path)
    assert store.get("A") == "first-key"
    path.write_text("A: second-longer-key\n", encoding="utf-8")
    assert store.get("A") == "second-longer-key"


def test_scoped_secrets_distinguish_missing_value_from_undeclared_name(tmp_path):
    """没配值与清单没声明，是两种错误：前者可跳过，后者必须让人看见。"""
    store = FileSecretStore(tmp_path / "secrets.yaml")
    store.set("A", "1")
    # B 声明了但没值；C 连声明都没有
    scoped = ScopedSecrets(store, {"A", "B"}, plugin_id="p")
    with pytest.raises(SecretNotConfigured):
        scoped.resolve("${secret:B}")
    with pytest.raises(PermissionDenied) as exc:
        scoped.get("C")
    assert not isinstance(exc.value, SecretNotConfigured)


def test_scoped_secrets_delete_stays_inside_declaration(tmp_path):
    """凭证删除：只允许删自己声明范围内的名字，越界与读一样拒绝。"""
    store = FileSecretStore(tmp_path / "secrets.yaml")
    store.set("A", "1")
    store.set("B", "2")
    scoped = ScopedSecrets(store, {"A"}, plugin_id="p")
    with pytest.raises(PermissionDenied):
        scoped.delete("B")
    assert store.get("B") == "2"
    scoped.delete("A")
    assert store.get("A") is None
    assert store.names() == ["B"]


def test_scoped_fs_limits_to_declared_roots(tmp_path):
    fs = ScopedFS(data_dir=tmp_path, read=[Path("allowed")], write=[Path("allowed")], plugin_id="p")
    fs.write_text("allowed/a.txt", "x")
    assert fs.read_text("allowed/a.txt") == "x"
    with pytest.raises(PermissionDenied):
        fs.read_text("other/a.txt")
    with pytest.raises(PermissionDenied):
        fs.write_text("../escape.txt", "x")


async def test_egress_guard_blocks_unlisted_host():
    inner = httpx.MockTransport(lambda request: httpx.Response(200, text="ok"))
    guard = EgressGuard(["api.openai.com", "*.anthropic.com"], plugin_id="p", inner=inner)
    async with httpx.AsyncClient(transport=guard) as client:
        assert (await client.get("https://api.openai.com/v1")).status_code == 200
        assert (await client.get("https://api.anthropic.com/v1")).status_code == 200
        with pytest.raises(PermissionDenied):
            await client.get("https://evil.example.com/")


def test_sqlite_wal_and_idempotent_migrations(tmp_path):
    factory = StorageFactory(KernelConfig(data_dir=tmp_path))
    conn = factory.sqlite()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_init.sql").write_text("CREATE TABLE t (id INTEGER PRIMARY KEY);", encoding="utf-8")
    (migrations / "002_more.sql").write_text("-- 注释\nCREATE TABLE u (id INTEGER PRIMARY KEY);", encoding="utf-8")

    assert migrate(conn, "demo", migrations) == ["001_init", "002_more"]
    assert migrate(conn, "demo", migrations) == []
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"t", "u", "_portico_migrations"} <= tables
    assert os.path.exists(factory.sqlite_path())
