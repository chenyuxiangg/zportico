from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from helpers import write_plugin

from portico import __version__
from portico import cli as cli_module
from portico.cli import main

PLUGIN_CODE = "from portico.sdk import PluginBase\n\n\nclass Plugin(PluginBase):\n    pass\n"


def test_cli_version(capsys):
    assert main(["version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_cli_plugin_check_reports_ok(tmp_path, capsys):
    write_plugin(tmp_path / "plugins", "demo.ok", code=PLUGIN_CODE)
    config = tmp_path / "portico.yaml"
    config.write_text(f"root: {tmp_path}\ndata_dir: {tmp_path}/data\n", encoding="utf-8")

    assert main(["plugin", "check", "-c", str(config)]) == 0
    results = json.loads(capsys.readouterr().out)
    assert results == [{"id": "demo.ok", "ok": True, "error": None}]


def test_cli_plugin_check_reports_failure(tmp_path, capsys):
    write_plugin(tmp_path / "plugins", "demo.bad", api="2", code=PLUGIN_CODE)
    config = tmp_path / "portico.yaml"
    config.write_text(f"root: {tmp_path}\ndata_dir: {tmp_path}/data\n", encoding="utf-8")

    assert main(["plugin", "check", "-c", str(config)]) == 1
    results = json.loads(capsys.readouterr().out)
    assert results[0]["ok"] is False
    assert "不兼容" in results[0]["error"]


def test_cli_plugin_list(tmp_path, capsys):
    write_plugin(tmp_path / "plugins", "demo.ok", code=PLUGIN_CODE)
    config = tmp_path / "portico.yaml"
    config.write_text(f"root: {tmp_path}\ndata_dir: {tmp_path}/data\n", encoding="utf-8")

    assert main(["plugin", "list", "-c", str(config)]) == 0
    infos = json.loads(capsys.readouterr().out)
    assert infos[0]["id"] == "demo.ok"
    assert infos[0]["state"] == "validated"


def test_cli_config_before_subcommand_is_not_lost(tmp_path, capsys):
    """-c 放在子命令之前时不能被子解析器的默认值覆盖，否则插件导入路径指向默认目录。"""
    write_plugin(tmp_path / "plugins", "demo.ok", code=PLUGIN_CODE)
    config = tmp_path / "portico.yaml"
    config.write_text(f"root: {tmp_path}\ndata_dir: {tmp_path}/data\n", encoding="utf-8")

    assert main(["-c", str(config), "plugin", "check"]) == 0
    results = json.loads(capsys.readouterr().out)
    assert results == [{"id": "demo.ok", "ok": True, "error": None}]


def test_cli_uses_package_relative_imports():
    """命令行入口必须走包内相对导入，脱离安装路径时也能随包加载。"""
    source = Path(cli_module.__file__).read_text(encoding="utf-8")
    assert "from portico" not in source
    assert "import portico" not in source


METER_CONFIG = """
root: {root}
data_dir: {data}/data
plugins:
{disabled}  meter.sqlite:
    enabled: true
    config:
      db_name: meter.db
      currency: CNY
      price_version: "2026-12-24+tier.1"
      pricing:
        fake/tiered:
          input: 2.0
          output: 8.0
          tiers:
            - when: {{input_gte: 32768}}
              input: 4.0
              output: 16.0
"""


def _plugin_id(manifest: Path) -> str:
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if line.startswith("id ="):
            return line.split("=", 1)[1].strip().strip('"')
    raise AssertionError(f"清单里没有 id：{manifest}")


def _meter_config(tmp_path: Path) -> Path:
    """只启用 meter.sqlite 的配置：其它插件与账单无关，开了只会拖慢 CLI。"""
    repo = Path(cli_module.__file__).resolve().parents[2]
    plugins = repo / "plugins"
    disabled = "".join(
        f'  "{_plugin_id(path)}":\n    enabled: false\n'
        for path in sorted(plugins.glob("*/plugin.toml"))
        if _plugin_id(path) != "meter.sqlite"
    )
    config = tmp_path / "portico.yaml"
    config.write_text(
        METER_CONFIG.format(root=repo, data=tmp_path, plugins=plugins, disabled=disabled),
        encoding="utf-8",
    )
    return config


def _seed_usage(db: Path, rows: list[tuple[str, str, int, float | None]]) -> None:
    """直接往 meter 库里塞历史明细：模拟 P0 落下的账（长输入按基础档算）。"""
    conn = sqlite3.connect(db)
    try:
        with conn:
            for request_id, ts, input_tokens, cost in rows:
                conn.execute(
                    "INSERT INTO usage_events (request_id, ts, provider, model,"
                    " input_tokens, output_tokens, reasoning_tokens, cached_tokens,"
                    " cache_write_tokens, usage_source, cost_usd, cost_currency,"
                    " price_version) VALUES (?, ?, 'fake', 'tiered', ?, 0, 0, 0, 0,"
                    " 'provider', ?, 'CNY', '2026-12-23')",
                    (request_id, ts, input_tokens, cost),
                )
    finally:
        conn.close()


def test_cli_usage_reprice_appends_snapshots(tmp_path, capsys):
    """`portico usage reprice`：按现在的价目表重算，结果进 cost_snapshots。"""
    config = _meter_config(tmp_path)
    # 先起一次内核把库建好（迁移 + 空表），再塞历史账
    assert main(["usage", "reprice", "-c", str(config), "--json"]) == 0
    capsys.readouterr()
    db = tmp_path / "data" / "data" / "meter.db"
    _seed_usage(db, [("r_long", "2026-12-24T02:00:00.000000+00:00", 40000, 0.08)])

    assert main(["usage", "reprice", "-c", str(config), "--dry-run", "--json"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["scanned"] == 1
    assert dry["written"] == 0
    assert dry["delta"] == pytest.approx(40000 * 4.0 / 1e6 - 0.08)

    assert main(["usage", "reprice", "-c", str(config), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["written"] == 1
    assert report["changed"] == 1
    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT cost_usd, price_version FROM cost_snapshots").fetchone()
        original = conn.execute("SELECT cost_usd FROM usage_events").fetchone()
    finally:
        conn.close()
    assert row[0] == pytest.approx(0.16)
    assert row[1] == "2026-12-24+tier.1"
    assert original[0] == pytest.approx(0.08)  # 原账没被改


def test_cli_usage_reprice_prints_a_readable_summary(tmp_path, capsys):
    config = _meter_config(tmp_path)
    assert main(["usage", "reprice", "-c", str(config)]) == 0
    out = capsys.readouterr().out
    assert "价目表版本 2026-12-24+tier.1" in out
    assert "cost_snapshots" in out and "usage_events 未改动" in out



def test_cli_usage_reprice_without_meter_explains_and_fails(tmp_path, capsys):
    """没启用 meter 时明确报错并返回非 0（而不是静默 0 条）。"""
    config = tmp_path / "portico.yaml"
    config.write_text(f"root: {tmp_path}\ndata_dir: {tmp_path}/data\n", encoding="utf-8")
    assert main(["usage", "reprice", "-c", str(config)]) == 1
    err = capsys.readouterr().err
    assert "meter" in err and "reprice" in err
