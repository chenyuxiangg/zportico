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
from portico.kernel.types import CanonicalRequest, StreamEvent, ToolDef, Usage

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS_DIR = REPO_ROOT / "plugins" / "skills"
BUNDLED = SKILLS_DIR / "bundled" / "skills"
PLUGIN_DIR = REPO_ROOT / "plugins" / "api_v1"
SSE_DIR = REPO_ROOT / "plugins" / "stream_sse"

import sys  # noqa: E402

sys.path.insert(0, str(SKILLS_DIR))
from portico_skills import (  # noqa: E402
    Plugin,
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
    assert "目录只是摘要" in blocks["skills"]
    assert "demo-skill: 演示用技能" in blocks["skills"]
    assert "fake-bundled: 自带技能" in blocks["skills"]


async def test_catalog_requires_skill_tool():
    """skill 工具被访问策略过滤时，目录不应注入。"""

    class _Catalog:
        def catalog(self, workspace: str | None = None) -> str:
            return "- demo: 演示技能"

    plugin = Plugin()
    plugin._service = _Catalog()  # type: ignore[assignment]  # noqa: SLF001 - 单测注入
    without = await plugin.inject_catalog(
        CanonicalRequest(id="r1", trace_id="r1", model="m", tools=[])
    )
    assert without is None

    with_tool = await plugin.inject_catalog(
        CanonicalRequest(
            id="r2",
            trace_id="r2",
            model="m",
            tools=[ToolDef(name="skill")],
        )
    )
    assert with_tool is not None
    assert any(block.name == "skills" for block in with_tool.system_blocks)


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


# ---------- 上传安装 / 删除（设置页） ----------


def _zip_bytes(files: dict[str, str]) -> bytes:
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


SKILL_MD = "---\nname: {name}\ndescription: {description}\n---\n\n{body}\n"


def test_install_single_skill_md(service: SkillService):
    data = SKILL_MD.format(name="uploaded", description="上传来的", body="步骤").encode()
    result = service.install("SKILL.md", data)
    assert result["installed"] == ["uploaded"]
    skill = service.load("uploaded")
    assert skill.description == "上传来的"
    assert skill.source == "user"


def test_install_zip_with_folder_prefix(service: SkillService):
    data = _zip_bytes(
        {
            "my-skill/SKILL.md": SKILL_MD.format(
                name="my-skill", description="打包来的", body="正文"
            ),
            "my-skill/references/extra.md": "参考",
        }
    )
    result = service.install("bundle.zip", data)
    assert result["installed"] == ["my-skill"]
    directory = Path(service.user_dir) / "my-skill"
    assert (directory / "references" / "extra.md").is_file()
    assert "打包来的" in service.catalog()


def test_install_zip_multiple_skills(service: SkillService):
    data = _zip_bytes(
        {
            "a-skill/SKILL.md": SKILL_MD.format(name="a-skill", description="甲", body="A"),
            "b-skill/SKILL.md": SKILL_MD.format(name="b-skill", description="乙", body="B"),
        }
    )
    assert service.install("two.zip", data)["installed"] == ["a-skill", "b-skill"]


def test_install_conflict_needs_overwrite(service: SkillService):
    data = SKILL_MD.format(name="dupe", description="第一版", body="x").encode()
    service.install("SKILL.md", data)
    with pytest.raises(SkillError, match="已存在同名技能"):
        service.install("SKILL.md", data)
    newer = SKILL_MD.format(name="dupe", description="第二版", body="y").encode()
    result = service.install("SKILL.md", newer, overwrite=True)
    assert result["replaced"] == ["dupe"]
    assert service.load("dupe").description == "第二版"


def test_install_rejects_zip_slip(service: SkillService):
    data = _zip_bytes(
        {
            "../escape/SKILL.md": SKILL_MD.format(name="escape", description="逃逸", body="x"),
            "ok-skill/SKILL.md": SKILL_MD.format(name="ok-skill", description="正常", body="y"),
        }
    )
    result = service.install("evil.zip", data)
    # 越界条目被丢弃，正常的那个照常装；用户目录之外没有落下任何东西
    assert result["installed"] == ["ok-skill"]
    assert not (Path(service.user_dir).parent / "escape").exists()


def test_install_rejects_invalid_skill_md(service: SkillService):
    """description 必填：不合规就整批不落盘，别留下半个技能目录。"""
    bad = b"---\nname: no-description\n---\nbody\n"
    with pytest.raises(SkillError, match="不合法"):
        service.install("SKILL.md", bad)
    leftovers = [p.name for p in Path(service.user_dir).iterdir() if p.name != "user-skill"]
    assert leftovers == []


def test_install_single_md_names_dir_by_frontmatter(service: SkillService):
    """单文件上传时目录名取 frontmatter 的 name；文件本身必须是 SKILL.md。"""
    data = SKILL_MD.format(name="renamed", description="改名", body="x").encode()
    with pytest.raises(SkillError, match="只接受"):
        service.install("whatever.md", data)
    assert service.install("SKILL.md", data)["installed"] == ["renamed"]


def test_install_rejects_non_skill_file(service: SkillService):
    with pytest.raises(SkillError, match="只接受"):
        service.install("notes.txt", b"hello")


def test_install_rejects_oversized(service: SkillService):
    with pytest.raises(SkillError, match="上限"):
        service.install("big.zip", b"x" * (5 * 1024 * 1024 + 1))


def test_delete_only_user_skills(service: SkillService):
    data = SKILL_MD.format(name="temp-skill", description="临时", body="x").encode()
    service.install("SKILL.md", data)
    assert service.delete("temp-skill")["deleted"] is True
    assert not (Path(service.user_dir) / "temp-skill").exists()

    with pytest.raises(SkillError, match="只能删除"):
        service.delete("bundled-skill")
    with pytest.raises(SkillError, match="未知技能"):
        service.delete("nope")


def test_list_marks_removable(service: SkillService):
    data = SKILL_MD.format(name="mine", description="我的", body="x").encode()
    service.install("SKILL.md", data)
    items = {item["name"]: item for item in service.list()}
    assert items["mine"]["removable"] is True
    assert items["bundled-skill"]["removable"] is False


async def test_upload_skill_api(client):
    http, _, _ = client
    data = SKILL_MD.format(name="api-skill", description="接口上传", body="正文").encode()
    resp = await http.post(
        "/api/v1/skills",
        content=data,
        headers={"x-portico-filename": "SKILL.md", "content-type": "text/markdown"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["installed"] == ["api-skill"]

    listing = (await http.get("/api/v1/skills")).json()
    names = {item["name"]: item for item in listing["items"]}
    assert names["api-skill"]["source"] == "user"
    assert names["api-skill"]["removable"] is True
    assert listing["upload_dir"].endswith("user")

    # 删掉后列表里就没了
    deleted = await http.delete("/api/v1/skills/api-skill")
    assert deleted.status_code == 200, deleted.text
    again = (await http.get("/api/v1/skills")).json()
    assert "api-skill" not in {item["name"] for item in again["items"]}


async def test_upload_skill_api_requires_filename(client):
    http, _, _ = client
    resp = await http.post("/api/v1/skills", content=b"x")
    assert resp.status_code == 400
    assert "文件名" in resp.json()["error"]["message"]


async def test_upload_skill_api_rejects_bad_skill(client):
    http, _, _ = client
    resp = await http.post(
        "/api/v1/skills",
        content=b"---\nname: Bad_Name\ndescription: x\n---\n",
        headers={"x-portico-filename": "SKILL.md"},
    )
    assert resp.status_code == 400


async def test_delete_bundled_skill_api_is_400(client):
    http, _, _ = client
    resp = await http.delete("/api/v1/skills/fake-bundled")
    assert resp.status_code == 400
    assert "只能删除" in resp.json()["error"]["message"]


# ---------- 目录块只在这一轮真的有 skill 工具时才注入 ----------


def _request_with_tools(*names: str) -> CanonicalRequest:
    return CanonicalRequest(
        id="req_1",
        trace_id="trace_1",
        model="fake-model",
        tools=[ToolDef(name=name) for name in names],
    )


async def test_catalog_not_injected_when_skill_tool_is_absent(service: SkillService):
    """工具集里没有 skill：目录块不注入——否则是在教模型调一个不存在的工具。

    线上真实事故：工作令牌把 skill 排除后，目录块照旧注入，提示词宣传了一个请求里
    并没有的工具。
    """
    plugin = Plugin()
    plugin._service = service  # noqa: SLF001 - 只测 hook 本身，不起整套插件

    assert await plugin.inject_catalog(_request_with_tools("read", "bash")) is None


async def test_catalog_injected_and_declares_the_skill_tool(service: SkillService):
    plugin = Plugin()
    plugin._service = service  # noqa: SLF001 - 只测 hook 本身，不起整套插件

    out = await plugin.inject_catalog(_request_with_tools("read", "skill"))

    assert out is not None
    block = next(item for item in out.system_blocks if item.name == "skills")
    assert block.advertises == ["skill"]
    assert "skill 工具" in block.text
    assert "user-skill" in block.text
