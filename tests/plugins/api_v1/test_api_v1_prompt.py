"""契约测试：DSH 式 system sections + runtime/instructions user context。"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.prompt import (
    INSTRUCTION_MAX_BYTES,
    build_prompt_plan,
    build_runtime_context,
    build_system_blocks,
    build_tool_blocks,
    load_instruction_text,
    resolve_approval_mode,
)
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"


class RecordingLLM(FakeLLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.script = [
            StreamEvent(type="start", model="fake-model", provider="fake"),
            StreamEvent(type="text.delta", index=0, text="好的"),
            StreamEvent(type="usage", usage=Usage(input_tokens=7, output_tokens=3)),
            StreamEvent(type="end", finish_reason="stop"),
        ]

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        for ev in self.script:
            yield ev.model_copy(deep=True)


# ---------- 纯函数 ----------


def test_sections_have_dsh_style_order_and_names():
    blocks = build_system_blocks(workspace="/tmp/demo", tools=["read", "edit", "todo_write"])
    names = [block.name for block in blocks]
    assert names[0] == "harness:identity"
    assert names[1] == "deployment:persona-prefix"
    assert "behavior:task-tree" in names
    assert "tool:read" in names and "tool:edit" in names
    orders = [(block.order, block.name) for block in blocks]
    assert orders == sorted(orders)


def test_runtime_context_is_a_user_item_and_has_workspace(tmp_path: Path):
    plan = build_prompt_plan(workspace=tmp_path / "demo", tools=["read"])
    assert plan.context_items
    runtime = plan.context_items[0]
    assert runtime.role == "user"
    assert "Current runtime context" in runtime.text()
    assert str((tmp_path / "demo").resolve()) in runtime.text()


def test_no_workspace_has_system_prompt_but_no_runtime_context():
    plan = build_prompt_plan(workspace=None)
    assert plan.system_blocks[0].name == "harness:identity"
    assert plan.context_items == []


def test_tools_get_their_own_guidance_section():
    blocks = build_system_blocks(workspace=None, tools=["bash", "read"])
    names = [b.name for b in blocks]
    assert "tool:bash" in names and "tool:read" in names
    bash = next(b for b in blocks if b.name == "tool:bash")
    assert "bash" in bash.text.lower()


def test_generic_tool_guidance_is_not_emitted():
    """没有专用 guidance 的工具不再复读同一句模板。"""
    assert build_tool_blocks(None) == []
    assert [b.name for b in build_tool_blocks(["read", "ask_user", "job_list"])] == ["tool:read"]


def test_behavior_fragments_follow_tool_set():
    blocks = build_system_blocks(workspace=None, tools=["read"])
    names = [b.name for b in blocks]
    assert "agent:behavior" in names
    assert "behavior:deliverables" not in names
    assert "behavior:task-tree" not in names
    assert "behavior:present" not in names
    assert "behavior:jobs" not in names

    blocks = build_system_blocks(
        workspace=None,
        tools=["read", "todo_write", "present", "job_start", "job_output", "job_kill"],
    )
    names = [b.name for b in blocks]
    assert "behavior:task-tree" in names
    assert "behavior:present" in names
    assert "behavior:jobs" in names
    assert "behavior:goals" not in names
    deliverables = next(b for b in blocks if b.name == "behavior:deliverables")
    assert "Markdown" in deliverables.text
    present = next(b for b in blocks if b.name == "behavior:present")
    assert "present" in present.text


def test_behavior_does_not_name_missing_tools():
    tools = ["read", "bash", "edit", "git_commit", "git_sync", "glob", "grep", "write", "ask_user"]
    text = "\n".join(b.text for b in build_system_blocks(tools=tools))
    for name in ("todo_write", "present", "create_goal", "update_goal", "subagent"):
        assert name not in text


def test_runtime_context_only_lists_available_approval_tools(tmp_path: Path):
    item = build_runtime_context(
        tmp_path,
        tools=["read", "bash", "ask_user"],
        approval_mode="manual",
        approval_tools=["bash", "git_push"],
    )
    assert item is not None
    text = item.text()
    assert "bash" in text
    assert "git_push" not in text
    assert "ask_user is different" in text

    item = build_runtime_context(
        tmp_path,
        tools=["read"],
        approval_mode="auto",
        approval_tools=[],
    )
    assert item is not None
    text = item.text()
    assert "approval_mode=auto" in text
    assert "ask_user is different" not in text
    assert "explicit approval" not in text

    item = build_runtime_context(tmp_path, tools=["read"], approval_mode="manual", approval_tools=[])
    assert item is not None
    assert "No tool in this request requires explicit approval" in item.text()


def test_runtime_context_approval_list_comes_from_this_request(tmp_path: Path):
    """审批清单的来源必须是本次 requires_approval，而不是内置默认表。

    三条分支各钉一次：本次没有要审批的工具时，即使默认表里的 bash 就在工具集里也
    不能列出来；默认表之外但本次真要审批的工具必须列出来；调用方没派生（None）时
    才退回默认表。
    """
    item = build_runtime_context(
        tmp_path,
        tools=["read", "bash"],
        approval_mode="manual",
        approval_tools=[],
    )
    assert item is not None
    text = item.text()
    assert "No tool in this request requires explicit approval" in text
    assert "Tools requiring explicit approval in this request" not in text

    item = build_runtime_context(
        tmp_path,
        tools=["read", "custom_gate"],
        approval_mode="manual",
        approval_tools=["custom_gate"],
    )
    assert item is not None
    text = item.text()
    assert "Tools requiring explicit approval in this request: custom_gate." in text
    assert "No tool in this request requires explicit approval" not in text

    item = build_runtime_context(tmp_path, tools=None, approval_mode="manual")
    assert item is not None
    text = item.text()
    assert "Tools requiring explicit approval in this request" in text
    assert "bash" in text


def test_instruction_file_loaded_and_capped(tmp_path: Path):
    (tmp_path / "AGENTS.md").write_text("始终用中文回复\n", encoding="utf-8")
    assert "始终用中文回复" in (load_instruction_text(tmp_path) or "")
    (tmp_path / "AGENTS.md").write_text("x" * (INSTRUCTION_MAX_BYTES + 100), encoding="utf-8")
    assert len(load_instruction_text(tmp_path) or "") == INSTRUCTION_MAX_BYTES


def test_instruction_is_system_reminder_user_message(tmp_path: Path):
    (tmp_path / "CLAUDE.md").write_text("规则甲\n", encoding="utf-8")
    plan = build_prompt_plan(workspace=tmp_path)
    instructions = [item for item in plan.context_items if "规则甲" in item.text()]
    assert len(instructions) == 1
    assert instructions[0].role == "user"
    assert "<system-reminder>" in instructions[0].text()
    assert "Instructions from:" in instructions[0].text()


def test_no_instruction_file_adds_no_instruction_item(tmp_path: Path):
    plan = build_prompt_plan(workspace=tmp_path)
    assert all("Instructions from:" not in item.text() for item in plan.context_items)


def test_runtime_context_approval_lines_follow_the_mode(tmp_path: Path):
    """运行摘要里的审批说明必须跟着模式走，不能写死成「一律要确认」。

    这是一条会被用户看见的回归：`approval_mode=auto` 时提示词仍写
    「write/edit/bash 需要用户确认」，模型就会一直等确认、或反复问用户
    「要我继续吗」——而界面上根本没有确认卡。
    """
    auto = build_prompt_plan(workspace=tmp_path, approval_mode="auto")
    auto_text = auto.context_items[0].text()
    assert "approval_mode=auto" in auto_text
    assert "without an interactive approval prompt" in auto_text
    assert "Tools requiring explicit approval" not in auto_text

    manual = build_prompt_plan(workspace=tmp_path, approval_mode="manual")
    manual_text = manual.context_items[0].text()
    assert "Tools requiring explicit approval in this request" in manual_text
    assert "bash" in manual_text

    always = build_prompt_plan(workspace=tmp_path, approval_mode="always")
    assert "every tool call in this request requires explicit approval" in (
        always.context_items[0].text()
    )

    partition = build_prompt_plan(workspace=tmp_path, approval_mode="partition")
    assert "only tools on the allow list run without approval" in (
        partition.context_items[0].text()
    )


def test_runtime_context_without_mode_makes_no_promise(tmp_path: Path):
    """拿不到模式时只陈述事实：既不说「要确认」也不说「不用确认」。"""
    text = build_prompt_plan(workspace=tmp_path).context_items[0].text()
    assert "Tools requiring explicit approval" not in text
    assert "without an interactive approval prompt" not in text
    assert "decided by the current approval mode" in text


def test_resolve_approval_mode_prefers_project_override():
    """项目覆盖比全局严：提示词要跟着最终生效的那一个。"""

    class _Caps:
        def get(self, name):
            assert name == "project_policy"

            class _Svc:
                def session_approval_policy(self, session_id):
                    return {"approval_mode": "manual"} if session_id == "sess_x" else {}

            return _Svc()

    class _Runtime:
        class config:  # noqa: N801 - 模仿内核 config 的形状
            class agent:  # noqa: N801 - 同上
                approval_mode = "auto"

        capabilities = _Caps()

    assert resolve_approval_mode(_Runtime(), "sess_x") == "manual"
    assert resolve_approval_mode(_Runtime(), "sess_y") == "auto"


def test_now_is_used_in_runtime_context(tmp_path: Path):
    plan = build_prompt_plan(
        workspace=tmp_path, tools=["read"], now=dt.datetime(2026, 12, 10)
    )
    assert "2026-12-10" in plan.context_items[0].text()
    persona = next(
        b for b in plan.system_blocks if b.name == "deployment:persona-prefix"
    )
    assert "Today" not in persona.text


def test_portico_dev_section_only_for_portico_checkout(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "src" / "portico").mkdir(parents=True)
    (repo / "src" / "portico" / "version.py").write_text('__version__ = "0.0.0"\n')
    names = [b.name for b in build_system_blocks(workspace=repo, tools=["read"])]
    assert "portico:web-dev" in names
    other = tmp_path / "other"
    other.mkdir()
    assert "portico:web-dev" not in [
        b.name for b in build_system_blocks(workspace=other, tools=["read"])
    ]


def test_runtime_context_marks_git_worktree(tmp_path: Path):
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: /tmp/repo/.git/worktrees/wt\n")
    item = build_runtime_context(worktree, tools=["read"])
    assert item is not None
    assert "git worktree" in item.text()
    assert "git rev-parse --show-toplevel" in item.text()


# ---------- api.v1 装配 ----------


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.fake_llm = RecordingLLM()
    harness.register_fakes()
    code_root = tmp_path / "code"
    code_root.mkdir()
    harness.kernel.config.agent.allowed_roots = [str(code_root)]
    harness.kernel.config.agent.default_workspace = str(code_root)
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            yield http, harness
    await harness.stop()


async def _chat(http: httpx.AsyncClient, session_id: str) -> None:
    resp = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session_id,
            "items": [
                {"type": "message", "role": "user", "content": [{"type": "text", "text": "hi"}]}
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    resp.read()


async def test_workspace_session_gets_system_sections_and_context_items(client, tmp_path: Path):
    http, harness = client
    workspace = tmp_path / "code" / "demo"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("提交信息用中文\n", encoding="utf-8")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    await _chat(http, session["id"])
    req = harness.fake_llm.requests[0]  # type: ignore[attr-defined]
    names = [b.name for b in req.system_blocks]
    assert names[0] == "harness:identity"
    assert "deployment:persona-prefix" in names
    assert "agent:behavior" in names
    assert "runtime:context" in names
    # 本 fixture 只有内置工具，没有专用 guidance；不应再出现 tool:generic 兜底。
    # 专用 guidance 的合并由 test_tools_get_their_own_guidance_section 覆盖。
    assert not any(name == "tool:generic" for name in names)
    # AGENTS.md 不再是 system block，而是 user 消息
    assert "instructions" not in names
    runtime_text = "\n".join(b.text for b in req.system_blocks if b.name == "runtime:context")
    assert "Current runtime context" in runtime_text
    context_text = "\n".join(item.text() for item in req.items)
    assert "提交信息用中文" in context_text
    assert "<system-reminder>" in context_text
    assert all(b.source == "portico.prompt" for b in req.system_blocks)


async def test_plain_session_still_gets_identity_and_context(client):
    """没有显式 workspace 时仍有 identity；有默认 workspace 时带 runtime context。"""
    http, harness = client
    session = (await http.post("/api/v1/sessions", json={})).json()
    await _chat(http, session["id"])
    req = harness.fake_llm.requests[0]  # type: ignore[attr-defined]
    assert req.system_blocks[0].name == "harness:identity"
    assert "Current runtime context" in "\n".join(
        b.text for b in req.system_blocks if b.name == "runtime:context"
    )


async def test_prompt_assembly_is_auditable(client, tmp_path: Path):
    """请求侧留痕里能看到 system section 与 user context。"""
    http, harness = client
    workspace = tmp_path / "code" / "demo2"
    workspace.mkdir()
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    await _chat(http, session["id"])
    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()
    ctx_events = [e for e in events["items"] if e["type"] == "turn.context"]
    assert ctx_events
    payload = json.dumps(ctx_events[0]["payload"], ensure_ascii=False)
    assert "harness:identity" in payload
    assert "Current runtime context" in payload


async def test_context_is_durable_and_replaced_not_appended(client, tmp_path: Path):
    """runtime/instructions 落到 session_context，文件变化时替换而不是每轮重复。"""
    import sqlite3

    http, harness = client
    workspace = tmp_path / "code" / "durable"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("版本一\n", encoding="utf-8")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    await _chat(http, session["id"])
    await _chat(http, session["id"])

    db = Path(harness.kernel.storage.base) / "api_v1.db"
    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT kind, source, text, active FROM session_context WHERE session_id = ?", (session["id"],)
    ).fetchall()
    con.close()
    assert sum(1 for row in rows if row[0] == "runtime" and row[3]) == 1
    assert sum(1 for row in rows if row[0] == "instructions" and row[3]) == 1
    assert any("版本一" in row[2] for row in rows)

    (workspace / "AGENTS.md").write_text("版本二\n", encoding="utf-8")
    await _chat(http, session["id"])
    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT kind, source, text, active FROM session_context WHERE session_id = ?", (session["id"],)
    ).fetchall()
    con.close()
    active_instructions = [row for row in rows if row[0] == "instructions" and row[3]]
    assert len(active_instructions) == 1
    assert "版本二" in active_instructions[0][2]


async def test_manual_compact_persists_cutoff_and_summary(client, tmp_path: Path):
    http, harness = client
    await harness.load(REPO_ROOT / "plugins" / "context_compaction")
    harness.fake_llm.complete_text = """## Primary Request and Intent
