"""上下文压缩的「热度」：哪些内容下一步还会用到。

设计稿见 `docs/compaction-hot-layer-plan.html`（HLCC v1）。这里只放**纯函数**：
输入是一次规范请求里的 `items`，输出是每条结果的热度、钉住集、重复读折叠表和
句柄清单。不读写文件、不调模型，因此可以在离线回放里逐回合重算。

三条不变量（与设计稿 §5.1 对应）：

- I1 任务与决策不掉：由 `build_ledger()` 生成的那条常驻账本保证；
- I2 编辑目标原文不掉：由 `compute_heat()` + `pin_indexes()` 保证；
- I3 其余内容可寻址：由 `build_handles()` 生成的句柄行保证。

热度只用确定性信号，不让模型自评（自评要多一次调用，而且对「下一步改哪」
判断不稳）。信号与权重见 `HeatConfig` 的字段注释。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .types import Item

#: 半衰期（以「工具调用序号」为单位，不是回合）：8 次调用前的内容热度减半。
DEFAULT_TAU_STEPS = 8
#: 热度达到此值即「热」，压缩时逐字保留。
DEFAULT_PIN_THRESHOLD = 60.0
#: 低于此热度才允许句柄化/丢弃。
DEFAULT_HANDLE_THRESHOLD = 20.0
#: 钉住集最多占窗口的比例：留出空间给摘要与近端窗口。
DEFAULT_PIN_BUDGET_RATIO = 0.25

#: 单条工具结果最多留几个句柄（够用即可，避免句柄本身吃掉预算）。
DEFAULT_MAX_HANDLES = 40


class HeatConfig(BaseModel):
    """热度策略配置。

    阈值都按「窗口的比例」或「权重」表达，换模型不用重配。
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    #: 热度半衰期（工具调用序号）。调大 = 旧内容衰减更慢。
    tau_steps: int = Field(default=DEFAULT_TAU_STEPS, gt=0)
    #: 钉住阈值。todo 里 in_progress 的路径权重是 +100，必然过线。
    pin_threshold: float = Field(default=DEFAULT_PIN_THRESHOLD, gt=0)
    #: 手柄阈值：低于它的结果才允许被句柄化。
    handle_threshold: float = Field(default=DEFAULT_HANDLE_THRESHOLD, ge=0)
    #: 钉住集上限（占上下文窗口比例）。
    pin_budget_ratio: float = Field(default=DEFAULT_PIN_BUDGET_RATIO, gt=0, le=1)
    #: 编辑密集时把钉住预算提到这个比例：正在改的那几个文件整段留下，
    #: 比「近端窗口宽一点」更值钱。近端预算会相应收窄，两者之和不超过
    #: 压缩插件的 `recompact_ratio`（默认 0.85）。
    edit_dense_pin_ratio: float = Field(default=0.40, gt=0, le=0.6)
    #: 判定编辑密集的门槛：本请求里出现多少条 edit/write 的结果。
    edit_dense_min_edits: int = Field(default=3, ge=1)
    #: 单轮最多生成多少条句柄。
    max_handles: int = Field(default=DEFAULT_MAX_HANDLES, ge=0)
    #: 同一文件的重复读折叠成引用行。
    dedup_repeated_reads: bool = True

    # ---- 权重（只在代码里调，不开放配置，避免调出「什么都热」）----
    #: 当前 todo in_progress 项点名的路径。
    w_todo: float = 100.0
    #: 用户最近一条消息里出现的路径。
    w_user: float = 40.0
    #: 最近被 edit/write 过。
    w_edit: float = 50.0
    #: 最近被 read 命中。
    w_read: float = 30.0
    #: 被 grep 命中（每次 +2，上限 20）。
    w_grep: float = 2.0
    w_grep_cap: float = 20.0
    #: 这条 read 之后同文件又被 edit 过（它正是改前的原文快照）。
    w_pre_edit: float = 20.0
    #: 同一文件在最近 `2×tau` 步内被反复读：每次 +15，上限 60。
    #: 「反复读同一个文件」= 还没读明白，它就是要改的地方（事故里 meter 读了 57 次）。
    w_repeat: float = 15.0
    w_repeat_cap: float = 60.0


@dataclass(frozen=True)
class Target:
    """一次工具调用指向的「文件 + 行区间」。"""

    path: str
    start: int | None = None
    end: int | None = None

    def label(self) -> str:
        if self.start is None:
            return self.path
        end = self.end if self.end is not None else self.start
        return f"{self.path} L{self.start}-{end}"


