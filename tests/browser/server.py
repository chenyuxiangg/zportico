"""Playwright E2E 测试服务：真实 FastAPI/插件 + 假 LLM + 临时数据。

不碰生产数据库/密钥；认证开启；静态产物来自 web/dist。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import uuid

# LiteLLM 默认会从 GitHub 拉远端成本表；E2E 必须完全离线启动。
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
import tempfile
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Request
from fastapi.responses import JSONResponse, Response

from portico.kernel.app import create_app
from portico.kernel.config import VendorConfig
from portico.kernel.harness import FakeLLMProvider, PluginHarness
from portico.kernel.types import StreamEvent, Usage

REPO = Path(__file__).resolve().parents[2]
API_DIR = REPO / "plugins" / "api_v1"
SSE_DIR = REPO / "plugins" / "stream_sse"
TOOL_DIR = REPO / "plugins" / "tool_runtime"
CODE_DIR = REPO / "plugins" / "tools_code"
PRESENT_DIR = REPO / "plugins" / "tools_present"
WEB_DIR = REPO / "plugins" / "web_static"
SKILLS_DIR = REPO / "plugins" / "skills"
MCP_DIR = REPO / "plugins" / "mcp_runtime"
AUTH_DIR = REPO / "plugins" / "auth_worktoken"

PORT = int(os.environ.get("E2E_PORT", "8798"))
PASSWORD = os.environ.get("PORTICO_AUTH_PASSWORD", "e2e-password")


def _call_id(prefix: str) -> str:
    """每次调用生成唯一 call_id：审批记录按 call_id 全局落库，测试间不能复用。"""
    return f"call_e2e_{prefix}_{uuid.uuid4().hex[:8]}"


class E2EFakeLLM(FakeLLMProvider):
    async def stream(self, req):  # type: ignore[override]
        self.requests.append(req)
        # 只看真正的用户输入，忽略 runtime context / instructions 注入消息
        prompt = ""
        for item in reversed(req.items):
            if item.role != "user":
                continue
            text = item.text()
            if text.startswith("Current runtime context") or text.startswith("<system-reminder>"):
                continue
            prompt = text
            break
        has_tool_result = any(
            item.type == "function_call_output" or item.role == "tool" for item in req.items
        )
        if "slowbackground" in prompt:
            # 模拟 iOS 切后台时的长轮：先出一段字，再继续跑（连接可能已被冻结/掐断）。
            yield StreamEvent(type="start", model="fake-model", provider="fake")
            yield StreamEvent(type="text.delta", index=0, text="后台继续生成")
            await asyncio.sleep(2.0)
            yield StreamEvent(type="text.delta", index=0, text="E2E_BG_OK")
            yield StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=2))
            yield StreamEvent(type="end", finish_reason="stop")
            return
        yield StreamEvent(type="start", model="fake-model", provider="fake")
        called = {
            item.name for item in req.items if item.type == "function_call" and item.name
        }
        if "widecontent" in prompt:
            # 复现 iOS 横向滚动条：超长不可断词的 token、超长代码行、宽表格、长 URL
            long_token = "a" * 160
            long_url = "https://example.com/" + "/".join(["segment" + str(i) for i in range(24)])
            table_row = "| 列A | 列B |\n| --- | --- |\n" + "".join(
                f"| {long_token[:40]}-{i} | {long_url[:60]}-{i} |\n" for i in range(3)
            )
            body = "\n\n".join(
                (
                    f"长 token：{long_token}",
                    f"长 URL：{long_url}",
                    "长代码行：\n\n```text\n" + ("x" * 200) + "\n" + ("y" * 200) + "\n```",
                    "宽表格：\n\n" + table_row,
                    "行内代码：`/very/long/path/" + ("d" * 120) + "`",
                )
            )
            yield StreamEvent(type="text.delta", index=0, text=body)
            yield StreamEvent(type="text.delta", index=0, text="\n\nE2E_WIDE_OK")
            yield StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=2))
            yield StreamEvent(type="end", finish_reason="stop")
            return
        if "htmlwrite" in prompt and not has_tool_result:
            yield StreamEvent(
                type="tool_call.done",
                call_id=_call_id("htmlwrite"),
                name="write",
                arguments={
                    "path": "preview.html",
                    "content": (
                        "<!doctype html><html><body><h1>Hello Preview</h1>"
                        "<p id=\"ok\">rendered-in-iframe</p></body></html>"
                    ),
                },
                raw={"requires_approval": True},
            )
            yield StreamEvent(type="end", finish_reason="tool_calls")
            return
        if "htmlpresent" in prompt:
            if not has_tool_result:
                yield StreamEvent(
                    type="tool_call.done",
                    call_id=_call_id("htmlpresent_write"),
                    name="write",
                    arguments={
                        "path": "preview.html",
                        "content": (
                            "<!doctype html><html><body><h1>Hello Preview</h1>"
                            "<p id=\"ok\">rendered-in-iframe</p></body></html>"
                        ),
                    },
                    raw={"requires_approval": True},
                )
                yield StreamEvent(type="end", finish_reason="tool_calls")
                return
            if "present" not in called:
                yield StreamEvent(
                    type="tool_call.done",
                    call_id=_call_id("htmlpresent"),
                    name="present",
                    arguments={"path": "preview.html", "title": "HTML 预览"},
                    raw={"requires_approval": False},
                )
                yield StreamEvent(type="end", finish_reason="tool_calls")
                return
        if "diffwrite" in prompt and not has_tool_result:
            yield StreamEvent(
                type="tool_call.done",
                call_id=_call_id("diffwrite"),
                name="write",
                arguments={"path": "demo.txt", "content": "hello\ndiff\n"},
                raw={"requires_approval": True},
            )
            yield StreamEvent(type="end", finish_reason="tool_calls")
            return
        if "longquestion" in prompt and not has_tool_result:
            # 手机端长提问：1200+ 字符、300 字符无空格串、多行、两个 80+ 字符选项。
            # 用来验证抽屉不把输入框顶出视口、问题可折叠、长选项可换行。
            long_token = "https://example.com/" + "z" * 300
            body = (
                "请确认这条长提问在手机窄屏下的排版与交互，并选择一个方案。\n"
                + (
                    "这是一段用于验证长提问折叠与抽屉内部滚动行为的说明文字，"
                    "需要确认它不会把输入框和回答按钮顶出视口。"
                )
                * 18
                + "\n\n无空格长串（300 字符）："
                + long_token
                + "\n\n"
                + "第二段继续补充上下文，确认展开与收起之后仍然可以正常回答。" * 12
                + "\n请选择下面的方案，或直接输入你的答复。"
            )
            yield StreamEvent(
                type="tool_call.done",
                call_id=_call_id("longquestion"),
                name="ask_user",
                arguments={
                    "question": body,
                    "options": [
                        "方案一：优先保证抽屉不遮挡输入框与回答按钮，问题默认折叠成四行，"
                        "展开后在抽屉内部滚动，长选项按可用宽度折行。"
                        "如果内容仍然过长，用户应能在抽屉内滚动查看完整问题与所有选项。",
                        "方案二：保持问题全文可见但限制抽屉最大高度，同时让输入行保持可点，"
                        "选项按钮不能被最长的那个撑宽。"
                        "窄屏下允许选项分多行显示，但不能截断到看不清完整含义，"
                        "同时保留足够的点击高度与间距。",
                    ],
                },
                raw={"requires_approval": False},
            )
            yield StreamEvent(type="end", finish_reason="tool_calls")
            return
        if "approval" in prompt and not has_tool_result:
            yield StreamEvent(
                type="tool_call.done",
                call_id=_call_id("approval"),
                name="write",
                arguments={"path": "e2e.txt", "content": "approved\n"},
                raw={"requires_approval": True},
            )
            yield StreamEvent(type="end", finish_reason="tool_calls")
            return
        yield StreamEvent(type="text.delta", index=0, text="E2E_OK")
        yield StreamEvent(type="usage", usage=Usage(input_tokens=3, output_tokens=2))
        yield StreamEvent(type="end", finish_reason="stop")


async def prepare() -> tuple[PluginHarness, object]:
    root = Path(tempfile.mkdtemp(prefix="zportico-e2e-"))
    code = root / "code"
    code.mkdir()
    demo_repo = code / "demo-repo"
    demo_repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(demo_repo)], check=True)
    subprocess.run(
        ["git", "-C", str(demo_repo), "config", "user.email", "e2e@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(demo_repo), "config", "user.name", "e2e"], check=True)
    (demo_repo / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(demo_repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(demo_repo), "commit", "-qm", "init"], check=True)
    models = root / "models.yaml"
    models.write_text(
        "models:\n  smart:\n    - {provider: fake, model: fake-model, priority: 1}\n"
        "routing:\n  default: smart\n",
        encoding="utf-8",
    )
    config = root / "portico.yaml"
    config.write_text(
        "root: {root}\n"
        "data_dir: {root}/data\n"
        "web:\n  dist: {dist}\n"
        "models_file: {models}\n"
        "agent:\n"
        "  allowed_roots:\n    - {code}\n"
        "  default_workspace: {code}\n"
        "  deliverable_extensions: [.txt, .md, .html]\n"
        # 插件配置必须落盘（不能只塞内存）：apply_settings() 会用磁盘上的 plugins 段
        # 整体替换内存里的，只在内存里给的话，别的用例保存一次设置就会把这两项冲掉，
        # 之后 MCP 重载读到默认注册表路径、技能插件写进真实 ~/.ade。
        "plugins:\n"
        "  skills.ade:\n"
        "    config:\n"
        "      user_dir: {skills}\n"
        "  mcp.runtime:\n"
        "    config:\n"
        "      registry_path: {mcp_registry}\n"
        "".format(
            root=root,
            dist=REPO / "web" / "dist",
            models=models,
            code=code,
            skills=root / "skills",
            mcp_registry=root / "mcp_servers.json",
        ),
        encoding="utf-8",
    )
    os.environ["PORTICO_AUTH_PASSWORD"] = PASSWORD
    harness = PluginHarness(root=root)
    harness.fake_llm = E2EFakeLLM()
    harness.kernel.config.models_file = models
    harness.kernel.config_path = config
    # 一个「不要求密钥」的厂商：目录里仍有型号（extra_models），用来验「模型菜单」
    # 与「思考强度档位选择器」的界面。配置是代码装配的，portico.yaml 不参与。
    # 这里不能写「有 key 引用但解析不到」：那种厂商现在按目录语义不列型号
    # （查了也调不了），菜单会是空的，档位选择器就没东西可验。
    harness.kernel.config.vendors = [
        VendorConfig(
            provider="minimax",
            name="MiniMax",
            base_url="https://api.minimax.cn/v1",
            key="",
            extra_models=["MiniMax-M4", "MiniMax-M3"],
        )
    ]
    harness.kernel.config.web.dist = str(REPO / "web" / "dist")
    harness.kernel.config.agent.allowed_roots = [str(code)]
    harness.kernel.config.agent.default_workspace = str(code)
    # 假模型写的是 demo.txt，默认白名单只文档类后缀；显式放开 .txt，
    # 顺带让 E2E 走一遍「配置 → /turn-files 过滤」的真实链路。
    harness.kernel.config.agent.deliverable_extensions = [".txt", ".md", ".html"]
    harness.register_fakes()
    print("e2e: create app", flush=True)
    app = create_app(kernel=harness.kernel)

    @app.post("/e2e/mcp")
    async def e2e_mcp(request: Request) -> Any:
        """一个最小的 Streamable HTTP MCP server，供「拉取工具」用例走真实网络。

        只实现 initialize / notifications/initialized / tools/list 三条；响应是 JSON，
        SSE 分支由单测覆盖（tests/plugins/mcp_runtime/test_mcp_transports.py）。
        """
        payload = await request.json()
        if "id" not in payload:  # 通知：202 且无响应体
            return Response(status_code=202)
        if payload.get("method") == "initialize":
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "serverInfo": {"name": "e2e-mcp", "version": "1"},
                    },
                },
                headers={"Mcp-Session-Id": "e2e-session"},
            )
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "tools": [
                        {
                            "name": "hello",
                            "description": "远程 MCP 的示例工具",
                            "inputSchema": {"type": "object", "properties": {}},
                        }
                    ]
                },
            }
        )

    @app.get("/api/v1/e2e/info")
    async def e2e_info() -> dict[str, Any]:
        return {
            "workspace": str(code / "project-sync"),
            "repo_url": str(demo_repo),
            "mcp_url": f"http://127.0.0.1:{PORT}/e2e/mcp",
        }

    print("e2e: startup", flush=True)
    await harness.kernel.startup(app)
    for name, directory in (
        ("api", API_DIR), ("sse", SSE_DIR), ("tools", TOOL_DIR),
        ("code", CODE_DIR), ("present", PRESENT_DIR),
    ):
        print(f"e2e: load {name}", flush=True)
        await harness.load(directory)
    # 工作令牌：默认 bound，不绑令牌的会话走旧行为；E2E 只验证界面与绑定链路。
    # 必须在 web_static 挂到 / 之前加载，否则 /api/v1/work-tokens 会被静态路由吃掉。
    await harness.load(
        AUTH_DIR,
        config={
            "mode": "bound",
            "grantable_secrets": ["github_pat_e2e"],
            "allowed_repo_hosts": ["github.com"],
        },
    )
    await harness.load(WEB_DIR)
    # 技能与 MCP：上传/注册表都写临时目录，用例之间互不影响，也不碰真实 ~/.ade
    await harness.load(SKILLS_DIR, config={"user_dir": str(root / "skills")})
    await harness.load(MCP_DIR, config={"registry_path": str(root / "mcp_servers.json")})
    return harness, app


def main() -> None:
    harness, app = asyncio.run(prepare())
    print(f"E2E server http://127.0.0.1:{PORT} password={PASSWORD}", flush=True)
    try:
        uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
    finally:
        asyncio.run(harness.stop())


if __name__ == "__main__":
    main()
