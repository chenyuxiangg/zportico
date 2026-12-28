"""项目共享环境区：清单/适配器/布局/attach/build 的纯逻辑测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from portico.kernel.envs import EnvError, ProjectEnvService
from portico.kernel.envs.adapters import build_plan
from portico.kernel.envs.manifest import fingerprint, parse_manifest


def _agent(tmp_path: Path, **overrides):
    values = dict(
        allowed_roots=[str(tmp_path)],
        env_mode="shared",
        env_root=str(tmp_path / "envs"),
        env_cache_root=str(tmp_path / "cache"),
        env_toolchain_root="",
        env_python_bin="",
        env_node_bin="",
        env_keep_generations=3,
        env_step_requires_approval=False,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


MANIFEST = """
[[link]]
target = "vendor/sdk"
source = "deps/setup/current"

[[step]]
name = "setup"
run = "echo setup"
cwd = "{gen}"
fingerprint = ["README.md"]
smoke = "test -f marker"
"""


def _fake_runner(code: int = 0, output: str = "ok", calls: list | None = None):
    def runner(command, *, cwd, env, extra_write=None, network=None, timeout_s=900.0):
        if calls is not None:
            calls.append((command, str(cwd), dict(env), list(extra_write or []), network))
        return code, output

    return runner


# ---------- manifest ----------


def test_manifest_rejects_paths_urls_and_escapes() -> None:
    with pytest.raises(EnvError):
        parse_manifest('[toolchain]\npython = "/usr/bin/python3"\n')
    with pytest.raises(EnvError):
        parse_manifest('[toolchain]\npython = "https://example.com/python"\n')
    with pytest.raises(EnvError):
        parse_manifest('[[link]]\ntarget = "../etc"\nsource = "x"\n')
    with pytest.raises(EnvError):
        parse_manifest('[[link]]\ntarget = ".venv"\nsource = "/abs"\n')


def test_manifest_parses_env_paths_and_steps() -> None:
    manifest = parse_manifest(
        """