@dataclass
class HeatEntry:
    """一条结果的热度。`signals` 只用于留痕与调试。"""

    index: int
    kind: str
    target: Target | None
    heat: float = 0.0
    signals: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- 路径解析

#: 常见源文件后缀：只认这些，避免把命令里的数字/flag 当路径。
_PATH_RE = re.compile(
    r"(?<![\w/.-])("
    r"(?:\.{0,2}/)?[\w@+-][\w@+./-]*\."
    r"(?:py|pyi|md|markdown|ya?ml|toml|json|jsonl|ts|tsx|js|jsx|mjs|cjs|sql|html|css|txt|sh|cfg|ini|env)"
    r")(?![\w/.-])"
)
_SED_RANGE_RE = re.compile(r"sed\s+-n\s+'?(\d+)\s*,\s*(\d+)p'?")
_SED_LINE_RE = re.compile(r"sed\s+-n\s+'?(\d+)p'?")


def _clean_path(raw: str) -> str:
    path = raw.strip().strip("'\"")
    while path.startswith("./"):
        path = path[2:]
    return path


def paths_in_text(text: str) -> list[str]:
    """从一段自由文本里抽路径（用户消息、todo 内容、bash 命令都可能含路径）。"""
    seen: list[str] = []
    for match in _PATH_RE.finditer(text or ""):
        path = _clean_path(match.group(1))
        if path and path not in seen:
            seen.append(path)
    return seen


def _bash_target(command: str) -> Target | None:
    """从 bash 命令里猜它读了哪个文件的哪几行。

    只认两种最常见的只读取证写法：`sed -n A,Bp FILE` 与「命令里出现的唯一
    路径」。猜不出来就返回 None——宁可不给热度，也不要把热度算到错的文件上。
    """
    if not command:
        return None
    match = _SED_RANGE_RE.search(command)
    if match:
        start, end = int(match.group(1)), int(match.group(2))
        rest = command[match.end() :]
        found = paths_in_text(rest)
        if found:
            return Target(found[0], start, end)
        return None
    single = _SED_LINE_RE.search(command)
    if single:
        line = int(single.group(1))
        found = paths_in_text(command[single.end() :])
        if found:
            return Target(found[0], line, line)
    found = paths_in_text(command)
    if len(found) == 1:
        return Target(found[0])
    return None


def tool_target(name: str | None, arguments: dict[str, Any] | None) -> Target | None:
    """工具调用 → 目标文件/行区间。不认识的工具返回 None。"""
    args = arguments or {}
    tool = (name or "").strip()
    raw_path = args.get("path") or args.get("file_path") or args.get("file")
    if isinstance(raw_path, str) and raw_path.strip():
        path = _clean_path(raw_path)
        start = args.get("offset")
        limit = args.get("limit")
        if tool == "read" and isinstance(start, int) and isinstance(limit, int) and start > 0 and limit > 0:
            return Target(path, start, start + limit - 1)
        return Target(path)
    if tool == "grep":
        pattern = args.get("pattern")
        include = args.get("include")
        context = " ".join(str(x) for x in (pattern, include) if x)
        found = paths_in_text(context)
        if len(found) == 1:
            return Target(found[0])
        return None
    if tool == "bash":
        command = args.get("command")
        if isinstance(command, str):
            return _bash_target(command)
    return None


# ---------------------------------------------------------------- 配对与目标


def call_index(items: Iterable[Item]) -> dict[str, tuple[int, str, Target | None]]:
    """`call_id` → (下标, 工具名, 目标)。只收 `function_call`。"""
    calls: dict[str, tuple[int, str, Target | None]] = {}
    for index, item in enumerate(items):
        if item.type != "function_call" or not item.call_id:
            continue
        calls[item.call_id] = (index, item.name or "", tool_target(item.name, item.arguments))
    return calls


def result_targets(items: list[Item]) -> dict[int, Target]:
    """结果条目下标 → 目标（由它配对的那次调用决定）。"""
    calls = call_index(items)
    targets: dict[int, Target] = {}
    for index, item in enumerate(items):
        if item.type != "function_call_output" or not item.call_id:
            continue
        found = calls.get(item.call_id)
        if found is not None and found[2] is not None:
            targets[index] = found[2]
    return targets


# ---------------------------------------------------------------- 信号


