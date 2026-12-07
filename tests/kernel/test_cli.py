from __future__ import annotations

import json

from helpers import write_plugin

from portico import __version__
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
