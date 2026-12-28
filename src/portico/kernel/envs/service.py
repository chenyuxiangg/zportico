"""项目共享环境区：布局、代际、锁、attach/status/build/doctor。

这一层是**纯逻辑**：不读 DB、不注册工具、不决定审批；只回答三件事：

1. 这个项目的环境区在哪、里面现在有哪些代际；
2. 一次会话 attach 时应该链哪些路径、注入哪些变量、还缺什么；
3. 一次构建（`build`）在锁内怎么建新代际、跑命令、冒烟、原子切换。

命令由调用方以 `runner` 注入（插件负责放进沙箱执行），所以内核本身不 spawn 进程。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .adapters import Plan, build_plan, detect
from .manifest import (
    EnvError,
    Manifest,
    StepSpec,
    expand,
    load_manifest,
    step_fingerprint,
)

LOGGER = logging.getLogger("portico.envs")

READY_NAME = "READY.json"
STATE_NAME = "state.json"

#: runner 的签名：在指定 cwd/环境里跑一条 shell 命令，返回 (exit_code, output)。
Runner = Callable[..., tuple[int, str]]


@dataclass(frozen=True)
class BuildResult:
    ok: bool
    step: str
    ecosystem: str
    generation: str = ""
    output: str = ""
    error: str = ""
    duration_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "step": self.step,
            "ecosystem": self.ecosystem,
            "generation": self.generation,
            "output": self.output,
            "error": self.error,
            "duration_ms": self.duration_ms,
        }


def _within(path: Path, roots: Sequence[Path]) -> bool:
    target = path.resolve()
    return any(target == root or root in target.parents for root in roots)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _swap_symlink(link: Path, target: Path) -> None:
    """原子地把 `link` 指向 `target`（临时软链 + os.replace）。"""
    link.parent.mkdir(parents=True, exist_ok=True)
    tmp = link.with_name(link.name + ".tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    os.symlink(os.path.relpath(target, link.parent), tmp)
    os.replace(tmp, link)


def _copy_tree(src: Path, dst: Path) -> None:
    """硬链接复制（同盘秒级）；失败退回真实复制。"""
    try:
        shutil.copytree(src, dst, symlinks=True, copy_function=os.link)
    except OSError:
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(dst)
        shutil.copytree(src, dst, symlinks=True)


class ProjectEnvService:
    """按项目解析/维护共享环境区。实例无状态，可随配置重建。"""

    def __init__(
        self,
        agent: Any,
        *,
        toolchain_root: str | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._agent = agent
        self._logger = logger or LOGGER
        root = toolchain_root
        if root is None:
            root = str(getattr(agent, "env_toolchain_root", "") or "")
        self._toolchain_root = Path(root).expanduser() if root else None

    # ---------- 基本属性 ----------

    @property
    def mode(self) -> str:
        return str(getattr(self._agent, "env_mode", "off") or "off")

    @property
    def enabled(self) -> bool:
        return self.mode in ("shared", "read-only")

    @property
    def writable(self) -> bool:
        return self.mode == "shared"

    # ---------- 路径 ----------

    def root_for(self, project_id: str, repo: Path) -> Path:
        """环境区根：默认与仓库同级（`<workspaces>/.portico/envs/<project_id>`）。"""
        repo = Path(repo).expanduser().resolve()
        raw = str(getattr(self._agent, "env_root", "") or "").strip()
        if raw:
            base = Path(raw).expanduser()
            if not base.is_absolute():
                base = repo.parent / base
        else:
            base = repo.parent / ".portico" / "envs"
        root = (base / project_id).resolve()
        if root == repo or repo in root.parents:
            raise EnvError(f"环境区不能放在仓库工作树内（git clean 会清掉）：{root}")
        roots = [Path(item).expanduser().resolve() for item in (self._agent.allowed_roots or [])]
        if not roots:
            raise EnvError("agent.allowed_roots 为空，无法确定环境区是否在允许范围内")
        if not _within(root, roots):
            raise EnvError(f"环境区不在 allowed_roots 内：{root}")
        return root

    def cache_root(self, repo: Path) -> Path:
        repo = Path(repo).expanduser().resolve()
        raw = str(getattr(self._agent, "env_cache_root", "") or "").strip()
        if raw:
            base = Path(raw).expanduser()
            if not base.is_absolute():
                base = repo.parent / base
        else:
            base = repo.parent / ".portico" / "cache"
        return base.resolve()

    # ---------- 计划 ----------

    def manifest(self, repo: Path) -> Manifest:
        return load_manifest(Path(repo), logger=self._logger)

    def plan(self, repo: Path) -> Plan:
        repo = Path(repo).expanduser().resolve()
        plan = build_plan(repo, self.manifest(repo))
        plan.toolchains = {**plan.toolchains, **self._default_toolchains()}
        return plan

    def _default_toolchains(self) -> dict[str, str]:
        defaults: dict[str, str] = {}
        python_ver = str(getattr(self._agent, "env_python_version", "") or "").strip()
        if python_ver:
            defaults["python"] = python_ver
        node_ver = str(getattr(self._agent, "env_node_version", "") or "").strip()
        if node_ver:
            defaults["node"] = node_ver
        return defaults

    # ---------- 工具链 ----------

    def resolve_toolchains(self, plan: Plan) -> tuple[dict[str, str], list[str]]:
        """把清单里的版本解析成宿主二进制；缺失只记 warning，不在这里抛。"""
        bins: dict[str, str] = {}
        warnings: list[str] = []
        if "python" in plan.ecosystems:
            try:
                bins["python"] = self._resolve_python(plan.toolchains.get("python", ""))
            except EnvError as exc:
                warnings.append(str(exc))
        if "node" in plan.ecosystems:
            try:
                bins["node"] = self._resolve_node(plan.toolchains.get("node", ""))
            except EnvError as exc:
                warnings.append(str(exc))
        if "cmake" in plan.ecosystems:
            try:
                bins["cmake"] = self._resolve_bin("cmake", plan.toolchains.get("cmake", ""), ("cmake",))
            except EnvError as exc:
                warnings.append(str(exc))
        if "rust" in plan.ecosystems:
            try:
                bins["cargo"] = self._resolve_bin("rust", plan.toolchains.get("rust", ""), ("cargo",))
            except EnvError as exc:
                warnings.append(str(exc))
        if "go" in plan.ecosystems:
            try:
                bins["go"] = self._resolve_bin("go", plan.toolchains.get("go", ""), ("go",))
            except EnvError as exc:
                warnings.append(str(exc))
        if "java" in plan.ecosystems:
            for kind, name, key in (("jdk", "java", "jdk"), ("maven", "mvn", "maven")):
                try:
                    bins[key] = self._resolve_bin(kind, plan.toolchains.get(kind, ""), (name,))
                except EnvError as exc:
                    warnings.append(str(exc))
        return bins, warnings

    def _resolve_python(self, version: str) -> str:
        override = str(getattr(self._agent, "env_python_bin", "") or "").strip()
        if override:
            return override
        return self._resolve_bin("python", version, ("python3", "python"))

    def _resolve_node(self, version: str) -> str:
        override = str(getattr(self._agent, "env_node_bin", "") or "").strip()
        if override:
            return override
        return self._resolve_bin("node", version, ("node",))

    def _resolve_bin(self, kind: str, version: str, names: Sequence[str]) -> str:
        version = (version or "").strip()
        if version and self._toolchain_root is not None:
            for dirname in (f"{kind}-{version}", f"{kind}-v{version}"):
                base = self._toolchain_root / dirname / "bin"
                for name in names:
                    candidate = base / name
                    if candidate.is_file():
                        return str(candidate)
            raise EnvError(
                f"宿主没有提供 {kind} {version}（找过 {self._toolchain_root}/{kind}-{version}）；"
                "按约定环境区不自行下载，请部署方把工具链放进 toolchain 目录"
            )
        for name in names:
            found = shutil.which(name)
            if found:
                return found
        raise EnvError(f"PATH 上找不到 {kind}，且清单没有指定版本")

    # ---------- attach ----------

    def attach(
        self,
        *,
        session_id: str,
        project_id: str,
        repo: Path,
        worktree: Path,
    ) -> dict[str, Any]:
        """把共享环境接到一个会话的 worktree 上；不安装、不阻塞。"""
        if not self.enabled or not project_id:
            return {"enabled": False, "mode": self.mode}
        repo = Path(repo).expanduser().resolve()
        worktree = Path(worktree).expanduser().resolve()
        root = self.root_for(project_id, repo)
        for sub in ("bin", "deps", "logs", "generated", "locks"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        (root / "cache").mkdir(parents=True, exist_ok=True)

        plan = self.plan(repo)
        bins, warnings = self.resolve_toolchains(plan)
        vars_map = self._vars(plan, root, worktree, repo)
        links: list[dict[str, Any]] = []
        for spec in plan.links:
            source = (root / spec.source).resolve() if (root / spec.source).exists() else None
            target = worktree / spec.target
            if source is None:
                links.append({"target": spec.target, "ok": False, "reason": "pending"})
                continue
            if target.is_symlink():
                with contextlib.suppress(FileNotFoundError):
                    target.unlink()
            elif target.exists():
                warnings.append(f"worktree 里已有真实 {spec.target}，不覆盖（保留会话私有）")
                links.append({"target": spec.target, "ok": False, "reason": "occupied"})
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(os.path.relpath(source, target.parent), target)
            links.append({"target": spec.target, "ok": True, "source": str(source)})

        steps: list[dict[str, Any]] = []
        pending: list[str] = []
        for step in plan.steps:
            eco = plan.ecosystem_of(step.name)
            ready, gen = self._step_ready(root, repo, step)
            steps.append(
                {
                    "name": step.name,
                    "ecosystem": eco,
                    "ready": ready,
                    "generation": gen,
                    "run": expand(step.run, self._placeholders(root, worktree, repo, bins, plan.ecosystem_of(step.name), gen)),
                }
            )
            if not ready:
                pending.append(step.name)

        path_prepend = [
            expand(item, self._placeholders(root, worktree, repo, bins))
            for item in plan.path_prepend
        ]
        # 工具链二进制目录也要进 PATH：rust/go/java 的 cargo/go/mvn 不在宿主 PATH 上，
        # 只给构建进程加不够，会话里的 bash 同样要能直接敲到。
        for binary in bins.values():
            parent = str(Path(binary).parent)
            if parent not in path_prepend:
                path_prepend.append(parent)
        result = {
            "enabled": True,
            "mode": self.mode,
            "project_id": project_id,
            "root": str(root),
            "cache_root": str(self.cache_root(repo)),
            "toolchains": plan.toolchains,
            "bins": bins,
            "env": vars_map,
            "path_prepend": path_prepend,
            "links": links,
            "steps": steps,
            "pending": pending,
            "warnings": warnings,
            "attached_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        if self.writable:
            self._remember(root, session_id, project_id, worktree, result)
        return result

    # ---------- status / doctor ----------

    def status(self, *, project_id: str, repo: Path) -> dict[str, Any]:
        repo = Path(repo).expanduser().resolve()
        root = self.root_for(project_id, repo)
        plan = self.plan(repo)
        bins, warnings = self.resolve_toolchains(plan)
        steps = []
        for step in plan.steps:
            ready, gen = self._step_ready(root, repo, step)
            steps.append({"name": step.name, "ecosystem": plan.ecosystem_of(step.name), "ready": ready, "generation": gen})
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "root": str(root),
            "exists": root.is_dir(),
            "disk_bytes": self.disk_bytes(root) if root.is_dir() else 0,
            "quota_bytes": self.quota_bytes(),
            "keep_generations": int(getattr(self._agent, "env_keep_generations", 3) or 0),
            "ecosystems": detect(repo),
            "toolchains": plan.toolchains,
            "bins": bins,
            "steps": steps,
            "warnings": warnings,
        }

    def doctor(self, *, project_id: str, repo: Path, worktree: Path | None = None) -> dict[str, Any]:
        result = self.status(project_id=project_id, repo=repo)
        issues: list[str] = []
        if not result["exists"]:
            issues.append("环境区目录不存在（第一次 attach 会创建）")
        for step in result["steps"]:
            if not step["ready"]:
                issues.append(f"{step['name']} 未就绪（运行 env_step {step['name']}）")
        if worktree is not None:
            for spec in self.plan(repo).links:
                target = Path(worktree) / spec.target
                if target.is_symlink():
                    if not target.resolve().exists():
                        issues.append(f"{spec.target} 是断链（目标不存在），重新 attach 可修复")
                elif target.exists():
                    issues.append(f"{spec.target} 是真实目录，不是共享环境软链（会话私有）")
        result["issues"] = issues
        return result

    # ---------- build ----------

    def build(
        self,
        *,
        project_id: str,
        repo: Path,
        worktree: Path,
        step_name: str,
        runner: Runner,
        force: bool = False,
    ) -> BuildResult:
        repo = Path(repo).expanduser().resolve()
        worktree = Path(worktree).expanduser().resolve()
        if not self.writable:
            return BuildResult(False, step_name, "", error=f"环境区当前是 {self.mode}，不允许写入")
        root = self.root_for(project_id, repo)
        root.mkdir(parents=True, exist_ok=True)
        plan = self.plan(repo)
        step = plan.step(step_name)
        if step is None:
            known = "、".join(s.name for s in plan.steps) or "（无）"
            return BuildResult(False, step_name, "", error=f"清单里没有步骤 {step_name}；可用：{known}")
        eco = plan.ecosystem_of(step_name)
        bins, warnings = self.resolve_toolchains(plan)
        required = {
            "python": ("python",),
            "node": ("node",),
            "cmake": ("cmake",),
            "rust": ("cargo",),
            "go": ("go",),
            "java": ("jdk", "maven"),
        }.get(eco, ())
        missing = [key for key in required if key not in bins]
        if missing:
            return BuildResult(False, step_name, eco, error="；".join(warnings) or f"缺少 {eco} 工具链")
        quota = self.quota_bytes()
        usage = self.disk_bytes(root)
        if quota > 0 and usage > quota and not force:
            return BuildResult(
                False,
                step_name,
                eco,
                error=f"环境区已用 {usage / 1024**3:.1f} GB，超过配额 {quota / 1024**3:.0f} GB；先清理旧代际或 force 重建",
            )
        started = time.monotonic()
        with self.lock(root):
            gen_dir = self._new_generation(root, eco)
            placeholders = self._placeholders(root, worktree, repo, bins, eco, gen_dir.name)
            self._write_generated(root, plan)
            env = self._build_env(plan, root, worktree, repo, bins, placeholders)
            try:
                code, output = runner(
                    expand(step.run, placeholders),
                    cwd=Path(expand(step.cwd, placeholders)),
                    env=env,
                    extra_write=[root, worktree],
                    network=step.network,
                    timeout_s=step.timeout_s,
                )
                if code != 0:
                    shutil.rmtree(gen_dir, ignore_errors=True)
                    return BuildResult(
                        False, step_name, eco, error=f"命令退出码 {code}",
                        output=output[-8000:], duration_ms=int((time.monotonic() - started) * 1000),
                    )
                if step.smoke:
                    code2, out2 = runner(
                        expand(step.smoke, placeholders),
                        # 冒烟与 step 同一个工作目录：cmake 这类步骤的产物在
                        # {worktree}/build，不在 {gen}。
                        cwd=Path(expand(step.cwd, placeholders)),
                        env=env,
                        extra_write=[root, worktree],
                        network=step.network,
                        timeout_s=min(step.timeout_s, 120.0),
                    )
                    if code2 != 0:
                        shutil.rmtree(gen_dir, ignore_errors=True)
                        return BuildResult(
                            False, step_name, eco, error=f"冒烟失败（退出码 {code2}）",
                            output=(output + "\n" + out2)[-8000:],
                            duration_ms=int((time.monotonic() - started) * 1000),
                        )
            except Exception as exc:  # noqa: BLE001 - 构建失败要留下可读原因
                shutil.rmtree(gen_dir, ignore_errors=True)
                return BuildResult(False, step_name, eco, error=f"{type(exc).__name__}: {exc}")
            _write_json(
                gen_dir / READY_NAME,
                {
                    "step": step.name,
                    "ecosystem": eco,
                    "fingerprint": step_fingerprint(repo, step),
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                },
            )
            current = root / "deps" / eco / "current"
            _swap_symlink(current, gen_dir)
            self._write_log(root, step.name, gen_dir.name, output)
            pruned = self.prune(root)
            if pruned:
                output = output.rstrip() + "\n[env] pruned: " + ", ".join(pruned[-6:])
        return BuildResult(
            True, step_name, eco, generation=gen_dir.name,
            output=output[-2000:], duration_ms=int((time.monotonic() - started) * 1000),
        )

    # ---------- 内部 ----------

    def lock(self, root: Path) -> contextlib.AbstractContextManager[Any]:
        """写锁：同一环境区的安装/修复串行。"""
        import fcntl

        @contextlib.contextmanager
        def _locked() -> Iterator[None]:
            path = root / "locks" / "write.lock"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a+", encoding="utf-8") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        return _locked()

    def quota_bytes(self) -> int:
        try:
            gb = float(getattr(self._agent, "env_max_gb", 20.0) or 0)
        except (TypeError, ValueError):
            gb = 20.0
        return int(gb * 1024**3) if gb > 0 else 0

    def disk_bytes(self, root: Path) -> int:
        """环境区实际占用（不跟随软链，避免把宿主 venv 重复计进来）。"""
        total = 0
        for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
            for name in filenames:
                try:
                    total += (Path(dirpath) / name).lstat().st_size
                except OSError:
                    continue
        return total

    def prune(self, root: Path) -> list[str]:
        """每个生态保留 current + 最近 N 代；返回被删的目录名。"""
        try:
            keep = int(getattr(self._agent, "env_keep_generations", 3) or 0)
        except (TypeError, ValueError):
            keep = 3
        if keep <= 0:
            return []
        removed: list[str] = []
        deps = root / "deps"
        if not deps.is_dir():
            return removed
        for eco_dir in sorted(p for p in deps.iterdir() if p.is_dir()):
            generations = sorted(
                (
                    item
                    for item in eco_dir.iterdir()
                    if item.is_dir() and item.name.startswith("g") and item.name[1:].isdigit()
                ),
                key=lambda item: int(item.name[1:]),
            )
            if len(generations) <= keep:
                continue
            current = eco_dir / "current"
            pinned = current.resolve() if current.exists() else None
            protected = set(generations[-keep:])
            if pinned is not None:
                protected.add(pinned)
            for item in generations:
                if item in protected:
                    continue
                shutil.rmtree(item, ignore_errors=True)
                removed.append(f"{eco_dir.name}/{item.name}")
        return removed

    def _inject_package_mirrors(self, env: dict[str, str]) -> None:
        """部署方配置的包索引（空 = 不干预）。pip/npm 都从环境变量读，不用改项目文件。"""
        index = str(getattr(self._agent, "env_pip_index", "") or "").strip()
        if index:
            env.setdefault("PIP_INDEX_URL", index)
        registry = str(getattr(self._agent, "env_npm_registry", "") or "").strip()
        if registry:
            env.setdefault("npm_config_registry", registry)

    def _inject_toolchain_env(self, env: dict[str, str], bins: dict[str, str]) -> None:
        """JDK 的 JAVA_HOME 由解析到的 java 反推，清单不用写死宿主路径。"""
        jdk = bins.get("jdk") or bins.get("java")
        if jdk:
            env.setdefault("JAVA_HOME", str(Path(jdk).parent.parent))

    def _placeholders(
        self,
        root: Path,
        worktree: Path,
        repo: Path,
        bins: dict[str, str],
        ecosystem: str = "",
        gen: str = "",
    ) -> dict[str, str]:
        gen_dir = (root / "deps" / ecosystem / gen) if ecosystem and gen else None
        return {
            "env": str(root),
            "repo": str(repo),
            "worktree": str(worktree),
            "gen": str(gen_dir) if gen_dir is not None else "{gen}",
            "python": bins.get("python", "python3"),
            "node": bins.get("node", "node"),
            "cmake": bins.get("cmake", "cmake"),
        }

    def _vars(
        self, plan: Plan, root: Path, worktree: Path, repo: Path
    ) -> dict[str, str]:
        bins, _ = self.resolve_toolchains(plan)
        placeholders = self._placeholders(root, worktree, repo, bins)
        values = {key: expand(value, placeholders) for key, value in plan.env.items()}
        self._inject_toolchain_env(values, bins)
        self._inject_package_mirrors(values)
        values.setdefault("PORTICO_ENV", str(root))
        values.setdefault("PIP_CACHE_DIR", str(root / "cache" / "pip"))
        values.setdefault("npm_config_cache", str(root / "cache" / "npm"))
        return values

    def _build_env(
        self,
        plan: Plan,
        root: Path,
        worktree: Path,
        repo: Path,
        bins: dict[str, str],
        placeholders: dict[str, str],
    ) -> dict[str, str]:
        env = {key: expand(value, placeholders) for key, value in plan.env.items()}
        self._inject_toolchain_env(env, bins)
        self._inject_package_mirrors(env)
        env["PORTICO_ENV"] = str(root)
        env["PIP_CACHE_DIR"] = env.get("PIP_CACHE_DIR") or str(root / "cache" / "pip")
        env["npm_config_cache"] = env.get("npm_config_cache") or str(root / "cache" / "npm")
        prepend = [expand(item, placeholders) for item in plan.path_prepend]
        for bin_path in bins.values():
            parent = str(Path(bin_path).parent)
            if parent not in prepend:
                prepend.append(parent)
        base_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        env["PATH"] = ":".join([*prepend, base_path])
        # 构建命令也要有可写的 HOME / TMPDIR：pip、npm 的临时目录默认在 /tmp，
        # 而沙箱里的 /tmp 是 tmpfs（空、短命），落到环境区里更稳。
        for key, sub in (("HOME", "home"), ("TMPDIR", "tmp")):
            target = root / sub
            target.mkdir(parents=True, exist_ok=True)
            env.setdefault(key, str(target))
        return env

    def _write_generated(self, root: Path, plan: Plan) -> None:
        base = root / "generated"
        for rel, content in plan.generated.items():
            target = (base / rel).resolve()
            if base.resolve() not in target.parents and target != base.resolve():
                raise EnvError(f"generated 路径越界：{rel}")
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, target)

    def _new_generation(self, root: Path, ecosystem: str) -> Path:
        base = root / "deps" / ecosystem
        base.mkdir(parents=True, exist_ok=True)
        index = 1
        existing = sorted(base.glob("g*"))
        if existing:
            with contextlib.suppress(ValueError):
                index = max(int(p.name[1:]) for p in existing if p.name[1:].isdigit()) + 1
        gen = base / f"g{index}"
        gen.mkdir(parents=True, exist_ok=False)
        return gen

    def _step_ready(self, root: Path, repo: Path, step: StepSpec) -> tuple[bool, str]:
        eco = step.name.split(":", 1)[0] if ":" in step.name else step.name
        current = root / "deps" / eco / "current"
        if not current.exists():
            return False, ""
        try:
            gen = current.resolve()
        except OSError:
            return False, ""
        ready = _read_json(gen / READY_NAME)
        if not ready:
            return False, gen.name
        return ready.get("fingerprint") == step_fingerprint(repo, step), gen.name

    def _remember(
        self, root: Path, session_id: str, project_id: str, worktree: Path, result: dict[str, Any]
    ) -> None:
        with contextlib.suppress(OSError, ValueError):
            with self.lock(root):
                state = _read_json(root / STATE_NAME)
                sessions = state.setdefault("sessions", {})
                sessions[session_id] = {
                    "project_id": project_id,
                    "worktree": str(worktree),
                    "generations": {
                        item["ecosystem"]: item["generation"]
                        for item in result.get("steps", [])
                        if item.get("generation")
                    },
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                }
                state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
                _write_json(root / STATE_NAME, state)

    def _write_log(self, root: Path, step: str, generation: str, output: str) -> None:
        with contextlib.suppress(OSError):
            logs = root / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            name = f"{time.strftime('%Y%m%d-%H%M%S')}-{step.replace(':', '-')}-{generation}.log"
            (logs / name).write_text(output[-200_000:], encoding="utf-8")


__all__ = ["BuildResult", "ProjectEnvService", "Runner"]