def todo_paths(items: list[Item]) -> dict[str, float]:
    """最近一次 `todo_write` 里点名的路径 → 权重（in_progress 最高）。

    todo 是模型自己写的「现在在干什么」，比任何推断都准。只认最后一次调用，
    与 DSH 的「不做语义化判断」相反：这里用的是结构化信号，不是猜正文。
    """
    latest: dict[str, Any] | None = None
    for item in items:
        if item.type == "function_call" and (item.name or "") == "todo_write":
            latest = item.arguments or {}
    if not latest:
        return {}
    weights: dict[str, float] = {}
    todos = latest.get("todos")
    if not isinstance(todos, list):
        return {}
    for todo in todos:
        if not isinstance(todo, dict):
            continue
        status = str(todo.get("status") or "")
        if status == "in_progress":
            weight = 100.0
        elif status == "pending":
            weight = 30.0
        else:
            continue
        content = str(todo.get("content") or "")
        for path in paths_in_text(content):
            weights[path] = max(weights.get(path, 0.0), weight)
    return weights


def user_paths(items: list[Item]) -> dict[str, float]:
    """最近一条用户消息里点名的路径。"""
    for item in reversed(items):
        if item.type == "message" and item.role == "user":
            return {path: 40.0 for path in paths_in_text(item.text())}
    return {}


def edited_paths(items: list[Item]) -> dict[str, list[int]]:
    """路径 → 被 edit/write 过的调用下标（升序）。"""
    edited: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        if item.type != "function_call" or (item.name or "") not in ("edit", "write"):
            continue
        target = tool_target(item.name, item.arguments)
        if target is None:
            continue
        edited.setdefault(target.path, []).append(index)
    return edited


