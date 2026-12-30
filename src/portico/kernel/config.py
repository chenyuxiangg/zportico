"""内核配置：`~/.portico/portico.yaml`。

插件各自的配置由插件自己的 Pydantic 模型校验；这里只负责内核级配置、
环境变量插值与路径解析。
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .errors import ConfigError

LOGGER = logging.getLogger("portico")

_ENV_RE = re.compile(r"\$\{env:([A-Za-z_][A-Za-z0-9_]*)\}")

# 配置里写的厂商名 → LiteLLM 认的厂商前缀。
# litellm 只认自己的命名（智谱是 zai 不是 zhipuai，Kimi 是 moonshot 不是 kimi）。
LITELLM_PROVIDER_ALIASES: dict[str, str] = {
    "zhipu": "zai",
    "zhipuai": "zai",
    "google": "gemini",
    "google_genai": "gemini",
    "qwen": "dashscope",
    "alibaba": "dashscope",
    "azure_openai": "azure",
    "kimi": "moonshot",
    "openai_compatible": "openai",
}


def repo_root() -> Path:
    """代码仓库根目录（src/portico/kernel/config.py 往上三层）。"""
    return Path(__file__).resolve().parents[3]


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = 8787
    workers: int = 1
    #: 优雅停机等待连接关闭的上限（秒）。0 表示不设上限（旧行为）。
    #: 自部署重启时浏览器 SSE 会一直挂着，不设上限就会被 systemd 的
    #: TimeoutStopSec（默认 90s）SIGKILL——跳过关机收口和写者租约释放，
    #: 新进程的启动对账/收件箱派发会被残留租约挡住。
    shutdown_timeout_s: float = 10.0


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dir: str = "data"
    sqlite: str = "portico.db"
    vectors: str = "vectors"
    duckdb: str = "analytics.duckdb"
    files: str = "files"


class WebConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dist: str = "web/dist"


class CatalogConfig(BaseModel):
    """模型目录的可见性策略：只把「能对话、实测可用」的型号摆给用户。"""

    model_config = ConfigDict(extra="forbid")

    #: 只保留能对话的类别（text / multimodal）。向量、图像、视频、语音、重排
    #: 选中了也发不出 chat/completions，只会把选择器撑满噪音。
    chat_only: bool = True
    #: `portico models probe` 写出的实测可用清单。
    #: 留空 = 与 models.yaml 同目录的 `models.usable.yaml`。
    #: 清单存在时只展示清单里的型号；清单里没出现过的厂商不裁剪。
    keep_list: str = ""


#: 已移除的 agent 字段：读到就忽略并告警，避免升级后 extra=forbid 起不来。
_REMOVED_AGENT_FIELDS = {
    "max_rounds": "改用单轮预算与 goal 轮次上限",
    "quality_gate_commands": "质量门已移除，发布前检查改由 AGENTS.md 指导 agent 自己执行",
    "quality_gate_timeout_s": "质量门已移除",
    "self_dev": "自开发模式已移除（发布只由 git_merge / git_push_main / git_tag 执行）",
    "self_dev_repo": "自开发模式已移除",
    "stall_reminder_rounds": "停滞看门狗已移除，不再限制只读回合",
    "stall_stop_rounds": "停滞看门狗已移除，不再限制只读回合",
    "no_progress_stop_rounds": "无进展熔断已移除：改成只提醒，停不停由单轮预算与用户决定",
}

#: 「本轮产出」卡片默认收的后缀：文档类产物，含用户点名要的 9 种。
#: 顺序即界面上的展示顺序（保存后原样写回，不做重排）。
DEFAULT_DELIVERABLE_EXTENSIONS: tuple[str, ...] = (
    ".html",
    ".docx",
    ".doc",
    ".ppt",
    ".pptx",
    ".md",
    ".xlsx",
    ".xls",
    ".svg",
)

#: 后缀里不可能出现的字符：路径分隔符、空白、通配符。出现即拒绝——
#: 这一项是「后缀白名单」，不是 glob 模式，`*.html` 之类的写法只会让人以为生效了。
_EXTENSION_BAD_CHARS = set("*?[]/\\ \t\r\n")


def normalize_extensions(values: list[str] | tuple[str, ...]) -> list[str]:
    """后缀列表规范化：去空白 → 补前导点 → 小写 → 去重（保序）。

    空列表合法（= 不按后缀过滤）；非法项抛 `ValueError`，由 pydantic 或
    `SettingsWriter` 转成带说明的 400。
    """
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError(f"后缀必须是字符串，收到 {type(raw).__name__}")
        text = raw.strip().lower()
        if not text:
            continue
        if any(char in _EXTENSION_BAD_CHARS for char in text):
            raise ValueError(f"后缀 {raw!r} 含非法字符（只能是 .md / txt 这样的后缀）")
        if not text.startswith("."):
            text = "." + text
        if text == ".":
            raise ValueError("后缀不能只有一个点")
        if text in seen:
            continue
        seen.add(text)
        cleaned.append(text)
    return cleaned


class AgentConfig(BaseModel):
    """代码 agent 的运行边界（ADE，见 docs/design/ade-design-v1.html §5）。

    `allowed_roots` 是用户允许 agent 碰的顶层目录；会话工作区（以及后续的
    worktree）必须落在其中之一，服务端校验后落库，模型与前端都不能指定别的路径。
    """

    model_config = ConfigDict(extra="forbid")

    allowed_roots: list[str] = Field(default_factory=lambda: ["~/code"])
    #: 不选工作区时新建会话的缺省目录（必须是 allowed_roots 之一）。
    default_workspace: str = "~/code"
    #: 每会话一个 worktree 的存放位置（相对各仓库根）。
    worktrees_root: str = ".ade/worktrees"
    #: 拉取 GitHub 仓库时走的中转（镜像）前缀，例如 `https://gh-proxy.com`。
    #: 只改写 github.com / git@github.com 的地址；镜像克隆成功后 origin 仍写回
    #: GitHub 的原始 HTTPS 地址，push 不受影响。镜像失败会自动回退直连。
    #: 留空 = 直连 GitHub（大陆机房直连常见 30–50 KB/s，大仓库会撞 300s 克隆超时）。
    git_mirror: str = ""
    #: 单个 turn 的输入 token 预算（工具循环里每个模型回合累加）；0 = 不限制。
    #: 超限时管线停下来把账单与进度讲清楚，等用户回复怎么继续，不自动续跑。
    #: 默认 22M 取线上 202 个 turn 的 p95（p50 1.6M / p90 13.9M / p99 34.8M）：
    #: 只拦极端长跑，正常的大改不会撞线；嫌紧就在设置里调大或设 0。
    #: 这条是「数字到了就停」的硬边界，语义确定、可复现，不猜模型动机。
    max_turn_input_tokens: int = 22_000_000
    #: 单个 turn 的费用预算（币种跟 meter 的 pricing.currency / 价目表，默认 CNY）；0 = 不限制。
    #: 需要配好价目表才有意义（现在内置价目表已覆盖多数国内型号）；算不出费用时按 token 预算兜底。
    max_turn_cost: float = 0.0
    #: 单轮模型轮次上限（一条用户消息里「模型回合 → 工具回合」的循环次数）；0 = 不限。
    #: token 预算管不到「短上下文但很多轮」的长跑：线上 sess_af504f650fd04a21 一轮
    #: 370 回合、28 分钟，退化（动作复读）出现在第 ~340 回合，而输入 token 从未越线。
    #: 到线走的是同一套 budget 暂停（不是失败）：给报告、等用户决定继续/收尾。
    max_turn_rounds: int = 0
    #: 页面挂起/断网后（这一轮没有任何读者）自动收紧的输入 token 预算；
    #: 0 = 不额外限制（仍受上面的全局预算约束）。读者回来后自动恢复全局预算。
    detached_max_turn_input_tokens: int = 0
    #: 页面挂起/断网后的费用预算；0 = 不额外限制。与全局预算取更严的那个。
    detached_max_turn_cost: float = 0.0
    #: 模型只回一句「接下来要做…：」却没发任何工具调用就收尾时，本轮最多追加
    #: 几次「继续，直接做」的催促；0 = 关闭。线上真实退化：flash 类模型在长上下文
    #: 下会停在「：」后面直接结束本轮，用户只能自己补一句「继续」。
    dangling_nudge_limit: int = 2
    #: 模型把工具调用写成文本标记（DSML 等）时，同一 turn 里先自动重试几次：
    #: 每次把命中标记的正文换成占位、注入一条格式纠正，再跑一轮。0 = 直接判失败
    #: （0.1.143 的旧行为）。线上真实链条：22:38 的闭标签残片漏判后留在上下文，
    #: 22:49 模型照抄，整轮被 ToolCallMarkup 判死。
    markup_retry_limit: int = 1
    #: 文本标记是**完整块**时，先尝试解析回真正的工具调用直接执行（零成本、确定性），
    #: 解析失败才走上面的重试。解析门槛见 `kernel/tool_markup.parse_dsml_calls`
    #: （配平、单一 invoke、工具名/参数在本次请求的 schema 内、块后无正文、不在围栏里）。
    markup_parse_recover: bool = True
    #: 催促用尽后仍只回计划（finish_reason=dangling）：若没有 armed goal 但 todo
    #: 里还有未完成项，自动建一个最多这么多轮的 goal 把活接着做完；0 = 不自动续。
    dangling_auto_continue_rounds: int = 4
    #: 打转提醒：连续这么多轮「读到的都是已读内容、没改文件、没写正文」，就给模型
    #: 注入一条提醒，点名重复读的地方，要求换角度或直接动手；0 = 关闭。
    #: 只提醒、绝不收口——停不停由单轮预算与用户决定（对齐 DSH：DSH 核心不判进展，
    #: 退化只由 dsh-repeat-tool-reminder 提醒；限制失控轮次是宿主/用户的显式策略）。
    no_progress_nudge_rounds: int = 6
    #: 压缩抖动提醒：一轮里上下文被压缩这么多次，就提醒一次「瓶颈是上下文装不住，
    #: 先把结论落盘」；只提醒、不收口。0 = 关闭。真实案例 sess_ebc226ac28b04bac：
    #: 342 轮、26 次压缩、16M 输入 token、0 行改动（根因是压缩抖动，靠第 2 步的
    #: 压缩保热数据解决；这里只负责让模型/用户尽早看见）。
    no_progress_compaction_rounds: int = 6
    #: 只读长跑提醒：连续这么多轮没有可见正文、也还没动过文件，就提醒一次
    #: 「先给一句判断或先落盘」；只提醒、不收口。0 = 关闭。
    no_progress_silence_rounds: int = 20
    #: 退化正文（短行复读）折叠：助手正文退化成「现在调用。执行。好。」这类
    #: 一串 ≤8 字的动作碎片时，入库前替换成一句占位，**下一轮不再看到自己的复读**。
    #: 线上案例 sess_af504f650fd04a21：8 条碎片连发、每条后面都跟着合法工具调用，
    #: 字符级判据与悬空计划判据都不命中，退化靠回灌自我强化了 4 分钟。
    filler_loop_guard: bool = True
    #: 同一 turn 里为「退化正文」注入几次「直接发调用或给结论」的提醒；
    #: 0 = 只折叠、不提醒。折叠本身已经切断回灌，提醒只是让模型尽快回到正轨。
    filler_nudge_limit: int = 2
    #: 收尾时 todo 里还有未完成项（实际可能早已做完、只是没勾）就在本轮结束前
    #: 提醒模型一次「做完的调用 todo_write 勾掉」。只提醒一次，不强制续跑。
    todo_close_reminder: bool = True
    #: 正文以问号收尾（模型在等用户回答）时是否仍发收尾提醒。开了之后提醒会
    #: 换一套说法：不催模型继续动手，只要求把其实已经做完的项标成 completed。
    #: 关掉即回退到「问号结尾就完全不提醒」。线上真实漏账：sess_ebc226ac28b04bac
    #: 一轮里 tag 推了、CI 全绿、镜像推了，最后一句「需要我后续跟进吗？」把提醒整个
    #: 挡掉，任务树停在 3/4 = 75% 再没结过。
    #: 注意：UI 保存 agent 段是整体重写（未提交字段按默认值写回），所以把它关掉之后
    #: 别再从 UI 保存 agent 段，否则会被写回 true。
    todo_close_reminder_on_question: bool = True
    #: 用户直接发起的轮次里，todo 还有多个未完成项（或指令像长任务）时，
    #: 自动创建并 arm 一个 goal，让 goal round driver 接管后续续行。
    auto_goal: bool = True
    #: 自动建 goal 的门槛：todo 里至少有多少个 pending/in_progress。
    auto_goal_min_pending_todos: int = 2
    #: 自动建 goal 时的默认轮次上限；0 = 不设固定上限（默认），由单轮预算和
    #: 用户停止兜底。显式正数仍是可选硬上限。
    auto_goal_max_rounds: int = 0
    #: 进程重启后对中断轮的处理：off（只对账）/ ask（默认，等用户继续）/
    #: resume（自动排一条续跑消息，等价 DSH 的 session-auto-resume）。
    auto_resume: Literal["off", "ask", "resume"] = "ask"
    #: 只自动续跑最近这么多秒内开始的中断轮；0 = 不按时间过滤。
    auto_resume_max_age_s: int = 86400
    #: 上一进程在 settleMs 内就退出（疑似崩溃循环）时使用的策略。
    auto_resume_unsettled: Literal["off", "ask", "resume"] = "ask"
    #: 进程启动后多久算「稳定运行」；用于区分普通重启与崩溃循环。
    auto_resume_settle_ms: int = 60000
    #: 同时恢复多少个会话。
    auto_resume_concurrency: int = 2
    #: 恢复卡一次最多列多少个未决会话。
    auto_resume_selection_limit: int = 10
    command_timeout_s: int = 120
    max_output_chars: int = 20000
    #: `tools.subagent` 的默认模型：别名（如 `smart`）、`provider/model` 或裸模型名。
    #: 留空 = 跟随模型注册表的 `routing.default`；单次调用显式传 `model` 仍然优先。
    #: 只影响 `subagent` 工具；图节点自己的 `model` 与 workflow 子步骤不受它影响。
    subagent_model: str = ""
    #: zgraph-tool-exec 辅助二进制路径；留空走 PATH，找不到则 fail-closed。
    zgraph_tool_bin: str = ""
    #: False 时不注册 bash（Linux / 沙箱不可用时的兜底）。
    allow_bash_sandbox: bool = True
    #: Linux bash 沙箱：auto（Linux 自动用 bubblewrap）/ bwrap（强制）/ none（不套沙箱）。
    #: macOS 走 zgraph-tool-exec 的 Seatbelt，与此无关。
    bash_sandbox: Literal["auto", "bwrap", "none"] = "auto"
    #: 沙箱内 bash 是否允许出网。DSH 的沙箱只管文件效果、不限制网络；这里默认对齐：
    #: 允许 agent 在会话工作区里安装依赖、拉取构建产物。关掉则只保留
    #: 「工作区可写 + 只读根 + 无网络」的严格边界（旧行为）。
    sandbox_network: bool = True
    skills_dirs: list[str] = Field(default_factory=list)
    #: 图模型资产加载路径（目录 / glob）；扫描到的 `.json` 图按 id 进入图资产目录。
    graph_paths: list[str] = Field(default_factory=list)
    #: 子 Agent 工具审批的全局放行模式（设计 manual/auto/partition）。
    approval_mode: Literal["manual", "auto", "partition", "always"] = "manual"
    #: partition 模式白名单：命中的工具直接放行，其余一律问；支持 `mcp__*` 通配。
    auto_approve: list[str] = Field(default_factory=list)
    #: 沙箱里额外要遮蔽的宿主路径（部署方点名，路径不存在就报沙箱不可用）。
    #: 部署在宿主上时，data_dir 与配置文件目录由内核自动推导并遮蔽；
    #: 这里用于补上内核不知道的敏感目录（如另一个实例的密钥目录）。
    secret_masks: list[str] = Field(default_factory=list)
    #: 项目共享环境区（docs/shared-env.md）：off=关闭；shared=所有会话可写；
    #: read-only=只读复用、装包只能进会话私有 overlay。默认关闭，部署方显式开启。
    env_mode: Literal["off", "shared", "read-only"] = "off"
    #: 环境区根目录：空 = `<仓库父目录>/.portico/envs/<project_id>`；相对路径按仓库父目录解析。
    #: 必须在 `allowed_roots` 内，且不能落在仓库工作树里（git clean 会清掉）。
    env_root: str = ""
    #: 跨项目缓存根目录：空 = `<仓库父目录>/.portico/cache`。
    env_cache_root: str = ""
    #: 宿主工具链根目录（只读引用）；manifest 只写「名字+版本」，在这里解析成真实路径。
    #: 按约定环境区不自行下载工具链，缺了就让 doctor 报错。
    env_toolchain_root: str = "/opt/zportico/toolchain"
    #: 显式指定解释器/运行时（开发机没有 toolchain 目录时用）；空 = 按版本解析或 PATH。
    env_python_bin: str = ""
    env_node_bin: str = ""
    #: 构建/安装使用的包索引（留空 = pip / npm 自己的默认源）。国内部署建议指向镜像，
    #: 否则首次装依赖可能跑到几十分钟。
    env_pip_index: str = ""
    env_npm_registry: str = ""
    #: 每个生态保留最近几代环境（GC 时保留 current + 最近 N 代）。
    env_keep_generations: int = 3
    #: 每个项目环境区的软上限（GB）；超了拒新构建（force 可越过），只告警不硬杀进程。
    env_max_gb: float = 20.0
    #: 会话首次 attach 发现环境缺步骤时，后台自动构建（不阻塞本轮）。
    env_build_on_attach: bool = True
    #: `env_step` 是否要人工确认；默认不额外打断，但会落审计事件。
    env_step_requires_approval: bool = False
    #: 允许项目级覆盖（`projects.agent_json`）把沙箱改得比全局**更宽**。
    #: 默认 False：项目只能收紧（bwrap、断网、审批改成 always），不能放宽。
    #: 被管对象（仓库里的代码、模型写出的配置）不该能拆掉自己头顶的墙；
    #: 只有部署方明确接受「项目自己说了算」时才打开这一项。
    allow_project_relax: bool = False
    #: 会出现在「本轮产出」卡片里的文件后缀（小写、带点）。聊天界面每轮正文后面
    #: 挂一排文件卡片，数据来自工具结果元数据；bash 会把 `dist/`、`package-lock.json`
    #: 这类噪音也拍进快照，所以默认只留文档类后缀。留空 = 不按后缀过滤。
    deliverable_extensions: list[str] = Field(
        default_factory=lambda: list(DEFAULT_DELIVERABLE_EXTENSIONS)
    )

    @field_validator("env_mode", mode="before")
    @classmethod
    def _normalize_env_mode(cls, value: Any) -> Any:
        """YAML 里 `off`/`on` 会被解析成布尔值；别让部署写 `env_mode: off` 直接把服务写挂。"""
        if isinstance(value, bool):
            return "shared" if value else "off"
        return value

    @field_validator("deliverable_extensions", mode="after")
    @classmethod
    def _normalize_deliverable_extensions(cls, value: list[str]) -> list[str]:
        try:
            return normalize_extensions(value)
        except ValueError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("subagent_model", mode="after")
    @classmethod
    def _strip_subagent_model(cls, value: str) -> str:
        """模型标识不接受首尾空白：界面输入、YAML 手写都统一到一个口径。"""
        return value.strip()

    @model_validator(mode="before")
    @classmethod
    def _drop_removed_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        for key, reason in _REMOVED_AGENT_FIELDS.items():
            if key in data:
                LOGGER.warning("agent.%s 已移除（%s），配置里的这一项被忽略", key, reason)
                data = {field: value for field, value in data.items() if field != key}
        return data


class PluginConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)


class VendorConfig(BaseModel):
    """一个模型厂商：网关从这里拿到端点与密钥，并动态发现它家的型号。"""

    model_config = ConfigDict(extra="forbid")

    provider: str  # LiteLLM 认的厂商名，如 minimax / zhipu / deepseek / kimi
    name: str = ""  # 界面显示名，缺省用 provider
    base_url: str  # 调模型的端点，如 https://api.minimax.cn/v1
    models_url: str = ""  # 型号列表端点，缺省取 base_url 下的 /models
    key: str = ""  # ${secret:NAME}；留空表示这个厂商不需要密钥
    extra_models: list[str] = Field(default_factory=list)  # 厂商接口不列但仍可调用的存量型号
    note: str = ""  # 界面上的一句话说明，比如套餐覆盖范围

    @property
    def display_name(self) -> str:
        return self.name or self.provider

    @property
    def models_endpoint(self) -> str:
        return self.models_url or f"{self.base_url.rstrip('/')}/models"


class KernelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: Path = Field(default_factory=repo_root)
    data_dir: Path = Path("~/.portico")
    #: 配置文件本身的位置（load_config 填）。沙箱要靠它定位配置目录并遮蔽：
    #: 配置目录里放着模型目录与部署参数，宿主原生部署时它不在 /app/config。
    source_path: Path | None = None
    server: ServerConfig = Field(default_factory=ServerConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    catalog: CatalogConfig = Field(default_factory=CatalogConfig)
    models_file: Path | None = None
    budgets_file: Path | None = None
    plugins_dirs: list[Path] = Field(default_factory=list)
    plugins: dict[str, PluginConfig] = Field(default_factory=dict)
    vendors: list[VendorConfig] = Field(default_factory=list)
    capabilities: dict[str, str] = Field(default_factory=dict)
    concurrency: int = 8
    breaker_fail_threshold: int = 5
    setup_timeout_s: float = 30.0
    hook_timeouts: dict[str, int] = Field(default_factory=dict)
    secrets_backend: Literal["file", "env"] = "file"
    log_level: str = "INFO"

    @property
    def base_dir(self) -> Path:
        return self.data_dir.expanduser().resolve()

    @property
    def storage_dir(self) -> Path:
        return self._under(self.base_dir, self.storage.dir)

    @property
    def budgets_path(self) -> Path | None:
        """`budgets.yaml` 的实际位置（价目表与预算的部署级覆盖）。

        显式配了 `budgets_file` 就用它；没配时落在配置文件同目录——和 models.yaml
        一样「跟着配置走」，这样设置页写价与 meter 读价认的是同一个文件。
        连配置文件位置都不知道（例如纯默认配置）时返回 None：宁可不写，也不要
        猜一个写进去却没人读的路径。
        """
        if self.budgets_file is not None:
            return Path(self.budgets_file).expanduser()
        if self.source_path is not None:
            return Path(self.source_path).expanduser().parent / "budgets.yaml"
        return None

    def root_path(self, value: str | Path) -> Path:
        return self._under(self.root, value)

    def data_path(self, value: str | Path) -> Path:
        return self._under(self.base_dir, value)

    @staticmethod
    def _under(base: Path, value: str | Path) -> Path:
        path = Path(value).expanduser()
        return path.resolve() if path.is_absolute() else (base / path).resolve()

    def plugin_enabled(self, plugin_id: str) -> bool:
        entry = self.plugins.get(plugin_id)
        return entry.enabled if entry else True

    def plugin_config(self, plugin_id: str) -> dict[str, Any]:
        entry = self.plugins.get(plugin_id)
        return dict(entry.config) if entry else {}


def _interpolate_env(value: Any) -> Any:
    if isinstance(value, str):

        def repl(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in os.environ:
                raise ConfigError(f"配置引用了未设置的环境变量：{name}")
            return os.environ[name]

        return _ENV_RE.sub(repl, value)
    if isinstance(value, dict):
        return {k: _interpolate_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_interpolate_env(v) for v in value]
    return value


def load_config(path: str | Path | None = None) -> KernelConfig:
    """读取配置文件；文件不存在时返回默认配置。"""
    if path is None:
        path = os.environ.get("PORTICO_CONFIG") or Path("~/.portico/portico.yaml")
    path = Path(path).expanduser()
    if not path.exists():
        return KernelConfig()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"配置文件 {path} 不是合法 YAML：{exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"配置文件 {path} 的顶层必须是映射")
    try:
        config = KernelConfig.model_validate(_interpolate_env(raw))
    except ValidationError as exc:
        raise ConfigError(f"配置文件 {path} 校验失败：{exc}") from exc
    # 记住配置文件位置：沙箱要遮蔽配置目录（宿主部署时它不在 /app/config）。
    return config.model_copy(update={"source_path": path.resolve()})
