"""契约测试：配置平面（`kernel/settings.py`）。

钉住四条底线：

1. 写进去的一定能读回来（用真实的读取路径复核）；
2. 校验不过时原文件**字节不变**，也不留临时文件；
3. 密钥文件始终 0600，且快照里永远不回显密钥值；
4. 备份只在真的落盘前产生。
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from portico.kernel.config import load_config
from portico.kernel.registry import ModelRegistry
from portico.kernel.secrets import FileSecretStore
from portico.kernel.settings import SettingsError, SettingsWriter

CONFIG = """\
# 手写注释：写配置会把它冲掉，备份里留着
root: {root}
data_dir: {root}/data
server:
  port: 8787
plugins:
  llm.litellm:
    config:
      timeout_s: 120
vendors:
  - provider: zhipu
    name: 智谱
    base_url: https://open.bigmodel.cn/api/paas/v4
    key: ${{secret:ZHIPUAI_API_KEY}}
"""

MODELS = """\
# 手写注释
models:
  smart:
    - { provider: zhipu, model: glm-4.7, priority: 1 }
routing:
  default: smart
"""


@pytest.fixture
def writer(tmp_path: Path) -> SettingsWriter:
    config_path = tmp_path / "portico.yaml"
    config_path.write_text(CONFIG.format(root=tmp_path), encoding="utf-8")
    models_path = tmp_path / "models.yaml"
    models_path.write_text(MODELS, encoding="utf-8")
    store = FileSecretStore(tmp_path / "secrets.yaml")
    return SettingsWriter(
        config_path=config_path,
        models_path=models_path,
        secrets=store,
        secrets_path=tmp_path / "secrets.yaml",
        budgets_path=tmp_path / "budgets.yaml",
    )


def _vendors(writer: SettingsWriter) -> list[dict]:
    return [v.model_dump() for v in load_config(writer._config_path).vendors]


def test_server_shutdown_timeout_is_bounded_by_default(writer: SettingsWriter) -> None:
    """默认必须有界：SSE 长连接不能把 SIGTERM 拖到 systemd 的 90s 强杀。"""

    config = load_config(writer._config_path)
    assert config.server.shutdown_timeout_s == 10.0


# ---------- 厂商表 ----------


def test_write_vendors_round_trips_and_keeps_other_sections(writer: SettingsWriter) -> None:
    result = writer.write_vendors(
        [
            {
                "provider": "zhipu",
                "name": "智谱 GLM",
                "base_url": "https://open.bigmodel.cn/api/paas/v4",
                "key": "${secret:ZHIPUAI_API_KEY}",
                "extra_models": ["glm-4"],
            },
            {"provider": "deepseek", "base_url": "https://api.deepseek.com"},
        ]
    )
    assert result.changed is True
    assert result.backup is not None and result.backup.exists()

    config = load_config(writer._config_path)
    assert [v.provider for v in config.vendors] == ["zhipu", "deepseek"]
    assert config.vendors[0].extra_models == ["glm-4"]
    # 没被改的段必须原样留着
    assert config.server.port == 8787
    assert config.plugins["llm.litellm"].config["timeout_s"] == 120


def test_write_vendors_backs_up_the_previous_file(writer: SettingsWriter) -> None:
    before = writer._config_path.read_text(encoding="utf-8")
    writer.write_vendors([{"provider": "kimi", "base_url": "https://api.moonshot.cn/v1"}])
    assert writer._config_path.with_name("portico.yaml.bak").read_text(encoding="utf-8") == before


def test_write_vendors_loses_comments_by_design(writer: SettingsWriter) -> None:
    """pyyaml 回写会冲掉注释：这是选定的策略，备份里留着原文。"""
    writer.write_vendors([{"provider": "kimi", "base_url": "https://api.moonshot.cn/v1"}])
    assert "手写注释" not in writer._config_path.read_text(encoding="utf-8")
    assert "手写注释" in writer._config_path.with_name("portico.yaml.bak").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    "vendors",
    [
        pytest.param([{"provider": "zhipu"}], id="缺 base_url"),
        pytest.param(
            [{"provider": "zhipu", "base_url": "https://x", "key": "sk-plaintext"}],
            id="明文密钥",
        ),
        pytest.param(
            [
                {"provider": "zhipu", "base_url": "https://x"},
                {"provider": "zhipu", "base_url": "https://y"},
            ],
            id="provider 重复",
        ),
        pytest.param([{"provider": "zhipu", "base_url": "https://x", "unknown": 1}], id="未知字段"),
    ],
)
def test_invalid_vendors_leave_the_file_untouched(writer: SettingsWriter, vendors: list) -> None:
    before = writer._config_path.read_bytes()
    with pytest.raises(SettingsError):
        writer.write_vendors(vendors)
    assert writer._config_path.read_bytes() == before
    assert not writer._config_path.with_name("portico.yaml.bak").exists()
    assert not list(writer._config_path.parent.glob("*.staged"))


def test_write_vendors_accepts_an_empty_list(writer: SettingsWriter) -> None:
    """清空厂商表是合法操作（之后所有厂商都没密钥，目录会空）。"""
    writer.write_vendors([])
    assert _vendors(writer) == []


# ---------- 模型注册表 ----------


def test_write_models_round_trips(writer: SettingsWriter) -> None:
    writer.write_models(
        {
            "smart": [
                {"provider": "zhipu", "model": "glm-4.7", "priority": 1},
                {"provider": "deepseek", "model": "deepseek-chat", "priority": 2},
            ],
            "fast": [{"provider": "zhipu", "model": "glm-4.7-flash"}],
        },
        routing={"default": "fast"},
    )
    registry = ModelRegistry(writer._models_path)
    registry.load()
    assert registry.aliases() == ["fast", "smart"]
    assert [d.model for d in registry.deployments("smart")] == ["glm-4.7", "deepseek-chat"]
    assert registry.routing().default == "fast"


def test_write_models_keeps_compaction_window(writer: SettingsWriter) -> None:
    """model_caps 的 compaction_window 不能被写设置时丢掉。"""
    writer.write_models(
        {"smart": [{"provider": "zhipu", "model": "glm-5.3-flash", "priority": 1}]},
        model_caps={
            "zhipu/glm-5.3-flash": {
                "context_window": 1_000_000,
                "compaction_window": 131_072,
            }
        },
    )
    registry = ModelRegistry(writer._models_path)
    registry.load()
    [deployment] = registry.resolve("smart")
    caps = deployment.caps
    assert caps is not None
    assert caps.compaction_window == 131_072


def test_write_models_keeps_routing_when_not_given(writer: SettingsWriter) -> None:
    writer.write_models({"only": [{"provider": "zhipu", "model": "glm-4.7"}]})
    registry = ModelRegistry(writer._models_path)
    registry.load()
    assert registry.routing().default == "smart"


@pytest.mark.parametrize(
    "models",
    [
        pytest.param({"smart": []}, id="空部署列表"),
        pytest.param({"smart": [{"provider": "zhipu"}]}, id="缺 model"),
        pytest.param({"": [{"provider": "zhipu", "model": "glm-4.7"}]}, id="空别名"),
    ],
)
def test_invalid_models_leave_the_file_untouched(writer: SettingsWriter, models: dict) -> None:
    before = writer._models_path.read_bytes()
    with pytest.raises(SettingsError):
        writer.write_models(models)
    assert writer._models_path.read_bytes() == before
    assert not writer._models_path.with_name("models.yaml.bak").exists()


# ---------- 密钥 ----------


def test_write_secret_is_0600_and_readable(writer: SettingsWriter) -> None:
    writer.write_secret("ZHIPUAI_API_KEY", "sk-secret-value")
    mode = stat.S_IMODE(writer._secrets_path.stat().st_mode)
    assert mode == 0o600
    assert writer._secrets.get("ZHIPUAI_API_KEY") == "sk-secret-value"


def test_write_secret_leaves_no_backup(writer: SettingsWriter) -> None:
    """备份会把密钥复制到另一个文件，多一个泄露面。"""
    writer.write_secret("A_KEY", "sk-1")
    assert not writer._secrets_path.with_name("secrets.yaml.bak").exists()


def test_delete_secret_removes_it(writer: SettingsWriter) -> None:
    writer.write_secret("A_KEY", "sk-1")
    writer.delete_secret("A_KEY")
    assert writer._secrets.get("A_KEY") is None
    assert writer._secrets.names() == []


@pytest.mark.parametrize("name", ["1BAD", "has-dash", "has space", ""])
def test_invalid_secret_names_are_rejected(writer: SettingsWriter, name: str) -> None:
    with pytest.raises(SettingsError):
        writer.write_secret(name, "sk-1")


def test_empty_secret_value_is_rejected(writer: SettingsWriter) -> None:
    with pytest.raises(SettingsError):
        writer.write_secret("A_KEY", "   ")


def test_secret_survives_a_failed_write(writer: SettingsWriter) -> None:
    """写新密钥不能把已有的密钥弄丢（原子写）。"""
    writer.write_secret("KEEP", "sk-keep")
    with pytest.raises(SettingsError):
        writer.write_secret("BAD NAME", "sk-x")
    assert writer._secrets.get("KEEP") == "sk-keep"


# ---------- 快照（脱敏） ----------


def test_snapshot_never_echoes_secret_values(writer: SettingsWriter) -> None:
    writer.write_secret("ZHIPUAI_API_KEY", "sk-super-secret")
    snapshot = writer.snapshot()
    assert "sk-super-secret" not in str(snapshot)
    assert [s["name"] for s in snapshot["secrets"]] == ["ZHIPUAI_API_KEY"]
    assert snapshot["vendors"][0]["key"] == "${secret:ZHIPUAI_API_KEY}"
    assert snapshot["vendors"][0]["key_configured"] is True


def test_snapshot_reports_unconfigured_vendor_keys(writer: SettingsWriter) -> None:
    snapshot = writer.snapshot()
    assert snapshot["vendors"][0]["key_configured"] is False


def test_snapshot_shows_models_and_routing(writer: SettingsWriter) -> None:
    snapshot = writer.snapshot()
    assert snapshot["models"]["smart"][0]["model"] == "glm-4.7"
    assert snapshot["routing"]["default"] == "smart"


# ---------- 坏文件 ----------


def test_broken_yaml_is_reported_and_nothing_is_written(tmp_path: Path) -> None:
    config_path = tmp_path / "portico.yaml"
    config_path.write_text("vendors: [unclosed\n", encoding="utf-8")
    writer = SettingsWriter(
        config_path=config_path,
        models_path=None,
        secrets=FileSecretStore(tmp_path / "secrets.yaml"),
        secrets_path=tmp_path / "secrets.yaml",
    )
    before = config_path.read_bytes()
    with pytest.raises(SettingsError):
        writer.write_vendors([{"provider": "zhipu", "base_url": "https://x"}])
    assert config_path.read_bytes() == before


def test_no_staged_files_are_left_behind(writer: SettingsWriter) -> None:
    writer.write_vendors([{"provider": "zhipu", "base_url": "https://x"}])
    writer.write_models({"smart": [{"provider": "zhipu", "model": "glm-4.7"}]})
    leftovers = [p.name for p in writer._config_path.parent.iterdir() if p.suffix in {".staged", ".tmp"}]
    assert leftovers == []


# ---------- priority 范围 ----------


def test_priority_out_of_range_is_rejected(writer: SettingsWriter) -> None:
    before = writer._models_path.read_bytes()
    with pytest.raises(SettingsError) as excinfo:
        writer.write_models({"smart": [{"provider": "zhipu", "model": "glm-4.7", "priority": -1}]})
    assert "priority" in str(excinfo.value)
    assert writer._models_path.read_bytes() == before


def test_priority_above_max_is_rejected(writer: SettingsWriter) -> None:
    with pytest.raises(SettingsError):
        writer.write_models(
            {"smart": [{"provider": "zhipu", "model": "glm-4.7", "priority": 10_000_000}]}
        )


def test_priority_bounds_are_accepted(writer: SettingsWriter) -> None:
    writer.write_models(
        {
            "smart": [
                {"provider": "zhipu", "model": "glm-4.7", "priority": 0},
                {"provider": "zhipu", "model": "glm-4.6", "priority": 1_000_000},
            ]
        }
    )
    registry = ModelRegistry(writer._models_path)
    registry.load()
    described = registry.describe()
    assert [d["priority"] for d in described["aliases"]["smart"]] == [0, 1_000_000]


# ---------- 原文预览 ----------


def test_raw_returns_the_file_text_with_comments(writer: SettingsWriter) -> None:
    raw = writer.raw("config")
    assert raw["exists"] is True
    assert raw["path"] == str(writer._config_path)
    assert "手写注释" in raw["text"]
    assert "${secret:ZHIPUAI_API_KEY}" in raw["text"]


def test_raw_keeps_secret_references_but_hides_plaintext(tmp_path: Path) -> None:
    config_path = tmp_path / "portico.yaml"
    config_path.write_text(
        "root: /x\n"
        "vendors:\n"
        "  - provider: zhipu\n"
        "    key: sk-plaintext-leak\n"
        "  - { provider: deepseek, key: ${secret:DEEPSEEK_API_KEY} }\n"
        "plugins:\n"
        "  llm.litellm:\n"
        "    config:\n"
        "      api_keys:\n"
        "        openai: sk-another-leak\n"
        "secrets_backend: file\n",
        encoding="utf-8",
    )
    writer = SettingsWriter(
        config_path=config_path,
        models_path=None,
        secrets=FileSecretStore(tmp_path / "secrets.yaml"),
        secrets_path=tmp_path / "secrets.yaml",
    )

    raw = writer.raw("config")

    assert "sk-plaintext-leak" not in raw["text"]
    assert "sk-another-leak" not in raw["text"]
    assert "${secret:DEEPSEEK_API_KEY}" in raw["text"]
    assert raw["redacted"] == 2
    # 非密钥的键名不能被误伤
    assert "secrets_backend: file" in raw["text"]


def test_raw_rejects_anything_but_config_and_models(writer: SettingsWriter) -> None:
    for which in ("secrets", "secrets.yaml", "", "../portico.yaml"):
        with pytest.raises(SettingsError):
            writer.raw(which)


def test_raw_reports_missing_file(writer: SettingsWriter) -> None:
    writer._models_path.unlink()
    raw = writer.raw("models")
    assert raw["exists"] is False
    assert raw["text"] == ""


# ---------- agent 段 ----------


def _agent_payload(tmp_path: Path) -> dict:
    return {
        "allowed_roots": [str(tmp_path)],
        "default_workspace": str(tmp_path),
        "worktrees_root": ".ade/worktrees",
        "allow_bash_sandbox": True,
    }


def test_write_agent_round_trips_and_keeps_vendors(writer: SettingsWriter, tmp_path: Path) -> None:
    writer.write_agent(_agent_payload(tmp_path))
    config = writer._load_config()
    assert config.agent.allowed_roots == [str(tmp_path)]
    # 其它段不动
    assert config.vendors, "厂商表应保留"
    raw = writer._read_yaml(writer._config_path)
    assert "agent" in raw and "vendors" in raw


def test_write_agent_backs_up(writer: SettingsWriter, tmp_path: Path) -> None:
    before = writer._config_path.read_text(encoding="utf-8")
    writer.write_agent(_agent_payload(tmp_path))
    assert writer._config_path.with_name("portico.yaml.bak").read_text(encoding="utf-8") == before


def test_write_agent_rejects_missing_allowed_root(writer: SettingsWriter, tmp_path: Path) -> None:
    payload = _agent_payload(tmp_path)
    payload["allowed_roots"] = [str(tmp_path / "nope")]
    with pytest.raises(SettingsError, match="不存在"):
        writer.write_agent(payload)


def test_write_agent_rejects_default_outside_roots(writer: SettingsWriter, tmp_path: Path) -> None:
    payload = _agent_payload(tmp_path)
    payload["default_workspace"] = "/etc"
    with pytest.raises(SettingsError, match="allowed_roots"):
        writer.write_agent(payload)


def test_write_agent_rejects_bad_worktrees_root(writer: SettingsWriter, tmp_path: Path) -> None:
    payload = _agent_payload(tmp_path)
    payload["worktrees_root"] = "../escape"
    with pytest.raises(SettingsError, match="worktrees_root"):
        writer.write_agent(payload)


def test_write_agent_invalid_does_not_touch_file(writer: SettingsWriter, tmp_path: Path) -> None:
    before = writer._config_path.read_bytes()
    payload = _agent_payload(tmp_path)
    payload["max_turn_input_tokens"] = -1
    with pytest.raises(SettingsError):
        writer.write_agent(payload)
    assert writer._config_path.read_bytes() == before


def test_write_agent_bash_sandbox_round_trip(writer: SettingsWriter, tmp_path: Path) -> None:
    payload = _agent_payload(tmp_path) | {"bash_sandbox": "bwrap"}
    writer.write_agent(payload)
    assert writer._load_config().agent.bash_sandbox == "bwrap"


def test_write_agent_rejects_unknown_bash_sandbox(writer: SettingsWriter, tmp_path: Path) -> None:
    from portico.kernel.settings import SettingsError

    with pytest.raises(SettingsError):
        writer.write_agent(_agent_payload(tmp_path) | {"bash_sandbox": "nsjail"})


def test_agent_deliverable_extensions_default_is_document_suffixes(tmp_path: Path) -> None:
    """不写这一项时默认收文档类九种后缀（顺序即界面展示顺序）。"""
    from portico.kernel.config import DEFAULT_DELIVERABLE_EXTENSIONS, AgentConfig

    agent = AgentConfig.model_validate({"allowed_roots": [str(tmp_path)]})
    assert agent.deliverable_extensions == [
        ".html",
        ".docx",
        ".doc",
        ".ppt",
        ".pptx",
        ".md",
        ".xlsx",
        ".xls",
        ".svg",
    ]
    # 默认值不可变：拿到的是副本，改它不能污染下一次实例化。
    agent.deliverable_extensions.append(".txt")
    assert list(DEFAULT_DELIVERABLE_EXTENSIONS)[0] == ".html"
    assert ".txt" not in AgentConfig.model_validate(
        {"allowed_roots": [str(tmp_path)]}
    ).deliverable_extensions


def test_write_agent_normalizes_deliverable_extensions(writer: SettingsWriter, tmp_path: Path) -> None:
    """`PDF` / `.md` / 空串 / 重复项 → 规范化后落盘，读回还是一样的列表。"""
    payload = _agent_payload(tmp_path) | {
        "deliverable_extensions": ["PDF", ".md", " .Md ", "", ".pdf"]
    }
    writer.write_agent(payload)
    agent = writer._load_config().agent
    assert agent.deliverable_extensions == [".pdf", ".md"]
    raw = writer._read_yaml(writer._config_path)
    assert raw["agent"]["deliverable_extensions"] == [".pdf", ".md"]


def test_write_agent_allows_empty_deliverable_extensions(writer: SettingsWriter, tmp_path: Path) -> None:
    """空列表 = 不按后缀过滤，是合法配置（用户可能就是想把落盘的文件全列出来）。"""
    writer.write_agent(_agent_payload(tmp_path) | {"deliverable_extensions": []})
    assert writer._load_config().agent.deliverable_extensions == []


@pytest.mark.parametrize("bad", ["*.md", "docs/md", ".", "a b", "md*"])
def test_write_agent_rejects_glob_like_extensions(
    writer: SettingsWriter, tmp_path: Path, bad: str
) -> None:
    """后缀是白名单不是 glob：通配符、路径分隔符、纯点都拒绝，且文件不动。"""
    before = writer._config_path.read_bytes()
    with pytest.raises(SettingsError, match="deliverable_extensions|非法"):
        writer.write_agent(_agent_payload(tmp_path) | {"deliverable_extensions": [bad]})
    assert writer._config_path.read_bytes() == before


def test_agent_config_ignores_removed_max_rounds(tmp_path: Path) -> None:
    """max_rounds 已移除：旧配置里还留着它时不能报错（升级后线上起不来最糟）。"""
    from portico.kernel.config import AgentConfig

    agent = AgentConfig.model_validate({"allowed_roots": [str(tmp_path)], "max_rounds": 60})
    assert not hasattr(agent, "max_rounds")
    assert not hasattr(agent, "continue_on_stop")


def test_agent_config_ignores_removed_gate_and_self_dev(tmp_path: Path) -> None:
    """质量门与 self_dev 已移除：线上旧配置里还留着这些键时不能报错。"""
    from portico.kernel.config import AgentConfig

    agent = AgentConfig.model_validate(
        {
            "allowed_roots": [str(tmp_path)],
            "quality_gate_commands": [{"name": "pytest", "command": "pytest -q"}],
            "quality_gate_timeout_s": 300,
            "self_dev": False,
            "self_dev_repo": "git@github.com:x/y.git",
        }
    )
    for field in ("quality_gate_commands", "quality_gate_timeout_s", "self_dev", "self_dev_repo"):
        assert not hasattr(agent, field)


def test_agent_config_ignores_removed_stall_watchdog(tmp_path: Path) -> None:
    """停滞看门狗已整体移除：旧配置里留着阈值时不能报错，也不能再生效。"""
    from portico.kernel.config import AgentConfig

    agent = AgentConfig.model_validate(
        {
            "allowed_roots": [str(tmp_path)],
            "stall_reminder_rounds": 12,
            "stall_stop_rounds": 24,
        }
    )
    for field in ("stall_reminder_rounds", "stall_stop_rounds"):
        assert not hasattr(agent, field)


def test_agent_config_ignores_removed_no_progress_stop(tmp_path: Path) -> None:
    """无进展熔断已降级为提醒：旧配置里留着 stop 阈值时不能报错，也不能再生效。"""
    from portico.kernel.config import AgentConfig

    agent = AgentConfig.model_validate(
        {
            "allowed_roots": [str(tmp_path)],
            "no_progress_stop_rounds": 40,
        }
    )
    assert not hasattr(agent, "no_progress_stop_rounds")
    # 同一段里其它提醒阈值照常生效。
    assert agent.no_progress_nudge_rounds == 6


# ---------- 价目表（budgets.yaml） ----------


def _pricing(**overrides) -> dict:
    row = {"input": 2.0, "output": 8.0, "cached_read": 0.4, "cached_write": 0.0}
    row.update(overrides)
    return {"zhipu/glm-4.7": row}


def test_write_pricing_creates_budgets_file_and_round_trips(writer: SettingsWriter) -> None:
    """原来没有 budgets.yaml：写价要能把它建出来，并带上版本键。"""
    assert not writer._budgets_path.exists()
    result = writer.write_pricing(_pricing(), version="2026-12-25")
    assert result.changed is True
    assert result.path == writer._budgets_path
    assert writer._budgets_path.exists()

    raw = writer._read_yaml(writer._budgets_path)
    assert raw["pricing_version"] == "2026-12-25"
    assert raw["pricing"]["zhipu/glm-4.7"]["output"] == 8.0
    # 读回：界面拿的是「这份部署改了什么」，不合并内置表
    assert writer.budgets_pricing()["pricing"] == _pricing()


def test_write_pricing_keeps_unrelated_budgets_keys(writer: SettingsWriter) -> None:
    """budgets.yaml 里还有别人的段（预算）：写价不能把它们冲掉。"""
    writer._budgets_path.write_text(
        "limits:\n  daily_cost: 20\npricing_version: '2026-12-01'\n", encoding="utf-8"
    )
    writer.write_pricing(_pricing(), version="2026-12-25")
    raw = writer._read_yaml(writer._budgets_path)
    assert raw["limits"] == {"daily_cost": 20}
    assert raw["pricing_version"] == "2026-12-25"


def test_write_pricing_backs_up_previous_file(writer: SettingsWriter) -> None:
    writer.write_pricing(_pricing(), version="2026-12-25")
    result = writer.write_pricing(_pricing(output=9.0), version="2026-12-26")
    assert result.backup is not None and result.backup.exists()
    assert "output: 8.0" in result.backup.read_text(encoding="utf-8")


def test_write_pricing_refuses_same_version_with_new_rates(writer: SettingsWriter) -> None:
    """同版本号配两套价 → 快照撞唯一键、历史也复现不出，必须拒绝且文件不动。"""
    writer.write_pricing(_pricing(), version="2026-12-25")
    before = writer._budgets_path.read_bytes()
    with pytest.raises(SettingsError, match="pricing_version"):
        writer.write_pricing(_pricing(output=9.0), version="2026-12-25")
    assert writer._budgets_path.read_bytes() == before


def test_write_pricing_allows_same_version_when_nothing_changed(writer: SettingsWriter) -> None:
    """没改动就是幂等的：changed=False，也不产生备份。"""
    writer.write_pricing(_pricing(), version="2026-12-25")
    again = writer.write_pricing(_pricing(), version="2026-12-25")
    assert again.changed is False
    assert again.backup is None


def test_write_pricing_requires_new_tier_version_for_rules(writer: SettingsWriter) -> None:
    """改 tiers 不换 tier_version：等于换了算法还挂同一个 price_version。"""
    base = _pricing()
    tiered = _pricing(tiers=[{"when": {"input_gte": 32768}, "output": 16.0}])
    writer.write_pricing(base, version="2026-12-25")
    before = writer._budgets_path.read_bytes()
    with pytest.raises(SettingsError, match="tier"):
        writer.write_pricing(tiered, version="2026-12-25")
    assert writer._budgets_path.read_bytes() == before

    result = writer.write_pricing(tiered, version="2026-12-25", tier_version="tier.1")
    assert result.changed is True
    assert writer._read_yaml(writer._budgets_path)["pricing_tier_version"] == "tier.1"


def test_write_pricing_requires_version_when_creating(writer: SettingsWriter) -> None:
    with pytest.raises(SettingsError, match="pricing_version"):
        writer.write_pricing(_pricing())


@pytest.mark.parametrize(
    "bad, message",
    [
        ({"no-slash": {"input": 1.0}}, "provider/model"),
        ({"fake/x": {"input": -1.0}}, "不能是负数"),
        ({"fake/x": {"input": "1.0"}}, "必须是数字"),
        ({"fake/x": {"unknown_rate": 1.0}}, "不认识的字段"),
        ({"fake/x": {}}, "至少要写"),
        ({"fake/x": {"input": 1.0, "tiers": [{"when": {"nope": 1}, "output": 2.0}]}}, "只认"),
        ({"fake/x": {"input": 1.0, "peak": {"factor": 1.0, "windows": ["09:00-12:00"]}}}, "大于 1"),
        (
            {"fake/x": {"input": 1.0, "peak": {"factor": 2.0, "windows": ["12:00-09:00"]}}},
            "终点必须晚于起点",
        ),
        (
            {
                "fake/x": {
                    "input": 1.0,
                    "peak": {"factor": 2.0, "timezone": "Nowhere/Nothing", "windows": ["09:00-12:00"]},
                }
            },
            "时区",
        ),
        (
            {"fake/x": {"input": 1.0, "peak": {"factor": 2.0, "windows": ["09:00-12:00"], "weekdays": [0]}}},
            "1–7",
        ),
    ],
)
def test_write_pricing_rejects_bad_rows(
    writer: SettingsWriter, bad: dict, message: str
) -> None:
    """写侧必须苛刻：这些形状读侧能忍，但写进钱的计算里就是静默错账。"""
    with pytest.raises(SettingsError, match=message):
        writer.write_pricing(bad, version="2026-12-25")


def test_write_pricing_clears_overrides_when_empty(writer: SettingsWriter) -> None:
    writer.write_pricing(_pricing(), version="2026-12-25")
    result = writer.write_pricing({})
    assert result.changed is True
    raw = writer._read_yaml(writer._budgets_path)
    assert "pricing" not in raw
    assert "pricing_version" not in raw


def test_raw_can_preview_budgets(writer: SettingsWriter) -> None:
    """原文预览要能看 budgets.yaml：写回会冲掉注释，先让人看见原样。"""
    assert writer.raw("budgets")["exists"] is False
    writer._budgets_path.write_text("# 手写注释\npricing: {}\n", encoding="utf-8")
    body = writer.raw("budgets")
    assert body["exists"] is True
    assert "手写注释" in body["text"]
    assert body["path"] == str(writer._budgets_path)


def test_budgets_path_defaults_next_to_config(tmp_path: Path) -> None:
    """没配 budgets_file 时落在配置文件同目录：设置页写价与 meter 读价认同一个文件。"""
    from portico.kernel.config import KernelConfig

    config = KernelConfig(root=tmp_path, data_dir=tmp_path / "data", source_path=tmp_path / "portico.yaml")
    assert config.budgets_path == tmp_path / "budgets.yaml"

    explicit = KernelConfig(
        root=tmp_path,
        data_dir=tmp_path / "data",
        source_path=tmp_path / "portico.yaml",
        budgets_file=tmp_path / "conf" / "budget.yaml",
    )
    assert explicit.budgets_path == tmp_path / "conf" / "budget.yaml"

    # 连配置文件位置都没有：不猜路径（写进没人读的地方比不写更糟）
    assert KernelConfig(root=tmp_path, data_dir=tmp_path / "data").budgets_path is None


def test_write_agent_rejects_negative_round_budget(writer: SettingsWriter, tmp_path: Path) -> None:
    payload = _agent_payload(tmp_path) | {"max_turn_rounds": -3}
    with pytest.raises(SettingsError, match="max_turn_rounds"):
        writer.write_agent(payload)


def test_write_agent_round_budget_round_trip(writer: SettingsWriter, tmp_path: Path) -> None:
    payload = _agent_payload(tmp_path) | {"max_turn_rounds": 300}
    writer.write_agent(payload)
    assert writer._load_config().agent.max_turn_rounds == 300
