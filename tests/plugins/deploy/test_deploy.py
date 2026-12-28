"""ops.deploy：白名单解析、tag 校验、工具调用与失败语义。"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from portico.kernel.plugins import load_manifest

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "ops_deploy"
SCRIPT = REPO_ROOT / "deploy" / "portico-deploy"


def _load_plugin_module():
    spec = importlib.util.spec_from_file_location(
        "portico_ops_deploy", PLUGIN_DIR / "portico_ops_deploy.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _load_script_module():
    loader = importlib.machinery.SourceFileLoader("portico_deploy_script", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture()
def plugin():
    return _load_plugin_module()


def _write_targets(tmp_path: Path, **target) -> Path:
    payload = {
        "targets": {
            "demo": {
                "project_id": "proj_demo",
                "kind": "docker",
                "image": "registry.example/demo",
                "container": "demo",
                "health": "",
                **target,
            }
        }
    }
    path = tmp_path / "targets.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake-deploy"
    path.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_manifest_is_valid():
    manifest = load_manifest(PLUGIN_DIR / "plugin.toml")
    assert manifest.id == "ops.deploy"
    assert manifest.entry == "portico_ops_deploy:Plugin"
    assert "tool_provider" in manifest.provides


def test_tools_require_approval(plugin):
    cfg = plugin.Config(enabled=True, targets_file="/nonexistent")
    tools = {tool.name: tool for tool in plugin.DeployTools(cfg).tools()}
    assert set(tools) == {"deploy_release", "deploy_status", "deploy_rollback"}
    assert all(tool.requires_approval for tool in tools.values())
    assert "tag" in tools["deploy_release"].parameters["properties"]


def test_resolve_target_by_project(plugin, tmp_path):
    path = _write_targets(tmp_path)
    targets = plugin.load_targets(path)
    name, target = plugin.resolve_target(targets, "proj_demo")
    assert name == "demo"
    assert target["container"] == "demo"
    with pytest.raises(plugin.DeployError):
        plugin.resolve_target(targets, "")
    with pytest.raises(plugin.DeployError):
        plugin.resolve_target(targets, "proj_other")


def test_tag_pattern_enforced(plugin, tmp_path):
    path = _write_targets(tmp_path, tag_pattern=r"^v\d+\.\d+\.\d+$")
    targets = plugin.load_targets(path)
    name, target = plugin.resolve_target(targets, "proj_demo")
    assert plugin.check_tag(name, target, " v0.1.24 ") == "v0.1.24"
    for bad in ("0.1.24", "v1.2", "v1.2.3-rc1; rm -rf /", "-v1.2.3"):
        with pytest.raises(plugin.DeployError):
            plugin.check_tag(name, target, bad)


async def test_deploy_release_parses_json(plugin, tmp_path):
    targets = _write_targets(tmp_path)
    script = _write_script(
        tmp_path,
        "import json\n"
        "print(json.dumps({'ok': True, 'target': 'demo', 'tag': 'v0.1.2', 'kind': 'docker',"
        " 'container': 'demo', 'health': 'ok', 'duration_s': 1.2}))",
    )
    cfg = plugin.Config(
        enabled=True, targets_file=str(targets), script=str(script), use_sudo=False, timeout_s=30
    )
    result = await plugin.DeployTools(cfg).execute(
        "deploy_release", {"tag": "v0.1.2"}, context={"project_id": "proj_demo"}
    )
    assert result.meta["tag"] == "v0.1.2"
    assert "已部署 demo v0.1.2" in result.value


async def test_deploy_release_reports_failure(plugin, tmp_path):
    targets = _write_targets(tmp_path)
    script = _write_script(
        tmp_path,
        "import json,sys\n"
        "print(json.dumps({'ok': False, 'error': '健康检查 120s 未通过'}))\n"
        "sys.exit(1)",
    )
    cfg = plugin.Config(
        enabled=True, targets_file=str(targets), script=str(script), use_sudo=False, timeout_s=30
    )
    with pytest.raises(plugin.DeployError, match="健康检查"):
        await plugin.DeployTools(cfg).execute(
            "deploy_release", {"tag": "v0.1.2"}, context={"project_id": "proj_demo"}
        )


async def test_project_not_configured(plugin, tmp_path):
    targets = _write_targets(tmp_path)
    cfg = plugin.Config(
        enabled=True, targets_file=str(targets), script=str(tmp_path / "nope"), use_sudo=False
    )
    with pytest.raises(plugin.DeployError, match="没有配置部署 target"):
        await plugin.DeployTools(cfg).execute(
            "deploy_release", {"tag": "v0.1.2"}, context={"project_id": "proj_other"}
        )


async def test_disabled_tools_refuse(plugin):
    cfg = plugin.Config(enabled=False)
    with pytest.raises(plugin.DeployError, match="未启用"):
        await plugin.DeployTools(cfg).execute(
            "deploy_status", {}, context={"project_id": "proj_demo"}
        )


def test_script_tag_and_version_helpers():
    module = _load_script_module()
    assert module._version_of("v0.1.24") == "0.1.24"
    assert module._version_of("0.1.24") == "0.1.24"
    assert module._tag_from_image("registry/demo:v0.1.24") == "v0.1.24"
    assert module._tag_from_image("registry/demo") == ""
    target = {"tag_pattern": r"^v\d+\.\d+\.\d+$"}
    assert module.check_tag("demo", target, "v1.2.3") == "v1.2.3"
    with pytest.raises(module.DeployFailure):
        module.check_tag("demo", target, "1.2.3")


def test_script_docker_run_argv():
    module = _load_script_module()
    argv = module.docker_run_argv(
        {
            "container": "riscv-sim",
            "ports": ["8876:9876"],
            "volumes": ["data:/data"],
            "env_file": "/etc/sim.env",
            "env": {"A": "1"},
        },
        "registry/riscv_sim:v0.1.24",
    )
    assert argv[:3] == ["docker", "run", "-d"]
    assert "--name" in argv and "riscv-sim" in argv
    assert "--env-file" in argv and "/etc/sim.env" in argv
    assert "-p" in argv and "8876:9876" in argv
    assert "-v" in argv and "data:/data" in argv
    assert argv[-1] == "registry/riscv_sim:v0.1.24"


def test_script_dry_run_does_not_touch_docker(tmp_path, monkeypatch):
    module = _load_script_module()
    target = {
        "kind": "docker",
        "image": "registry/demo",
        "container": "demo",
        "health": "",
        "tag_pattern": r"^v\d+\.\d+\.\d+$",
    }
    config = tmp_path / "deploy.json"
    config.write_text(json.dumps({"targets": {"demo": target}}), encoding="utf-8")
    monkeypatch.setattr(module, "CONFIG_PATH", str(config))

    def _boom(*args, **kwargs):
        raise AssertionError("dry-run 不允许调用 docker")

    monkeypatch.setattr(module, "run", _boom)
    result = module.deploy("demo", "v0.1.2", dry_run=True)
    assert result["dry_run"] is True
    assert result["plan"]["image"] == "registry/demo:v0.1.2"

async def test_deploy_failure_uses_stderr_when_no_json(plugin, tmp_path):
    """脚本没吐 JSON 时不能只报「没有输出」：stderr 才是线索（如 sudo 被 NNP 拒掉）。"""
    targets = _write_targets(tmp_path)
    script = _write_script(
        tmp_path,
        "import sys\n"
        "sys.stderr.write('sudo: The \"no new privileges\" flag is set\n')\n"
        "sys.exit(1)",
    )
    cfg = plugin.Config(
        enabled=True, targets_file=str(targets), script=str(script), use_sudo=False, timeout_s=30
    )
    with pytest.raises(plugin.DeployError, match="no new privileges"):
        await plugin.DeployTools(cfg).execute(
            "deploy_release", {"tag": "v0.1.2"}, context={"project_id": "proj_demo"}
        )


# ---------- release_dir：从 CI 产物建版本目录 ----------


def _add_file(tar: tarfile.TarFile, name: str, body: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(body)
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(body))


def _make_artifact(root: Path, version: str) -> Path:
    out = root / "artifacts" / version
    out.mkdir(parents=True)
    tarball = out / f"portico-release-{version}.tar.gz"
    with tarfile.open(tarball, "w:gz") as tar:
        _add_file(tar, "VERSION", f"{version}\n".encode())
        _add_file(tar, f"portico-{version}-py3-none-any.whl", b"fake wheel")
        _add_file(tar, "dist/index.html", b"<html></html>")
    return tarball


def _fake_run(calls: list[list[str]]):
    """替代真 venv/pip：只把目录结构补齐，避免测试里真的装一遍依赖。"""

    def run(argv, *, timeout=600.0, check=True):
        calls.append(argv)
        args = [str(part) for part in argv]
        if "-m" in args and "venv" in args:
            venv = Path(args[args.index("venv") + 1])
            (venv / "bin").mkdir(parents=True, exist_ok=True)
            (venv / "bin" / "portico").write_text("#!/bin/sh\n", encoding="utf-8")
            (venv / "bin" / "pip").write_text("#!/bin/sh\n", encoding="utf-8")
        if "install" in args:
            # 抓过一次「解包到 staging 后改名、pip 还指着 staging 旧路径」的回归
            assert Path(args[-1]).is_file(), f"wheel 路径不存在：{args[-1]}"
        return subprocess.CompletedProcess(args, 0, "", "")

    return run


def _release_target(root: Path) -> dict:
    return {
        "kind": "release_dir",
        "releases": str(root / "releases"),
        "current": str(root / "current"),
        "service": "zportico",
        "artifacts": str(root / "artifacts"),
        "python": sys.executable,
        "health": "",
        "detach": True,
        "delay_s": 0,
        "self_deploy": True,
        "tag_pattern": r"^v\d+\.\d+\.\d+$",
    }


def test_release_ready_requires_version_venv_and_dist(tmp_path):
    module = _load_script_module()
    version = "0.1.9"
    release = tmp_path / version
    assert module.release_ready(release, version) is False
    (release / "venv" / "bin").mkdir(parents=True)
    (release / "venv" / "bin" / "portico").write_text("", encoding="utf-8")
    (release / "dist").mkdir()
    (release / "dist" / "index.html").write_text("", encoding="utf-8")
    (release / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    assert module.release_ready(release, version) is True
    # 版本对不上（tag 与源码不一致）也不算就绪
    assert module.release_ready(release, "0.2.0") is False


def test_prepare_release_builds_then_reuses(tmp_path, monkeypatch):
    module = _load_script_module()
    version = "0.1.9"
    _make_artifact(tmp_path, version)
    target = _release_target(tmp_path)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path / "state")
    calls: list[list[str]] = []
    monkeypatch.setattr(module, "run", _fake_run(calls))

    first = module.prepare_release("zportico", target, f"v{version}")
    assert first["prepared"] is True
    release = tmp_path / "releases" / version
    assert module.release_ready(release, version) is True
    # 解包 + 建 venv + 装 wheel
    assert any("venv" in call for call in calls)
    assert any("install" in call for call in calls)
    assert not (tmp_path / "releases" / f".staging-{version}").exists()

    second = module.prepare_release("zportico", target, f"v{version}")
    assert second["prepared"] is False
    assert second["reused"] is True
    assert len(calls) == 2  # 复用不再跑 venv/pip


def test_prepare_release_missing_artifact_is_actionable(tmp_path, monkeypatch):
    module = _load_script_module()
    target = _release_target(tmp_path)
    with pytest.raises(module.DeployFailure, match="找不到发布产物"):
        module.prepare_release("zportico", target, "v0.1.9")


def test_prepare_release_cleans_half_built_directory(tmp_path, monkeypatch):
    module = _load_script_module()
    version = "0.1.9"
    _make_artifact(tmp_path, version)
    target = _release_target(tmp_path)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path / "state")
    calls: list[list[str]] = []

    def run(argv, *, timeout=600.0, check=True):
        calls.append([str(part) for part in argv])
        args = [str(part) for part in argv]
        if "-m" in args and "venv" in args:
            venv = Path(args[args.index("venv") + 1])
            (venv / "bin").mkdir(parents=True, exist_ok=True)
            # 不生成 venv/bin/portico，模拟安装不完整
            (venv / "bin" / "pip").write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(module, "run", run)
    with pytest.raises(module.DeployFailure, match="仍不完整"):
        module.prepare_release("zportico", target, f"v{version}")
    assert not (tmp_path / "releases" / version).exists()
    assert not (tmp_path / "releases" / f".staging-{version}").exists()


def test_deploy_release_dir_dry_run_reports_prepare(tmp_path, monkeypatch):
    module = _load_script_module()
    version = "0.1.9"
    _make_artifact(tmp_path, version)
    target = _release_target(tmp_path)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path / "state")

    def _boom(*args, **kwargs):
        raise AssertionError("dry-run 不允许执行任何命令")

    monkeypatch.setattr(module, "run", _boom)
    result = module.deploy_release_dir(
        "zportico", target, f"v{version}", dry_run=True
    )
    assert result["dry_run"] is True
    assert result["plan"]["artifact_exists"] is True
    assert result["plan"]["release_ready"] is False
    assert result["plan"]["will_prepare"] is True


def test_deploy_release_dir_prepares_and_schedules(tmp_path, monkeypatch):
    module = _load_script_module()
    version = "0.1.9"
    _make_artifact(tmp_path, version)
    target = _release_target(tmp_path)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(module, "LOCK_DIR", tmp_path / "locks")
    calls: list[list[str]] = []
    monkeypatch.setattr(module, "run", _fake_run(calls))

    result = module.deploy_release_dir(
        "zportico", target, f"v{version}", dry_run=False
    )
    assert result["ok"] is True
    assert result["scheduled"] is True
    assert result["prepare"]["prepared"] is True
    assert result["self_deploy"] is True
    assert "当前回合可能中断" in result["note"]
    # 只排了 systemd-run，没有在调用进程里直接 restart
    units = [call for call in calls if call[0] == "systemd-run"]
    assert len(units) == 1
    assert "_switch" in units[0]
    assert "zportico" in units[0]
    state = module.read_state("zportico")
    assert state["status"] == "scheduled"


def test_switch_failure_records_rolled_back_state(tmp_path, monkeypatch):
    module = _load_script_module()
    releases = tmp_path / "releases"
    version, previous = "0.1.9", "0.1.8"
    for name in (version, previous):
        release = releases / name
        (release / "venv" / "bin").mkdir(parents=True)
        (release / "venv" / "bin" / "portico").write_text("", encoding="utf-8")
        (release / "dist").mkdir()
        (release / "dist" / "index.html").write_text("", encoding="utf-8")
        (release / "VERSION").write_text(f"{name}\n", encoding="utf-8")
    current = tmp_path / "current"
    current.symlink_to(releases / previous)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path / "state")
    calls: list[list[str]] = []
    monkeypatch.setattr(module, "run", _fake_run(calls))
    results = iter([(False, "health fail"), (True, "ok")])
    monkeypatch.setattr(module, "wait_health", lambda *a, **k: next(results))
    target = {
        "kind": "release_dir",
        "releases": str(releases),
        "current": str(current),
        "service": "zportico",
        "health": "",
    }

    with pytest.raises(module.DeployFailure, match="已切回"):
        module.switch_release("zportico", target, f"v{version}")

    state = module.read_state("zportico")
    assert state["status"] == "rolled_back"
    assert "health fail" in state["error"]
    assert os.path.realpath(current) == os.path.realpath(releases / previous)


def test_status_render_includes_async_failure(plugin):
    text = plugin.DeployTools._render(
        "status",
        "zportico",
        "",
        {
            "state": {
                "tag": "v0.1.9",
                "kind": "release_dir",
                "status": "failed",
                "deployed_at": "2026-12-28T00:00:00+00:00",
                "error": "版本不符：期望 0.1.9，实际 0.1.8",
            },
            "container_status": "current -> /opt/zportico/releases/0.1.8",
            "health": "fail: 版本不符",
        },
    )
    assert "failed" in text
    assert "版本不符" in text