def _grep_counts(items: list[Item]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        if item.type != "function_call" or (item.name or "") != "grep":
            continue
        target = tool_target(item.name, item.arguments)
        if target is None:
            continue
        counts[target.path] = counts.get(target.path, 0) + 1
    return counts


# ---------------------------------------------------------------- 热度计算


def compute_heat(
    items: list[Item],
    config: HeatConfig | None = None,
    *,
    total_steps: int | None = None,
) -> dict[int, HeatEntry]:
    """给每条工具结果算热度，返回 `结果下标 → HeatEntry`。

    热度 = 衰减(年龄) × (工具权重 + todo/用户点名加成) + 改前快照加成。

    「年龄」用工具调用序号而不是回合数：一次回合里可能连发多个工具，压缩器
    看到的只有条目顺序，没有轮次边界；序号与「最近读了几次」线性相关，够用。
    """
    cfg = config or HeatConfig()
    entries: dict[int, HeatEntry] = {}
    if not cfg.enabled:
        return entries

    calls = call_index(items)
    step_of: dict[int, int] = {}
    step = 0
    for index, item in enumerate(items):
        if item.type == "function_call":
            step += 1
        step_of[index] = step
    current = total_steps if total_steps is not None else step

    todos = todo_paths(items)
    users = user_paths(items)
    edited = edited_paths(items)
    greps = _grep_counts(items)
    #: 路径 → 最近读过它的步号，用于「反复读」加成。
    recent_reads: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        if item.type != "function_call" or (item.name or "") != "read":
            continue
        target = tool_target(item.name, item.arguments)
        if target is None:
            continue
        recent_reads.setdefault(target.path, []).append(step_of.get(index, 0))

    for index, item in enumerate(items):
        if item.type != "function_call_output" or not item.call_id:
            continue
        found = calls.get(item.call_id)
        if found is None:
            continue
        call_at, name, target = found
        if target is None:
            continue
        age = max(0, current - step_of.get(call_at, current))
        decay = 0.5 ** (age / cfg.tau_steps)

        base = 0.0
        signals: list[str] = []
        if name in ("read",):
            base += cfg.w_read
            signals.append("read")
        elif name in ("edit", "write"):
            base += cfg.w_edit
            signals.append(name)
        elif name == "grep":
            hits = greps.get(target.path, 1)
            base += min(cfg.w_grep_cap, cfg.w_grep * hits)
            signals.append(f"grep×{hits}")
        elif name == "bash":
            base += cfg.w_read * 0.5
            signals.append("bash-read")

        path_bonus = 0.0
        if target.path in todos:
            path_bonus += todos[target.path]
            signals.append("todo")
        if target.path in users:
            path_bonus += users[target.path]
            signals.append("user")
        window = max(1, int(cfg.tau_steps * 2))
        repeats = [
            at
            for at in recent_reads.get(target.path, [])
            if current - window <= at <= step_of.get(call_at, current)
        ]
        if len(repeats) >= 2:
            path_bonus += min(cfg.w_repeat_cap, cfg.w_repeat * len(repeats))
            signals.append(f"repeat×{len(repeats)}")

        heat = decay * (base + path_bonus)

        edits_after = [at for at in edited.get(target.path, []) if at > call_at]
        if edits_after and name == "read":
            heat += cfg.w_pre_edit
            signals.append("pre-edit")

        if heat > 0:
            entries[index] = HeatEntry(
                index=index,
                kind="tool_result",
                target=target,
                heat=heat,
                signals=signals,
            )
    return entries


def heat_by_path(entries: dict[int, HeatEntry]) -> dict[str, float]:
    """路径级热度（取该路径所有结果里的最大值），用于句柄排序。"""
    paths: dict[str, float] = {}
    for entry in entries.values():
        if entry.target is None:
            continue
        paths[entry.target.path] = max(paths.get(entry.target.path, 0.0), entry.heat)
    return paths


def pin_indexes(
    items: list[Item],
    entries: dict[int, HeatEntry],
    config: HeatConfig | None = None,
    *,
    token_budget: int,
    estimate: Any = None,
) -> set[int]:
    """挑出要逐字保留的结果下标（含配对的 function_call）。

    顺序：先保「当前 todo 里 in_progress 的文件各取最新一次结果」，再按热度
    从高到低装到预算为止。工具调用与结果必须成对，所以选结果时一起带上调用。
    """
    cfg = config or HeatConfig()
    if not cfg.enabled or token_budget <= 0 or not entries:
        return set()
    if estimate is None:
        from .compaction import estimate_item_tokens as estimate

    # 编辑目标优先：todo / 用户点名的路径，各保最新一条结果。
    # 注意不能对「所有出现过的路径」这么做——那样几乎什么都会被钉住，压缩形同失效。
    newest_by_path: dict[str, int] = {}
    for index in sorted(entries):
        entry = entries[index]
        if entry.target is None:
            continue
        if not ({"todo", "user"} & set(entry.signals)):
            continue
        newest_by_path[entry.target.path] = index
    forced: list[int] = [newest_by_path[path] for path in sorted(newest_by_path)]

    ranked = sorted(entries.values(), key=lambda e: (-e.heat, -e.index))
    ordered: list[int] = []
    for index in forced:
        if index not in ordered:
            ordered.append(index)
    for entry in ranked:
        if entry.heat < cfg.pin_threshold:
            continue
        if entry.index not in ordered:
            ordered.append(entry.index)

    pins: set[int] = set()
    used = 0
    for index in ordered:
        pair = _pair_indexes(items, index)
        cost = 0
        for at in pair:
            if at not in pins:
                cost += estimate(items[at])
        if used + cost > token_budget:
            continue
        pins.update(pair)
        used += cost
    return pins


def _pair_indexes(items: list[Item], index: int) -> set[int]:
    """一条结果/调用在历史里的配对项（工具调用与结果必须同进退）。"""
    item = items[index]
    if item.type not in ("function_call", "function_call_output") or not item.call_id:
        return {index}
    partner: int | None = None
    for at, other in enumerate(items):
        if at == index or other.call_id != item.call_id:
            continue
        if other.type in ("function_call", "function_call_output"):
            partner = at
            break
    return {index} if partner is None else {index, partner}


# ---------------------------------------------------------------- L0 去重


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:8]


def dedup_repeated_reads(
    items: list[Item],
    kept_indexes: Iterable[int],
) -> tuple[list[Item], list[dict[str, Any]]]:
    """把「同一文件、已被前面读过的区间完整覆盖」的重复读换成引用行。

    只处理 `read` 工具、且要求区间与内容都没变：`sed` 的复合输出里有
    echo/stderr，按区间折叠容易把不同的东西说成相同，交给热度而不是去重。
    """
    kept = sorted(kept_indexes)
    covered: dict[str, list[tuple[int, int, int, str]]] = {}
    replaced: dict[int, Item] = {}
    records: list[dict[str, Any]] = []
    calls = call_index(items)
    for index in kept:
        item = items[index]
        if item.type != "function_call_output" or not item.call_id:
            continue
        found = calls.get(item.call_id)
        if found is None or found[1] != "read":
            continue
        target = found[2]
        if target is None or target.start is None or target.end is None:
            continue
        text = item.text()
        digest = _digest(text)
        span = (target.start, target.end)
        duplicate_of: tuple[int, int, int, str] | None = None
        for record in covered.get(target.path, []):
            earlier, start, end, earlier_digest = record
            if span[0] >= start and span[1] <= end and earlier_digest == digest:
                duplicate_of = record
                break
        if duplicate_of is None:
            covered.setdefault(target.path, []).append((index, span[0], span[1], digest))
            continue
        earlier = duplicate_of[0]
        reference = (
            f"[same as #{earlier} · {target.label()} · crc {digest} · "
            "这一段与前文完全相同，不再重复注入]"
        )
        replaced[index] = item.model_copy(
            update={
                "content": [
                    part.model_copy(update={"text": reference}) if part.type == "text" else part
                    for part in item.content
                ]
            }
        )
        records.append(
            {
                "action": "dedup_read",
                "index": index,
                "earlier_index": earlier,
                "path": target.path,
                "lines": [target.start, target.end],
                "chars_before": len(text),
                "chars_after": len(reference),
            }
        )
    if not replaced:
        return list(items), records
    out = [replaced.get(index, item) for index, item in enumerate(items)]
    return out, records


