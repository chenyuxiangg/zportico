"""契约测试：项目根 AGENTS.md 的面板配置入口 + 提示词即时生效。

- GET/PUT /projects/{id}/instructions：缺失时 exists=false，写入后回读；
- 超过 INSTRUCTION_MAX_BYTES 拒绝；未知项目 404；
- 项目会话的提示词优先读项目根 AGENTS.md（面板编辑的那份），改完下一轮立即生效；
- 项目根没有文件时回退到 worktree 里提交的版本。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.prompt import INSTRUCTION_MAX_BYTES, build_instruction_context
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


def git(*args: str, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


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
            yield http, harness, code_root
    await harness.stop()


def _make_repo(root: Path, name: str) -> Path:
    repo = root / name
    repo.mkdir()
    git("init", "-q", "-b", "main", str(repo))
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    git("add", ".", cwd=repo)
    git("commit", "-qm", "init", cwd=repo)
    return repo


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


# ---------- 纯函数：项目根优先、worktree 回退 ----------


def test_project_root_overrides_worktree_instruction(tmp_path: Path):
    worktree = tmp_path / "wt"
    project = tmp_path / "project"
    worktree.mkdir()
    project.mkdir()
    (worktree / "AGENTS.md").write_text("worktree 版本\n", encoding="utf-8")
    (project / "AGENTS.md").write_text("项目根版本\n", encoding="utf-8")
    item = build_instruction_context(worktree, project_root=project)
    assert item is not None
    text = item.text()
    assert "项目根版本" in text
    assert "worktree 版本" not in text


def test_project_root_without_file_falls_back_to_worktree(tmp_path: Path):
    worktree = tmp_path / "wt"
    project = tmp_path / "project"
    worktree.mkdir()
    project.mkdir()
    (worktree / "AGENTS.md").write_text("worktree 版本\n", encoding="utf-8")
    item = build_instruction_context(worktree, project_root=project)
    assert item is not None
    assert "worktree 版本" in item.text()


# ---------- 面板接口 ----------


async def test_get_put_round_trip(client):
    http, _, code_root = client
    repo = _make_repo(code_root, "instr-repo")
    project = (
        await http.post(
            "/api/v1/projects", json={"workspace": str(code_root / "instr-proj"), "repo_url": str(repo)}
        )
    ).json()

    first = (await http.get(f"/api/v1/projects/{project['id']}/instructions")).json()
    assert first["exists"] is False
    assert first["text"] == ""
    assert first["path"].endswith("AGENTS.md")

    saved = (
        await http.put(
            f"/api/v1/projects/{project['id']}/instructions",
            json={"text": "# 约定\n发布前跑 pytest\n"},
        )
    ).json()
    assert saved["exists"] is True
    assert "发布前跑 pytest" in saved["text"]
    assert (Path(project["workspace"]) / "AGENTS.md").read_text(encoding="utf-8").startswith("# 约定")

    again = (await http.get(f"/api/v1/projects/{project['id']}/instructions")).json()
    assert again["text"] == saved["text"]


async def test_put_rejects_oversize_and_unknown_project(client):
    http, _, code_root = client
    repo = _make_repo(code_root, "instr-big-repo")
    project = (
        await http.post(
            "/api/v1/projects", json={"workspace": str(code_root / "instr-big"), "repo_url": str(repo)}
        )
    ).json()
    resp = await http.put(
        f"/api/v1/projects/{project['id']}/instructions",
        json={"text": "x" * (INSTRUCTION_MAX_BYTES + 1)},
    )
    assert resp.status_code == 400
    assert "KiB" in resp.json()["error"]["message"]
    resp = await http.get("/api/v1/projects/nope/instructions")
    assert resp.status_code == 404


# ---------- 提示词即时生效 ----------


async def test_project_session_reads_edited_instructions_immediately(client):
    http, harness, code_root = client
    repo = _make_repo(code_root, "live-repo")
    project = (
        await http.post(
            "/api/v1/projects", json={"workspace": str(code_root / "live-proj"), "repo_url": str(repo)}
        )
    ).json()
    session = (await http.post("/api/v1/sessions", json={"project_id": project["id"]})).json()

    await http.put(
        f"/api/v1/projects/{project['id']}/instructions",
        json={"text": "项目约定一：发布前跑全量测试\n"},
    )
    await _chat(http, session["id"])
    first_text = "\n".join(item.text() for item in harness.fake_llm.requests[-1].items)  # type: ignore[attr-defined]
    assert "项目约定一" in first_text

    # 不重启、不刷新：改完文件下一轮就换
    await http.put(
        f"/api/v1/projects/{project['id']}/instructions",
        json={"text": "项目约定二：发布前再跑一遍 E2E\n"},
    )
    await _chat(http, session["id"])
    second_text = "\n".join(item.text() for item in harness.fake_llm.requests[-1].items)  # type: ignore[attr-defined]
    assert "项目约定二" in second_text
    assert "项目约定一" not in second_text
