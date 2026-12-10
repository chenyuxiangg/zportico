"""代码 agent 的系统提示词组装（ADE M1-e，纯函数便于测试）。

api.v1 在构造 `CanonicalRequest` 时，如果请求没有带系统块，就注入这里产出的
最小集：角色 / 工作区 / 工具规则 / 指令文件（`AGENTS.md` / `CLAUDE.md`）。
客户端显式给了系统块时不覆盖——Portico 只做缺省装配，不接管。
"""

from __future__ import annotations

import datetime as _dt
from pathlib import Path

from .types import SystemBlock

#: 指令文件按顺序取第一个命中的，最多读这么多字节。
INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md")
INSTRUCTION_MAX_BYTES = 8192

#: 块名与排序。数值越小越靠前；与插件注入块（order=100 起）错开。
ORDER_ROLE = 10
ORDER_WORKSPACE = 20
ORDER_TOOL_RULES = 30
ORDER_INSTRUCTIONS = 40


def build_role_block(*, now: _dt.datetime | None = None) -> SystemBlock:
    today = (now or _dt.datetime.now()).strftime("%Y-%m-%d")
    return SystemBlock(
        name="role",
        order=ORDER_ROLE,
        source="portico.prompt",
        text=(
            "你是 Portico 代码 agent，在一个网页版开发环境里替用户完成代码任务。\n"
            f"今天的日期是 {today}。"
            "你有一组受控工具：read / glob / grep 只读；write / edit / bash 需要用户逐次批准。"
        ),
    )


def build_workspace_block(workspace: str | Path) -> SystemBlock:
    root = str(Path(workspace).expanduser().resolve())
    return SystemBlock(
        name="workspace",
        order=ORDER_WORKSPACE,
        source="portico.prompt",
        text=(
            f"当前会话的工作区是 {root}。\n"
            "所有工具的相对路径都以它为根；工作区之外的读写会被拒绝，不要尝试。"
        ),
    )


def build_tool_rules_block() -> SystemBlock:
    return SystemBlock(
        name="tool_rules",
        order=ORDER_TOOL_RULES,
        source="portico.prompt",
        text=(
            "工具使用规则：\n"
            "1. 动手改代码前先用 glob/grep/read 摸清相关文件；改动尽量用 edit（精确替换），"
            "只有新建文件才用 write。\n"
            "2. edit 的 old_string 必须与文件内容逐字一致且唯一；匹配多处时扩大上下文，"
            "确实要全改才传 replace_all=true。\n"
            "3. 改完代码要跑测试或构建（bash）验证；失败就修，直到通过。\n"
            "4. 写操作与命令都会弹给用户确认：危险命令先在正文里说明意图。\n"
            "5. 路径相对工作区表达；敏感文件（.env*、*.pem、id_rsa*、.git/、node_modules/）默认不可见。"
        ),
    )


def load_instruction_text(workspace: str | Path) -> str | None:
    """读工作区根目录的 AGENTS.md / CLAUDE.md（第一个存在的），最多 8 KiB。"""
    root = Path(workspace).expanduser()
    for name in INSTRUCTION_FILES:
        candidate = root / name
        try:
            if candidate.is_file():
                data = candidate.read_bytes()[:INSTRUCTION_MAX_BYTES]
                return data.decode("utf-8", errors="replace")
        except OSError:
            continue
    return None


def build_instruction_block(workspace: str | Path) -> SystemBlock | None:
    """工作区里的指令文件块；没有指令文件时返回 None（不注入空块）。"""
    text = load_instruction_text(workspace)
    if not text or not text.strip():
        return None
    name = "instructions"
    return SystemBlock(
        name=name,
        order=ORDER_INSTRUCTIONS,
        source="portico.prompt",
        text=f"以下是工作区里给 agent 的补充指令（{INSTRUCTION_FILES[0]} / {INSTRUCTION_FILES[1]}）：\n\n{text}",
    )


def build_system_blocks(
    *,
    workspace: str | Path | None,
    tools: list[str] | None = None,
    now: _dt.datetime | None = None,
) -> list[SystemBlock]:
    """组装缺省系统块。workspace 为空时跳过工作区与指令块（普通会话不受影响）。"""
    blocks: list[SystemBlock] = [build_role_block(now=now)]
    if tools:
        blocks[0] = SystemBlock(
            name="role",
            order=ORDER_ROLE,
            source="portico.prompt",
            text=blocks[0].text + f" 本会话可用的工具：{'、'.join(tools)}。",
        )
    if workspace:
        blocks.append(build_workspace_block(workspace))
        blocks.append(build_tool_rules_block())
        instruction = build_instruction_block(workspace)
        if instruction is not None:
            blocks.append(instruction)
    return blocks
