"""运行时用例：项目级沙箱覆盖确实改变了执行与判定。

三条链路都要钉住，否则「配置存进去了但没人读」是看不见的：

1. `tools.code` 的 bash：项目把网络关掉、把遮蔽清单加长，帮助函数要拿到这些值；
2. `tools.jobs` 的后台命令：同一套收紧项同样生效；
3. `tool.runtime` 的审批判定：项目把审批改成 always 后，不用审批的工具也要问。

这些用例直接调 `ProjectPolicyService` 与 provider 的私有解析方法——目的是锁住
「按会话解析」这一步，不去真的起 bwrap（宿主上不一定有）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from portico.kernel.harness import PluginHarness
from portico.kernel.sandbox_policy import ProjectPolicyError
from portico.kernel.tooling import ToolCall

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL_RUNTIME_DIR = REPO_ROOT / "plugins" / "tool_runtime"
TOOLS_CODE_DIR = REPO_ROOT / "plugins" / "tools_code"
JOBS_DIR = REPO_ROOT / "plugins" / "tools_jobs"
API_DIR = REPO_ROOT / "plugins" / "api_v1"


class _Store:
    """最小项目库：只实现解析服务用到的两个方法。"""

    def __init__(self, projects: dict[str, dict], sessions: dict[str, str]) -> None:
        self._projects = projects
        self._sessions = sessions

    def session_project_agent(self, session_id: str) -> dict:
        project_id = self._sessions.get(session_id)
        if project_id is None:
            return {}
        return dict(self._projects.get(project_id, {}))

    def get_project(self, project_id: str) -> dict | None:
        if project_id not in self._projects:
            return None
        return {"id": project_id, "agent": dict(self._projects[project_id])}


def _service(projects: dict, sessions: dict[str, str], agent):
    from portico_api_v1_policy import ProjectPolicyService

    return ProjectPolicyService(_Store(projects, sessions), agent_config=lambda: agent)


@pytest.fixture(autouse=True)
def _plugin_path():
    """api_v1 的模块在插件目录里，按扁平模块名导入（与内核加载方式一致）。"""
    import sys

    path = str(API_DIR)
    if path not in sys.path:
        sys.path.insert(0, path)
    yield
    if path in sys.path:
        sys.path.remove(path)


def _agent(**kwargs):
    from portico.kernel.config import AgentConfig

    return AgentConfig(**kwargs)


# ---------- 解析服务 ----------


def test_service_resolves_only_executor_fields():
    agent = _agent(bash_sandbox="auto", sandbox_network=True, approval_mode="manual")
    service = _service(
        {
            "p1": {
                "bash_sandbox": "bwrap",
                "sandbox_network": False,
                "approval_mode": "always",
                "secret_masks": ["/data/x"],
            }
        },
        {"s1": "p1"},
        agent,
    )
    assert service.session_executor_policy("s1") == {
        "bash_sandbox": "bwrap",
        "sandbox_network": False,
        "secret_masks": ["/data/x"],
    }
    assert service.session_approval_policy("s1") == {"approval_mode": "always"}
    # 普通会话（没有 project_id）全继承全局。
    assert service.session_policy("s2") == {}


def test_service_drops_stale_loosening_at_read_time():
    """库里存着更松的配置、全局后来收紧了：按继承处理，不继续放宽。"""
    service = _service(
        {"p1": {"bash_sandbox": "auto", "sandbox_network": True}},
        {"s1": "p1"},
        _agent(bash_sandbox="bwrap", sandbox_network=False),
    )
    assert service.session_executor_policy("s1") == {}


def test_service_ignores_store_errors():
    class Broken:
        def session_project_agent(self, session_id: str) -> dict:
            raise sqlite3.DatabaseError("boom")

    from portico_api_v1_policy import ProjectPolicyService

    service = ProjectPolicyService(Broken(), agent_config=lambda: _agent())
    assert service.session_policy("s1") == {}


# ---------- tools.code ----------


async def test_tools_code_uses_project_sandbox(tmp_path: Path):
    from portico.kernel.config import AgentConfig

    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(TOOLS_CODE_DIR)
        provider = harness.kernel.capabilities.require("tool_provider")
        assert hasattr(provider, "_effective_sandbox")
        # 灌一个假的解析服务（真服务要 api.v1 + SQLite，这里只验接线）。
        provider._project_policy = lambda: SimpleNamespace(
            session_executor_policy=lambda sid: {
                "bash_sandbox": "bwrap",
                "sandbox_network": False,
                "secret_masks": ["/extra/mask"],
            }
        )
        cfg, masks = provider._effective_sandbox({"session_id": "s1"})
        assert cfg.bash_sandbox == "bwrap"
        assert cfg.sandbox_network is False
        assert "/extra/mask" in masks
        # 没有会话 / 拿不到能力时保持全局值。
        provider._project_policy = None
        cfg, masks = provider._effective_sandbox({"session_id": "s1"})
        assert cfg.sandbox_network is (AgentConfig().sandbox_network)
    finally:
        await harness.stop()


# ---------- tools.jobs ----------


async def test_tools_jobs_uses_project_sandbox(tmp_path: Path):
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(TOOLS_CODE_DIR)
        await harness.load(JOBS_DIR, config={"bash_sandbox": "bwrap", "allow_unsandboxed": True})
        # tool.runtime 未加载，能力表里只有 jobs 自己：按实现类型取。
        provider = next(
            binding.impl
            for binding in harness.kernel.capabilities.providers("tool_provider")
            if hasattr(binding.impl, "_effective_sandbox")
        )
        provider._project_policy = lambda: SimpleNamespace(
            session_executor_policy=lambda sid: {"sandbox_network": False}
        )
        cfg, masks = provider._effective_sandbox("s1")
        assert cfg.sandbox_network is False
        # 全局没配的项目覆盖时保持原值。
        cfg, _ = provider._effective_sandbox("other")
        assert cfg.sandbox_network is False  # 这个假服务对任何会话都给同一份
        provider._project_policy = None
        cfg, _ = provider._effective_sandbox("s1")
        assert cfg.sandbox_network is True
    finally:
        await harness.stop()


# ---------- tool.runtime 审批 ----------


async def test_tool_runtime_approval_follows_project(tmp_path: Path):
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        runtime = harness.kernel.capabilities.require("tool_runtime")
        # 注册一个不需要审批的工具。
        from portico.kernel.tooling import ToolSpec

        class Provider:
            plugin_id = "fake.provider"

            def tools(self):
                return [
                    ToolSpec(
                        name="peek",
                        description="只读",
                        parameters={"type": "object", "properties": {}},
                        requires_approval=False,
                        provider=self.plugin_id,
                    )
                ]

            async def execute(self, name, arguments, *, context=None):
                from portico.kernel.tooling import ToolResult

                return ToolResult(value="ok")

        harness.kernel.capabilities.provide(
            "tool_provider", "fake.provider", Provider(), priority=1
        )
        runtime._project_policy = lambda: SimpleNamespace(
            session_approval_policy=lambda sid: (
                {"approval_mode": "always"} if sid == "strict" else {}
            )
        )
        call = ToolCall(call_id="c1", name="peek", arguments={})
        # 全局 manual + 工具不需要审批 → 直接执行。
        assert (await runtime.decide(call, session_id="loose")).action == "execute"
        # 项目收紧到 always → 即使是只读工具也要问。
        strict = await runtime.decide(
            ToolCall(call_id="c2", name="peek", arguments={}), session_id="strict"
        )
        assert strict.action == "suspend"
    finally:
        await harness.stop()


def test_validate_rejects_relax_without_switch():
    from portico.kernel.sandbox_policy import validate_project_policy

    agent = _agent(bash_sandbox="bwrap")
    with pytest.raises(ProjectPolicyError):
        validate_project_policy({"bash_sandbox": "none"}, agent)
    assert validate_project_policy(
        {"bash_sandbox": "none"}, agent.model_copy(update={"allow_project_relax": True})
    ) == {"bash_sandbox": "none"}


# ---------- tools.code：项目级「可访问目录」确实进到围栏里 ----------


def _extra_layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """工作区 + 额外只读目录 + 额外可写目录。"""
    workspace = tmp_path / "code" / "proj"
    workspace.mkdir(parents=True)
    (workspace / "main.py").write_text("print('hi')\n", encoding="utf-8")
    reads = tmp_path / "code" / "shared-docs"
    reads.mkdir()
    (reads / "spec.md").write_text("# 规范\n", encoding="utf-8")
    writes = tmp_path / "code" / "scratch"
    writes.mkdir()
    return workspace, reads, writes


async def _fence_provider(tmp_path: Path, *, use_zgraph: bool):
    """加载 tool.runtime + tools.code，返回 (harness, provider)。"""
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    await harness.load(TOOL_RUNTIME_DIR)
    await harness.load(TOOLS_CODE_DIR, config={"use_zgraph": use_zgraph})
    provider = harness.kernel.capabilities.require("tool_provider")
    return harness, provider


def _grant_extra_roots(provider, reads: Path, writes: Path) -> None:
    provider._project_policy = lambda: SimpleNamespace(
        session_policy=lambda sid: {
            "extra_read_roots": [str(reads)],
            "extra_write_roots": [str(writes)],
        }
    )


async def _assert_extra_roots_usable(provider, workspace: Path, reads: Path, writes: Path) -> dict:
    """两条执行路径共用的正向判据：额外只读根读得到、额外可写根写得了。"""
    ctx = {"session_id": "s1", "workspace": str(workspace)}
    result = await provider.execute("read", {"path": str(reads / "spec.md")}, context=ctx)
    assert "规范" in result.value

    await provider.execute(
        "write",
        {"path": str(writes / "note.txt"), "content": "hello\n"},
        context=ctx,
    )
    assert (writes / "note.txt").read_text() == "hello\n"
    return ctx


async def test_tools_code_fence_includes_project_extra_roots_python_executor(tmp_path: Path):
    """Python 执行器：额外根读得到、写得了；只读根写入被围栏拒绝（path_escape）。

    改之前读额外目录会 path_escape；判据钉的是「授权生效」+「只读根不可写」。
    """
    workspace, reads, writes = _extra_layout(tmp_path)
    harness, provider = await _fence_provider(tmp_path, use_zgraph=False)
    try:
        assert provider.backend is None  # 这条钉的就是 Python 执行器
        _grant_extra_roots(provider, reads, writes)
        ctx = await _assert_extra_roots_usable(provider, workspace, reads, writes)

        # 只读根仍然不许写：围栏拒绝，且文件没落盘。
        with pytest.raises(ValueError) as excinfo:
            await provider.execute(
                "write",
                {"path": str(reads / "x.txt"), "content": "nope\n"},
                context=ctx,
            )
        assert "path_escape" in str(excinfo.value)
        assert not (reads / "x.txt").exists()
    finally:
        await harness.stop()


async def test_tools_code_fence_includes_project_extra_roots_zgraph_backend(tmp_path: Path):
    """zgraph 后端：额外根同样读得到、写得了；只读根写入由 jail 自己拒绝。

    后端的只读根拒绝码是 `path_read_only`（比 Python 侧的 `path_escape` 更细），
    判据按执行路径分开钉，两条都能独立变红——不许把其中一条改成另一条的码。
    """
    workspace, reads, writes = _extra_layout(tmp_path)
    harness, provider = await _fence_provider(tmp_path, use_zgraph=True)
    try:
        if provider.backend is None:
            pytest.skip("本机没有可用的 zgraph-tool-exec（缺二进制 / 非 macOS）；该路径由 Python 执行器用例覆盖")
        _grant_extra_roots(provider, reads, writes)
        ctx = await _assert_extra_roots_usable(provider, workspace, reads, writes)

        with pytest.raises(ValueError) as excinfo:
            await provider.execute(
                "write",
                {"path": str(reads / "x.txt"), "content": "nope\n"},
                context=ctx,
            )
        assert "path_read_only" in str(excinfo.value)
        assert not (reads / "x.txt").exists()
    finally:
        await harness.stop()


@pytest.mark.parametrize("use_zgraph", [False, True])
async def test_tools_code_extra_root_sensitive_file_refused(tmp_path: Path, use_zgraph: bool):
    """额外授权目录里的 .env 两条执行路径都读不到。

    后端只吃路径白名单、不做敏感判定：以前没有工作令牌能力时 read/glob/grep 根本
    不做 Python 侧解析，`.env` 会被后端直接读出来。判据钉「拒绝 + 内容不泄漏 +
    同目录普通文件照常可读」（拒绝是按敏感名单，不是整个根被封）。
    """
    workspace, reads, writes = _extra_layout(tmp_path)
    (reads / ".env").write_text("SECRET=1\n", encoding="utf-8")
    harness, provider = await _fence_provider(tmp_path, use_zgraph=use_zgraph)
    try:
        _grant_extra_roots(provider, reads, writes)
        ctx = {"session_id": "s1", "workspace": str(workspace)}
        with pytest.raises(ValueError) as excinfo:
            await provider.execute("read", {"path": str(reads / ".env")}, context=ctx)
        assert "sensitive" in str(excinfo.value)
        assert "SECRET" not in str(excinfo.value)

        ok = await provider.execute("read", {"path": str(reads / "spec.md")}, context=ctx)
        assert "规范" in ok.value
    finally:
        await harness.stop()


async def test_tools_code_without_extra_roots_keeps_fence_closed(tmp_path: Path):
    """没有授权时额外目录照样打不开：默认行为与改动前一致。"""
    workspace, reads, _ = _extra_layout(tmp_path)
    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(TOOLS_CODE_DIR)
        provider = harness.kernel.capabilities.require("tool_provider")
        provider._project_policy = None  # 没有项目覆盖
        ctx = {"session_id": "s1", "workspace": str(workspace)}
        with pytest.raises(ValueError) as excinfo:
            await provider.execute("read", {"path": str(reads / "spec.md")}, context=ctx)
        assert "path_escape" in str(excinfo.value)
    finally:
        await harness.stop()


async def test_tools_code_fence_policy_failure_fails_closed(tmp_path: Path):
    """解析可访问目录出错时收紧到「只有工作区」，绝不能放宽。"""
    workspace, reads, _ = _extra_layout(tmp_path)

    def boom(session_id: str) -> dict:
        raise RuntimeError("db down")

    harness = PluginHarness(root=tmp_path)
    await harness.start()
    try:
        await harness.load(TOOL_RUNTIME_DIR)
        await harness.load(TOOLS_CODE_DIR)
        provider = harness.kernel.capabilities.require("tool_provider")
        provider._project_policy = lambda: SimpleNamespace(session_policy=boom)
        ctx = {"session_id": "s1", "workspace": str(workspace)}
        # 工作区内照常可读。
        result = await provider.execute("read", {"path": "main.py"}, context=ctx)
        assert "print" in result.value
        # 额外目录打不开。
        with pytest.raises(ValueError) as excinfo:
            await provider.execute("read", {"path": str(reads / "spec.md")}, context=ctx)
        assert "path_escape" in str(excinfo.value)
    finally:
        await harness.stop()