# ---------------------------------------------------------------- L2 句柄 / L3 账本


def build_handles(
    items: list[Item],
    dropped_indexes: Iterable[int],
    entries: dict[int, HeatEntry],
    config: HeatConfig | None = None,
) -> list[dict[str, Any]]:
    """给被丢掉的结果生成句柄（路径 + 行区间 + 内容校验 + 字节数）。

    句柄只记账，不搬运正文：原文还在会话日志里，需要时按句柄重读或检索。
    """
    cfg = config or HeatConfig()
    if cfg.max_handles <= 0:
        return []
    candidates: list[tuple[float, int, dict[str, Any]]] = []
    for index in dropped_indexes:
        item = items[index]
        if item.type != "function_call_output" or not item.call_id:
            continue
        entry = entries.get(index)
        if entry is None or entry.target is None:
            continue
        if entry.heat >= cfg.pin_threshold:
            # 够热的本该被钉住；如果因为预算没钉上，也不在这里刷句柄——
            # 否则一次压缩能生成几十条句柄，反而把上下文吃回来。
            continue
        text = item.text()
        candidates.append(
            (
                entry.heat,
                index,
                {
                    "index": index,
                    "call_id": item.call_id,
                    "name": "result",
                    "path": entry.target.path,
                    "lines": [entry.target.start, entry.target.end],
                    "crc": _digest(text),
                    "chars": len(text),
                },
            )
        )
    # 冷的排前面（低于 handle_threshold），其次按热度降序：
    # 句柄数量有上限，先保证真正「丢了也不可惜、但要能找回来」的那些有地址。
    candidates.sort(key=lambda item: (item[0] >= cfg.handle_threshold, -item[0], -item[1]))
    handles = [record for _, _, record in candidates[: cfg.max_handles]]
    return handles


def render_handles(handles: list[dict[str, Any]]) -> str:
    """句柄段：给模型看的「这些内容不在上下文里，但在哪儿、怎么取」。"""
    if not handles:
        return ""
    lines = [
        "## 已淘汰的素材（需要时用 recall 按原调用取回，或用 read 重读路径；"
        "文件可能已变，行区间与 crc 可用于核对）"
    ]
    for handle in handles:
        path = handle.get("path") or "?"
        lines_of = handle.get("lines") or [None, None]
        if lines_of[0] is not None:
            span = f"L{lines_of[0]}-{lines_of[1]}"
        else:
            span = "整文件"
        lines.append(
            f"- {path} {span} · crc {handle.get('crc')} · {handle.get('chars')}B"
            f" · 原调用 {handle.get('call_id')}（recall(call_id=…) 可原样取回）"
        )
    return "\n".join(lines)


