"""契约测试：技能系统（ADE M5）。

- SKILL.md 解析与校验：kebab-case 名、description 上限、单层目录；
- 发现优先级：工作区 > 用户 > 配置 > 自带；同名先到先得；
- 目录注入（≤4096 字、只含启用的）与正文按需加载（≤32 KiB 首尾截断）；
- `skill` 工具；启停持久化；api.v1 的 GET /skills 与 PUT /skills/{name}。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
import pytest

from portico.kernel.app import create_app
from portico.kernel.harness import FakeLLMProvider
from portico.kernel.tooling import TOOL_PROVIDER_CAPABILITY
from portico.kernel.types import StreamEvent, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS_DIR = REPO_ROOT / "plugins" / "skills"
BUNDLED = SKILLS_DIR / "bundled" / "skills"
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

import sys  # noqa: E402

sys.path.insert(0, str(SKILLS_DIR))
from portico_skills import (  # noqa: E402
    SkillError,
    SkillService,
    SkillStore,
    parse_skill,
)


def write_skill(root: Path, name: str, *, description: str = "测试技能", body: str = "正文") -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n", encoding="utf-8"
    )
    return path


@pytest.fixture
def service(tmp_path: Path) -> SkillService:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE skill_settings (name TEXT PRIMARY KEY, enabled INTEGER NOT NULL, updated_at TEXT NOT NULL)"
    )
    bundled = tmp_path / "bundled"
    write_skill(bundled, "bundled-skill")
    user = tmp_path / "user"
    write_skill(user, "user-skill")
    config_root = tmp_path / "config"
    write_skill(config_root, "config-skill")
    from portico_skills import Config

    return SkillService(
        Config(user_dir=str(user)),
        SkillStore(conn),
        bundled_dir=bundled,
        extra_dirs=[config_root],
    )


# ---------- 解析 ----------


def test_parse_valid_skill(tmp_path: Path):
    path = write_skill(tmp_path, "demo-skill", description="演示", body="步骤一")
    skill = parse_skill(path, source="workspace")
    assert skill is not None
    assert skill.name == "demo-skill"
    assert skill.description == "演示"
    assert skill.body == "步骤一"


@pytest.mark.parametrize("name", ["Bad_Name", "has space", "UPPER", "dot.name", ""])
def test_parse_rejects_bad_name(tmp_path: Path, name: str):
    path = write_skill(tmp_path, name or "x")
    if not name:
        # 空名时 frontmatter 的 name 与目录名不一致会拒绝
        path.write_text("---\nname: \ndescription: x\n---\nbody\n", encoding="utf-8")
    assert parse_skill(path, source="workspace") is None


def test_parse_rejects_missing_description(tmp_path: Path):
    path = write_skill(tmp_path, "no-desc")
    path.write_text("---\nname: no-desc\n---\nbody\n", encoding="utf-8")
    assert parse_skill(path, source="workspace") is None


def test_parse_rejects_long_description(tmp_path: Path):
    path = write_skill(tmp_path, "long-desc", description="x" * 1025)
    assert parse_skill(path, source="workspace") is None


def test_parse_without_frontmatter_uses_dir_name(tmp_path: Path):
    directory = tmp_path / "plain-skill"
    directory.mkdir()
    path = directory / "SKILL.md"
    path.write_text("只有正文\n", encoding="utf-8")
    assert parse_skill(path, source="bundled") is None  # 没有 description 不合规


def test_bundled_skills_all_parse():
    for entry in sorted(BUNDLED.iterdir()):
        if not entry.is_dir():
            continue
        skill = parse_skill(entry / "SKILL.md", source="bundled")
        assert skill is not None, entry.name
        assert skill.name == entry.name
        assert 0 < len(skill.description) <= 1024


# ---------- 发现 / 目录 / 加载 ----------


def test_discovery_priority(service: SkillService, tmp_path: Path):
    workspace = tmp_path / "ws"
    write_skill(workspace / ".ade" / "skills", "shared", description="工作区版")
    write_skill(tmp_path / "user", "shared", description="用户版")
    skills = {skill.name: skill for skill in service.discover(str(workspace))}
    assert skills["shared"].source == "workspace"
    assert skills["shared"].description == "工作区版"
    assert skills["user-skill"].source == "user"
    assert skills["bundled-skill"].source == "bundled"


def test_discovery_single_level_no_recursion(service: SkillService, tmp_path: Path):
    nested = tmp_path / "ws" / ".ade" / "skills" / "outer" / "inner"
    nested.mkdir(parents=True)
    (nested / "SKILL.md").write_text("---\nname: inner\ndescription: x\n---\n", encoding="utf-8")
    names = {skill.name for skill in service.discover(str(tmp_path / "ws"))}
    assert "inner" not in names


def test_catalog_only_enabled(service: SkillService):
    service.set_enabled("bundled-skill", False)
    text = service.catalog()
    assert "bundled-skill" not in text
    assert "user-skill" in text


def test_catalog_truncated(service: SkillService):
    service._cfg.catalog_max_chars = 20  # noqa: SLF001 - 测试上限
    text = service.catalog()
    assert "技能目录已截断" in text
    assert len(text) <= 20 + 40


def test_load_body_and_truncation(service: SkillService):
    skill = service.load("user-skill")
    assert skill.body == "正文"
    long_body = "头" * 20000 + "尾" * 20000
    write_skill(Path(service._cfg.user_dir), "long-skill", body=long_body)  # noqa: SLF001
    skill = service.load("long-skill")
    assert "技能正文已截断" in skill.body
    assert len(skill.body) <= 32_768 + 64


def test_load_unknown_or_disabled(service: SkillService):
    with pytest.raises(SkillError):
        service.load("nope")
    service.set_enabled("user-skill", False)
    with pytest.raises(SkillError, match="停用"):
        service.load("user-skill")


def test_set_enabled_persists(service: SkillService):
    service.set_enabled("user-skill", False)
    skills = {skill.name: skill for skill in service.discover(None)}
    assert skills["user-skill"].enabled is False
    service.set_enabled("user-skill", True)
    skills = {skill.name: skill for skill in service.discover(None)}
    assert skills["user-skill"].enabled is True


def test_set_enabled_unknown(service: SkillService):
    with pytest.raises(SkillError):
        service.set_enabled("nope", False)


# ---------- skill 工具 ----------


async def test_skill_tool_loads_body(service: SkillService, tmp_path: Path):
    result = await service.execute("skill", {"name": "user-skill"}, context={"workspace": None})
    assert result.meta["name"] == "user-skill"
    assert result.meta["source"] == "user"
    assert "正文" in result.value


async def test_skill_tool_unknown(service: SkillService):
    with pytest.raises(ValueError, match="skill_error"):
        await service.execute("skill", {"name": "nope"}, context={})


# ---------- 提示词注入 ----------


class RecordingLLM(FakeLLMProvider):
    """按轮脚本：默认一轮文本；工具调用测试给多轮脚本。"""

    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[list[StreamEvent]] = [
            [
                StreamEvent(type="start", model="fake-model", provider="fake"),
                StreamEvent(type="text.delta", index=0, text="好"),
                StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=1)),
                StreamEvent(type="end", finish_reason="stop"),
            ]
        ]
        self.rounds = 0

    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        script = self.scripts[min(self.rounds, len(self.scripts) - 1)]
        self.rounds += 1
        for ev in script:
            yield ev.model_copy(deep=True)


@pytest.fixture
async def client(make_harness, tmp_path: Path):
    harness = make_harness()
    harness.fake_llm = RecordingLLM()
    harness.register_fakes()
    code_root = tmp_path / "code"
    code_root.mkdir()
    harness.kernel.config.agent.allowed_roots = [str(code_root)]
    harness.kernel.config.agent.default_workspace = str(code_root)
    bundled = tmp_path / "bundled"
    write_skill(bundled, "fake-bundled", description="自带技能")
    app = create_app(kernel=harness.kernel)
    async with app.router.lifespan_context(app):
        await harness.load(SSE_DIR)
        await harness.load(PLUGIN_DIR)
        await harness.load(Path(REPO_ROOT / "plugins" / "tool_runtime"))
        await harness.load(SKILLS_DIR, config={"user_dir": str(tmp_path / "user"), "bundled_dir": str(bundled)})
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as http:
            yield http, harness, tmp_path
    await harness.stop()


async def test_workspace_skill_injected_into_system_prompt(client):
    http, harness, tmp_path = client
    workspace = tmp_path / "code" / "demo"
    workspace.mkdir()
    write_skill(workspace / ".ade" / "skills", "demo-skill", description="演示用技能")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    resp = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": [{"type": "message", "role": "user", "content": [{"type": "text", "text": "hi"}]}],
        },
    )
    assert resp.status_code == 200, resp.text
    resp.read()
    req = harness.fake_llm.requests[0]  # type: ignore[attr-defined]
    blocks = {block.name: block.text for block in req.system_blocks}
    assert "skills" in blocks
    assert "demo-skill: 演示用技能" in blocks["skills"]
    assert "fake-bundled: 自带技能" in blocks["skills"]


# ---------- api.v1 技能面 ----------


async def test_list_skills_api(client):
    http, _, _ = client
    data = (await http.get("/api/v1/skills")).json()
    assert data["available"] is True
    names = {item["name"]: item for item in data["items"]}
    assert "fake-bundled" in names
    assert names["fake-bundled"]["source"] == "bundled"


async def test_list_skills_with_session_workspace(client):
    http, _, tmp_path = client
    workspace = tmp_path / "code" / "demo2"
    workspace.mkdir()
    write_skill(workspace / ".ade" / "skills", "ws-skill", description="工作区技能")
    session = (await http.post("/api/v1/sessions", json={"workspace": str(workspace)})).json()
    data = (await http.get(f"/api/v1/skills?session_id={session['id']}")).json()
    names = {item["name"]: item for item in data["items"]}
    assert names["ws-skill"]["source"] == "workspace"


async def test_disable_skill_excludes_from_catalog(client):
    http, _, _ = client
    resp = await http.put("/api/v1/skills/fake-bundled", json={"enabled": False})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"name": "fake-bundled", "enabled": False}
    data = (await http.get("/api/v1/skills")).json()
    names = {item["name"]: item for item in data["items"]}
    assert names["fake-bundled"]["enabled"] is False

    # skill 工具仍注册（停用只影响加载，不影响工具本身）
    _, harness, _ = client
    providers = [
        binding.impl
        for binding in harness.kernel.capabilities.providers(TOOL_PROVIDER_CAPABILITY)
        if getattr(binding.impl, "plugin_id", "") == "skills.ade"
    ]
    assert providers
    assert [spec.name for spec in providers[0].tools()] == ["skill"]


async def test_set_skill_unknown_returns_400(client):
    http, _, _ = client
    resp = await http.put("/api/v1/skills/nope", json={"enabled": True})
    assert resp.status_code == 400


async def test_model_loads_skill_body_via_tool(client):
    """验收链路：目录注入 → 模型决定调用 skill → 工具返回正文 → 模型继续。"""
    http, harness, _ = client
    harness.fake_llm.scripts = [  # type: ignore[attr-defined]
        [
            StreamEvent(type="start", model="fake-model", provider="fake"),
            StreamEvent(
                type="tool_call.done",
                call_id="call_skill",
                name="skill",
                arguments={"name": "fake-bundled"},
            ),
            StreamEvent(type="usage", usage=Usage(input_tokens=5, output_tokens=1)),
            StreamEvent(type="end", finish_reason="tool_calls"),
        ],
        [
            StreamEvent(type="start", model="fake-model", provider="fake"),
            StreamEvent(type="text.delta", index=0, text="按技能说明完成"),
            StreamEvent(type="usage", usage=Usage(input_tokens=9, output_tokens=3)),
            StreamEvent(type="end", finish_reason="stop"),
        ],
    ]
    session = (await http.post("/api/v1/sessions", json={})).json()
    resp = await http.post(
        "/api/v1/chat/stream",
        json={
            "session_id": session["id"],
            "items": [{"type": "message", "role": "user", "content": [{"type": "text", "text": "用技能"}]}],
        },
    )
    assert resp.status_code == 200, resp.text
    raw = resp.content.decode("utf-8")
    assert "技能 fake-bundled" in raw
    assert "自带技能" in raw or "正文" in raw
    # 第二轮的请求里带上了工具结果（模型确实看到了技能正文）
    second_request = harness.fake_llm.requests[1]  # type: ignore[attr-defined]
    assert any(item.type == "function_call_output" for item in second_request.items)
    # 轨迹里能看到这次工具调用
    events = (await http.get(f"/api/v1/sessions/{session['id']}/events")).json()["items"]
    types = [event["type"] for event in events]
    assert "tool.call" in types and "tool.result" in types