- keep the task
## Key Technical Concepts
- pytest
## Files and Code
- (none)
## Errors and Fixes
- (none)
## Pending Jobs
- (none)
## Current Work
- testing /compact
## Next Step
- continue
## Critical Context
- test"""
    workspace = tmp_path / "code" / "compact"
    workspace.mkdir()
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    for _ in range(5):
        await _chat(http, session["id"])
    resp = await http.post(f"/api/v1/sessions/{session['id']}/compact")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["summary"].startswith("## Primary Request")
    assert body["through_seq"] > 0

    await _chat(http, session["id"])
    req = harness.fake_llm.requests[-1]
    texts = [item.text() for item in req.items]
    assert any("<compacted-summary>" in text for text in texts)
    # 旧历史不再作为普通消息重发
    assert not any(text == "hi" for text in texts[:1])


async def test_download_deliverable_file(client, tmp_path: Path):
    http, _harness = client
    workspace = tmp_path / "code" / "deliverable"
    workspace.mkdir()
    (workspace / "report.md").write_text("# delivered\n", encoding="utf-8")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    resp = await http.get(f"/api/v1/sessions/{session['id']}/download?path=report.md")
    assert resp.status_code == 200
    assert "delivered" in resp.text


def test_runtime_context_renders_shared_environment(tmp_path: Path):
    item = build_runtime_context(
        tmp_path,
        tools=["read", "bash"],
        env={
            "enabled": True,
            "root": "/workspaces/.portico/envs/proj_x",
            "toolchains": {"python": "3.13.18", "node": "22.20.0"},
            "steps": [
                {"name": "python:deps", "ready": True},
                {"name": "node:deps", "ready": False},
            ],
        },
    )
    assert item is not None
    text = item.text()
    assert "## Shared environment" in text
    assert "/workspaces/.portico/envs/proj_x" in text
    assert "python 3.13.18" in text
    assert "Pending (build once with env_step): node:deps" in text
    assert "Do not run `pip install -e .`" in text

    # 关闭时不出现这一段，避免模型以为有共享环境可复用。
    plain = build_runtime_context(tmp_path, tools=["read"], env={"enabled": False})
    assert plain is not None
    assert "## Shared environment" not in plain.text()