def build_ledger(
    items: list[Item],
    *,
    max_chars: int = 900,
    changed_paths: Iterable[str] = (),
    goal_objective: str | None = None,
    todos: Iterable[Any] = (),
    decisions: Iterable[str] = (),
    previous: str = "",
) -> str:
    """决策账本：任务、已定决策、未完成计划、已改文件、下一步。

    由内核按规则生成（而不是让模型自己维护）：事故里 246 个回合重画同一份
    schema，就是因为「已定」只存在于上下文里。

    数据源优先用**持久状态**：`goal.objective` 当任务、agent_state 里的 todo
    当计划、`decisions` 当已定结论。历史只做兜底——旧版从 `items` 里翻
    `todo_write` 参数，那条调用被压缩裁掉之后「计划」就空了。`previous` 是
    上一版账本正文，用它把决策和已改文件**跨压缩累积**下来。
    """
    user_messages = [
        item.text().strip()
        for item in items
        if item.type == "message" and item.role == "user" and item.text().strip()
    ]
    latest = user_messages[-1] if len(user_messages) > 1 else ""

    # 计划与完成：优先持久 todo，没有就退回历史里的 todo_write（兼容旧调用）。
    durable_todos = [fields for fields in (_todo_fields(todo) for todo in todos) if fields[0]]
    if durable_todos:
        plan = [content for content, status in durable_todos if status in ("pending", "in_progress")]
        done = [content for content, status in durable_todos if status == "completed"]
    else:
        legacy: list[dict[str, Any]] = []
        for item in items:
            if item.type == "function_call" and (item.name or "") == "todo_write":
                raw = (item.arguments or {}).get("todos")
                if isinstance(raw, list):
                    legacy = [entry for entry in raw if isinstance(entry, dict)]
        plan = [
            str(entry.get("content") or "")
            for entry in legacy
            if entry.get("status") in ("in_progress", "pending")
        ]
        done = [
            str(entry.get("content") or "")
            for entry in legacy
            if entry.get("status") == "completed"
        ]

    # 任务：goal 的 objective 是「用户目标」的唯一权威，其次沿用旧账本，最后退回历史。
    task = (goal_objective or "").strip()
    if not task:
        task = _ledger_section(previous, "任务")
    if not task:
        task = user_messages[0] if user_messages else "(未记录)"

    # 已定决策：上一版账本 + 这次持久状态里登记的，去重后只留前 N 条。
    merged: list[str] = []
    for entry in [*_ledger_list(previous, "已定决策"), *decisions]:
        text = " ".join(str(entry).split())
        if text and text not in merged:
            merged.append(text)
    merged = merged[:LEDGER_MAX_DECISIONS]

    next_step = plan[0] if plan else ""

    lines = [f"## 任务\n{_clip(task, 300)}"]
    if latest and latest != task:
        lines.append(f"最近的用户指令：{_clip(latest, 200)}")
    if merged:
        lines.append("## 已定决策")
        lines.extend(f"- {_clip(entry, 160)}" for entry in merged)
    if plan:
        lines.append("## 已定计划（未完成）")
        lines.extend(f"- {_clip(item, 120)}" for item in plan[:6])
    if done:
        lines.append("## 已完成")
        lines.extend(f"- {_clip(item, 100)}" for item in done[-4:])
    changed = [path for path in dict.fromkeys(changed_paths)]
    if not changed:
        changed = _ledger_list(previous, "已改文件")
    if changed:
        lines.append("## 已改文件")
        lines.extend(f"- {path}" for path in changed[:8])
    if next_step:
        lines.append(f"## 下一步\n- {_clip(next_step, 160)}")
    text = "\n".join(lines)
    return _clip(text, max_chars)


#: 账本在 checkpoint 里的标签：跨压缩累积时按它把上一版取回来。
LEDGER_TAG = "decision-ledger"
#: 账本里最多保留几条「已定决策」：再多就自己变成需要被压的东西了。
LEDGER_MAX_DECISIONS = 6


def extract_ledger(text: str) -> str:
    """从 checkpoint 正文里取回上一次的账本（跨压缩累积用）。"""
    if not text:
        return ""
    match = re.search(rf"<{LEDGER_TAG}>\s*(.*?)\s*</{LEDGER_TAG}>", text, re.S)
    return match.group(1).strip() if match else ""


def _ledger_section(ledger: str, title: str) -> str:
    """取旧账本里某一节的正文（不限于 `- ` 条目）。"""
    lines: list[str] = []
    active = False
    for line in (ledger or "").splitlines():
        if line.startswith("## "):
            active = line[3:].strip() == title
            continue
        if active:
            lines.append(line)
    return "\n".join(lines).strip()


def _ledger_list(ledger: str, title: str) -> list[str]:
    """取旧账本里某一节的 `- ` 条目。"""
    return [
        line[2:].strip()
        for line in _ledger_section(ledger, title).splitlines()
        if line.startswith("- ")
    ]


def _todo_fields(todo: Any) -> tuple[str, str]:
    """持久 todo（对象或 dict）→（内容, 状态）。"""
    if isinstance(todo, dict):
        return str(todo.get("content") or "").strip(), str(todo.get("status") or "")
    return (
        str(getattr(todo, "content", "") or "").strip(),
        str(getattr(todo, "status", "") or ""),
    )


def _clip(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"