[toolchain]
python = "3.13.18"
[env]
PYTHONPATH = "{worktree}/src"
[path]
prepend = ["{env}/bin"]
[[link]]
target = ".venv"
source = "deps/python/current/venv"
[[step]]
name = "python:deps"
run = "pip install -r req.txt"
fingerprint = ["pyproject.toml"]
"""
    )
    assert manifest.toolchains["python"] == "3.13.18"
    assert manifest.env["PYTHONPATH"] == "{worktree}/src"
    assert manifest.links[0].target == ".venv"
    assert manifest.steps[0].name == "python:deps"


def test_fingerprint_tracks_file_content(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "pyproject.toml").write_text("a", encoding="utf-8")
    first = fingerprint(repo, ["pyproject.toml"])
    (repo / "pyproject.toml").write_text("b", encoding="utf-8")
    assert fingerprint(repo, ["pyproject.toml"]) != first
    # 缺失文件也参与指纹：补上文件要触发重建。
    assert fingerprint(repo, ["missing.txt"]) != fingerprint(repo, ["other.txt"])


# ---------- adapters ----------


def test_adapters_detect_python_node_cmake(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["fastapi>=0.1", "."]\n'
        '[project.optional-dependencies]\ndev=["pytest"]\n',
        encoding="utf-8",
    )
    (repo / "web").mkdir()
    (repo / "web" / "package.json").write_text('{"name":"web"}', encoding="utf-8")
    (repo / "web" / "package-lock.json").write_text("{}", encoding="utf-8")
    (repo / "CMakeLists.txt").write_text("project(x)", encoding="utf-8")

    plan = build_plan(repo, parse_manifest(""))
    assert plan.ecosystems == ["python", "node", "cmake"]
    req = plan.generated["requirements.txt"]
    assert "fastapi>=0.1" in req and "pytest" in req
    assert "\n.\n" not in "\n" + req  # 项目自身不装进共享环境
    assert any(link.target == ".venv" for link in plan.links)
    assert any(link.target == "web/node_modules" for link in plan.links)
    assert any(step.name == "python:deps" for step in plan.steps)
    assert any(step.name == "node:deps" for step in plan.steps)
    assert plan.generated["node/web/package.json"] == '{"name":"web"}'


def test_manifest_steps_override_auto_detected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "pyproject.toml").write_text('[project]\nname="x"\n', encoding="utf-8")
    manifest = parse_manifest(
        '[[step]]\nname = "python:deps"\nrun = "custom"\nfingerprint = ["pyproject.toml"]\n'
    )
    plan = build_plan(repo, manifest)
    steps = [step for step in plan.steps if step.name == "python:deps"]
    assert len(steps) == 1 and steps[0].run == "custom"


# ---------- service ----------


def test_attach_disabled_when_mode_off(tmp_path: Path) -> None:
    service = ProjectEnvService(_agent(tmp_path, env_mode="off"))
    repo = _repo(tmp_path)
    result = service.attach(session_id="s", project_id="p", repo=repo, worktree=tmp_path / "wt")
    assert result["enabled"] is False
    assert not (tmp_path / "envs").exists()


def test_attach_creates_pending_and_build_wires_links(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "README.md").write_text("v1", encoding="utf-8")
    (repo / ".portico").mkdir()
    (repo / ".portico" / "env.toml").write_text(MANIFEST, encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    service = ProjectEnvService(_agent(tmp_path))

    first = service.attach(session_id="s1", project_id="proj", repo=repo, worktree=worktree)
    assert first["enabled"] is True
    assert first["pending"] == ["setup"]
    assert first["links"][0]["ok"] is False

    result = service.build(
        project_id="proj", repo=repo, worktree=worktree, step_name="setup",
        runner=_fake_runner(),
    )
    assert result.ok is True
    assert result.generation == "g1"
    root = Path(first["root"])
    assert (root / "deps" / "setup" / "current").resolve().name == "g1"
    assert (root / "deps" / "setup" / "g1" / "READY.json").is_file()

    second = service.attach(session_id="s1", project_id="proj", repo=repo, worktree=worktree)
    assert second["pending"] == []
    link = worktree / "vendor" / "sdk"
    assert link.is_symlink()
    assert link.resolve() == (root / "deps" / "setup" / "g1").resolve()

    doctor = service.doctor(project_id="proj", repo=repo, worktree=worktree)
    assert doctor["issues"] == []


def test_changed_fingerprint_makes_step_pending_again(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "README.md").write_text("v1", encoding="utf-8")
    (repo / ".portico").mkdir()
    (repo / ".portico" / "env.toml").write_text(MANIFEST, encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    service = ProjectEnvService(_agent(tmp_path))
    assert service.build(
        project_id="proj", repo=repo, worktree=worktree, step_name="setup", runner=_fake_runner()
    ).ok
    assert service.attach(session_id="s", project_id="proj", repo=repo, worktree=worktree)["pending"] == []
    (repo / "README.md").write_text("v2", encoding="utf-8")
    assert service.attach(session_id="s", project_id="proj", repo=repo, worktree=worktree)["pending"] == ["setup"]


def test_failed_build_keeps_current_and_cleans_generation(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".portico").mkdir()
    (repo / ".portico" / "env.toml").write_text(MANIFEST, encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    service = ProjectEnvService(_agent(tmp_path))
    ok = service.build(
        project_id="proj", repo=repo, worktree=worktree, step_name="setup", runner=_fake_runner()
    )
    assert ok.ok is True
    failed = service.build(
        project_id="proj", repo=repo, worktree=worktree, step_name="setup",
        runner=_fake_runner(code=3, output="boom"), force=True,
    )
    assert failed.ok is False and "3" in failed.error
    root = Path(service.status(project_id="proj", repo=repo)["root"])
    assert (root / "deps" / "setup" / "current").resolve().name == "g1"  # 仍指旧代际
    assert not (root / "deps" / "setup" / "g2").exists()


def test_build_tree_is_inside_allowed_roots_and_outside_repo(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    service = ProjectEnvService(_agent(tmp_path))
    root = service.root_for("proj", repo)
    assert str(root).startswith(str(tmp_path))
    with pytest.raises(EnvError):
        ProjectEnvService(_agent(tmp_path, env_root=str(repo / "env"))).root_for("proj", repo)


def test_build_env_gets_toolchain_and_caches(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".portico").mkdir()
    (repo / ".portico" / "env.toml").write_text(MANIFEST, encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    calls: list = []
    service = ProjectEnvService(_agent(tmp_path))
    assert service.build(
        project_id="proj", repo=repo, worktree=worktree, step_name="setup",
        runner=_fake_runner(calls=calls),
    ).ok
    _, cwd, env, extra_write, network = calls[0]
    root = Path(service.status(project_id="proj", repo=repo)["root"])
    assert Path(cwd).name == "g1"
    assert env["PORTICO_ENV"] == str(root)
    assert env["PIP_CACHE_DIR"].endswith("cache/pip")
    assert root.resolve() in [Path(item).resolve() for item in extra_write]
    assert worktree.resolve() in [Path(item).resolve() for item in extra_write]
    assert network is None


# ---------- 非 python 生态 / GC / 配额 ----------


def test_adapters_detect_rust_go_java(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "Cargo.toml").write_text('[package]\nname="x"\n', encoding="utf-8")
    (repo / "go.mod").write_text("module x\n", encoding="utf-8")
    (repo / "pom.xml").write_text("<project/>", encoding="utf-8")
    plan = build_plan(repo, parse_manifest(""))
    assert plan.ecosystems == ["rust", "go", "java"]
    assert any(step.name == "rust:fetch" for step in plan.steps)
    assert any(step.name == "go:deps" for step in plan.steps)
    assert any(step.name == "java:deps" for step in plan.steps)
    assert plan.env["CARGO_HOME"] == "{env}/cache/cargo"
    assert plan.env["GOMODCACHE"] == "{env}/cache/go/mod"
    assert "maven.repo.local" in plan.env["MAVEN_OPTS"]


def test_prune_keeps_current_and_latest_generations(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".portico").mkdir()
    (repo / ".portico" / "env.toml").write_text(MANIFEST, encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    service = ProjectEnvService(_agent(tmp_path, env_keep_generations=2))
    for _ in range(5):
        assert service.build(
            project_id="proj", repo=repo, worktree=worktree, step_name="setup",
            runner=_fake_runner(), force=True,
        ).ok
    root = Path(service.status(project_id="proj", repo=repo)["root"])
    generations = sorted(
        item.name for item in (root / "deps" / "setup").glob("g*") if item.is_dir()
    )
    assert generations == ["g4", "g5"]
    assert (root / "deps" / "setup" / "current").resolve().name == "g5"


def test_quota_blocks_build_unless_forced(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".portico").mkdir()
    (repo / ".portico" / "env.toml").write_text(MANIFEST, encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    service = ProjectEnvService(_agent(tmp_path, env_max_gb=1e-6))  # 约 1KB
    root = service.root_for("proj", repo)
    root.mkdir(parents=True)
    (root / "big.bin").write_bytes(b"x" * 4096)
    blocked = service.build(
        project_id="proj", repo=repo, worktree=worktree, step_name="setup", runner=_fake_runner()
    )
    assert blocked.ok is False and "配额" in blocked.error
    forced = service.build(
        project_id="proj", repo=repo, worktree=worktree, step_name="setup",
        runner=_fake_runner(), force=True,
    )
    assert forced.ok is True
    status = service.status(project_id="proj", repo=repo)
    assert status["disk_bytes"] > 0
    assert status["quota_bytes"] > 0
    assert status["keep_generations"] == 3


def test_env_mode_tolerates_yaml_booleans() -> None:
    """YAML 把 `off`/`on` 解析成布尔值；配置校验要兜住，不能因此起不来。"""
    from portico.kernel.config import AgentConfig

    assert AgentConfig(env_mode=False).env_mode == "off"
    assert AgentConfig(env_mode=True).env_mode == "shared"


def test_package_mirrors_are_injected(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / ".portico").mkdir()
    (repo / ".portico" / "env.toml").write_text(MANIFEST, encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    calls: list = []
    service = ProjectEnvService(
        _agent(
            tmp_path,
            env_pip_index="https://mirror.example/simple",
            env_npm_registry="https://npm.example",
        )
    )
    assert service.build(
        project_id="proj", repo=repo, worktree=worktree, step_name="setup",
        runner=_fake_runner(calls=calls),
    ).ok
    env = calls[0][2]
    assert env["PIP_INDEX_URL"] == "https://mirror.example/simple"
    assert env["npm_config_registry"] == "https://npm.example"


def test_smoke_runs_in_step_cwd(tmp_path: Path) -> None:
    """cmake 这类步骤的产物在 worktree/build，冒烟不能跑在 {gen} 里。"""
    repo = _repo(tmp_path)
    (repo / ".portico").mkdir()
    (repo / ".portico" / "env.toml").write_text(
        '[[step]]\nname = "test:smoke"\nrun = "true"\n'
        'cwd = "{worktree}"\nsmoke = "true"\n',
        encoding="utf-8",
    )
    worktree = tmp_path / "wt"
    worktree.mkdir()
    calls: list = []
    service = ProjectEnvService(_agent(tmp_path))
    assert service.build(
        project_id="proj", repo=repo, worktree=worktree, step_name="test:smoke",
        runner=_fake_runner(calls=calls),
    ).ok
    assert len(calls) == 2
    assert Path(calls[1][1]).resolve() == worktree.resolve()


def test_attach_adds_toolchain_bin_to_path(tmp_path: Path) -> None:
    """rust/go/java 的 cargo/go/mvn 不在宿主 PATH 上，attach 必须把工具链 bin 加进 PATH。"""
    repo = _repo(tmp_path)
    (repo / "Cargo.toml").write_text("[package]\nname=\"x\"\n", encoding="utf-8")
    (repo / ".portico").mkdir()
    (repo / ".portico" / "env.toml").write_text('[toolchain]\nrust = "1.83.0"\n', encoding="utf-8")
    toolchain = tmp_path / "toolchain"
    cargo = toolchain / "rust-1.83.0" / "bin" / "cargo"
    cargo.parent.mkdir(parents=True)
    cargo.write_text("#!/bin/sh\n", encoding="utf-8")
    cargo.chmod(0o755)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    service = ProjectEnvService(_agent(tmp_path, env_toolchain_root=str(toolchain)))
    data = service.attach(session_id="s", project_id="p", repo=repo, worktree=worktree)
    assert str(cargo.parent) in data["path_prepend"]
