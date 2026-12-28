"""生态适配器：只负责「探测项目文件 → 生成计划」，不执行命令、不碰 DB。

计划（`Plan`）是清单 + 缺省规则的合并结果，供 `ProjectEnvService` 落盘与执行：

- python：共享 venv + 第三方依赖（项目自身走 PYTHONPATH，不装进去）；
- node：按 lockhash 共享 node_modules，worktree 里只放软链；
- cmake：只注入工具链/ccache 变量，构建目录留在 worktree；
- 没有适配器：清单里写什么就做什么（`generic`）。

新增生态 = 加一个 `detect_*` + `plan_*`，核心层不用改。
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .manifest import LinkSpec, Manifest, StepSpec


@dataclass
class Plan:
    """一次 attach/build 用的完整计划。"""

    ecosystems: list[str] = field(default_factory=list)
    toolchains: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    path_prepend: list[str] = field(default_factory=list)
    links: list[LinkSpec] = field(default_factory=list)
    steps: list[StepSpec] = field(default_factory=list)
    #: 相对 `<env>/generated/` 的文件内容（requirements.txt、package.json 副本…）。
    generated: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def step(self, name: str) -> StepSpec | None:
        for item in self.steps:
            if item.name == name:
                return item
        return None

    def ecosystem_of(self, step_name: str) -> str:
        return step_name.split(":", 1)[0] if ":" in step_name else step_name


PY_FILES = ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg")
NODE_LOCKFILES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock")


def detect(repo: Path) -> list[str]:
    """按项目文件探测生态；顺序稳定，便于测试与展示。"""
    found: list[str] = []
    if any((repo / name).is_file() for name in PY_FILES):
        found.append("python")
    if _node_dirs(repo):
        found.append("node")
    if (repo / "Cargo.toml").is_file():
        found.append("rust")
    if (repo / "go.mod").is_file():
        found.append("go")
    if (repo / "pom.xml").is_file():
        found.append("java")
    if (repo / "CMakeLists.txt").is_file():
        found.append("cmake")
    return found


def _node_dirs(repo: Path) -> list[Path]:
    """找出所有带 package.json + lockfile 的目录（monorepo 可能多个）。"""
    dirs: list[Path] = []
    for name in ("", "web", "frontend", "ui"):
        base = repo / name if name else repo
        if (base / "package.json").is_file() and any(
            (base / lock).is_file() for lock in NODE_LOCKFILES
        ):
            dirs.append(base)
    return dirs


def _rel_to_repo(repo: Path, path: Path) -> str:
    try:
        rel = path.relative_to(repo).as_posix()
    except ValueError:  # pragma: no cover - 只探测仓库内目录
        rel = path.name
    return "" if rel == "." else rel


def _python_requirements(repo: Path, warnings: list[str]) -> str:
    """从 requirements.txt 或 pyproject 的依赖/dev extras 生成第三方依赖清单。"""
    req = repo / "requirements.txt"
    if req.is_file():
        return req.read_text(encoding="utf-8")
    pyproject = repo / "pyproject.toml"
    if not pyproject.is_file():
        return ""
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        warnings.append(f"读 pyproject.toml 失败：{exc}")
        return ""
    project = data.get("project") or {}
    deps = [str(item) for item in project.get("dependencies") or []]
    dev = [str(item) for item in (project.get("optional-dependencies") or {}).get("dev") or []]
    # 项目自身不装进共享环境：`-e .`、`.` 这类条目直接丢掉。
    combined = [item for item in [*deps, *dev] if item.strip() not in (".", "-e .", "-e")]
    return "\n".join(combined) + ("\n" if combined else "")


def _plan_python(repo: Path, plan: Plan, manifest: Manifest) -> None:
    plan.ecosystems.append("python")
    plan.env.setdefault("PIP_CACHE_DIR", "{env}/cache/pip")
    plan.env.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    if (repo / "src").is_dir():
        plan.env.setdefault("PYTHONPATH", "{worktree}/src")

    requirements = _python_requirements(repo, plan.warnings)
    if requirements.strip():
        plan.generated["requirements.txt"] = requirements

    plan.links.append(
        LinkSpec(target=".venv", source="deps/python/current/venv", optional=True)
    )
    if not any(step.name == "python:deps" for step in plan.steps):
        plan.steps.append(
            StepSpec(
                name="python:deps",
                run=(
                    '"{python}" -m venv "{gen}/venv"'
                    ' && "{gen}/venv/bin/python" -m pip install'
                    " --disable-pip-version-check -q"
                    ' -r "{env}/generated/requirements.txt"'
                ),
                cwd="{gen}",
                fingerprint=("pyproject.toml", "requirements.txt"),
                smoke='"{gen}/venv/bin/python" -V',
                timeout_s=1800.0,
            )
        )
    if "{env}/deps/python/current/venv/bin" not in plan.path_prepend:
        plan.path_prepend.append("{env}/deps/python/current/venv/bin")


def _plan_node(repo: Path, plan: Plan, manifest: Manifest) -> None:
    dirs = _node_dirs(repo)
    if not dirs:
        return
    primary = dirs[0]
    if len(dirs) > 1:
        plan.warnings.append(
            "发现多个 node 工程（"
            + "、".join(_rel_to_repo(repo, d) or "." for d in dirs)
            + "），第一版只共享第一个；其余按需在清单里加 [[link]]/[[step]]"
        )
    rel_dir = _rel_to_repo(repo, primary)
    slug = rel_dir.replace("/", "-") or "root"
    plan.ecosystems.append("node")
    plan.env.setdefault("npm_config_cache", "{env}/cache/npm")

    for name in ("package.json", "package-lock.json"):
        source = primary / name
        if source.is_file():
            plan.generated[f"node/{slug}/{name}"] = source.read_text(encoding="utf-8")
    lock = next((lock for lock in NODE_LOCKFILES if (primary / lock).is_file()), None)
    if lock is None:  # pragma: no cover - _node_dirs 已保证
        return
    # pnpm/yarn 的锁文件第一版先不装，给出提示而不是假装支持。
    if lock != "package-lock.json":
        plan.warnings.append(f"{lock} 暂未支持，node 环境只按 package-lock.json 建")
        return

    target = f"{rel_dir}/node_modules" if rel_dir else "node_modules"
    plan.links.append(
        LinkSpec(target=target, source="deps/node/current/app/node_modules", optional=True)
    )
    if not any(step.name == "node:deps" for step in plan.steps):
        plan.steps.append(
            StepSpec(
                name="node:deps",
                run=(
                    'mkdir -p "{gen}/app"'
                    ' && cp "{env}/generated/node/{slug}/package.json"'
                    ' "{env}/generated/node/{slug}/package-lock.json" "{gen}/app/"'
                    ' && cd "{gen}/app" && npm ci --no-audit --no-fund'
                    ' && mkdir -p "{gen}/app/node_modules"'
                ).replace("{slug}", slug),
                cwd="{gen}",
                fingerprint=(f"{rel_dir + '/' if rel_dir else ''}package-lock.json",),
                smoke='test -d "{gen}/app/node_modules"',
                timeout_s=1800.0,
            )
        )


def _plan_rust(repo: Path, plan: Plan, manifest: Manifest) -> None:
    plan.ecosystems.append("rust")
    plan.env.setdefault("CARGO_HOME", "{env}/cache/cargo")
    plan.env.setdefault("CARGO_TARGET_DIR", "{worktree}/target")
    if not any(step.name == "rust:fetch" for step in plan.steps):
        locked = (repo / "Cargo.lock").is_file()
        plan.steps.append(
            StepSpec(
                name="rust:fetch",
                run="cargo fetch --locked" if locked else "cargo fetch",
                cwd="{worktree}",
                fingerprint=("Cargo.toml", "Cargo.lock"),
                smoke="cargo metadata --no-deps --format-version 1 >/dev/null",
                timeout_s=1200.0,
            )
        )


def _plan_go(repo: Path, plan: Plan, manifest: Manifest) -> None:
    plan.ecosystems.append("go")
    plan.env.setdefault("GOMODCACHE", "{env}/cache/go/mod")
    plan.env.setdefault("GOCACHE", "{env}/cache/go/build")
    plan.env.setdefault("GOPATH", "{env}/cache/go")
    plan.env.setdefault("GOFLAGS", "-mod=readonly")
    if not any(step.name == "go:deps" for step in plan.steps):
        plan.steps.append(
            StepSpec(
                name="go:deps",
                run="go mod download",
                cwd="{worktree}",
                fingerprint=("go.mod", "go.sum"),
                smoke="go list -m all >/dev/null",
                timeout_s=1200.0,
            )
        )


def _plan_java(repo: Path, plan: Plan, manifest: Manifest) -> None:
    plan.ecosystems.append("java")
    plan.env.setdefault("MAVEN_OPTS", "-Dmaven.repo.local={env}/cache/m2")
    if not any(step.name == "java:deps" for step in plan.steps):
        plan.steps.append(
            StepSpec(
                name="java:deps",
                run="mvn -q -DskipTests dependency:go-offline",
                cwd="{worktree}",
                fingerprint=("pom.xml",),
                smoke="mvn -q -DskipTests validate",
                timeout_s=1800.0,
            )
        )


def _plan_cmake(repo: Path, plan: Plan, manifest: Manifest) -> None:
    plan.ecosystems.append("cmake")
    plan.env.setdefault("CCACHE_DIR", "{env}/cache/ccache")
    plan.path_prepend.append("{env}/bin")


def build_plan(repo: Path, manifest: Manifest) -> Plan:
    """清单 + 自动探测合并成计划；清单里已声明的同名 step 优先。"""
    plan = Plan(
        toolchains=dict(manifest.toolchains),
        env=dict(manifest.env),
        path_prepend=list(manifest.path_prepend),
        links=list(manifest.links),
        steps=list(manifest.steps),
    )
    plan.path_prepend.append("{env}/bin")

    for eco in detect(repo):
        if eco == "python":
            _plan_python(repo, plan, manifest)
        elif eco == "node":
            _plan_node(repo, plan, manifest)
        elif eco == "rust":
            _plan_rust(repo, plan, manifest)
        elif eco == "go":
            _plan_go(repo, plan, manifest)
        elif eco == "java":
            _plan_java(repo, plan, manifest)
        elif eco == "cmake":
            _plan_cmake(repo, plan, manifest)

    # 去重保序：同一路径只留一次。
    seen: set[str] = set()
    plan.path_prepend = [
        item for item in plan.path_prepend if not (item in seen or seen.add(item))
    ]
    return plan


__all__ = ["Plan", "build_plan", "detect"]
