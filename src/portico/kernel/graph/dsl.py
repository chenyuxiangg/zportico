"""图模型 DSL：类型定义（pydantic 重写自 zgraph-dsl/src/types.rs）。

只放**纯数据**，不做业务校验（校验在 loader.py）。字段语义见
`docs/design/zportico-with-graph.html` §5。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

#: DSL schema 版本（`version` 字段唯一合法值）。
DSL_SCHEMA_VERSION = "1.0"

#: 自动复盘节点的缺省步骤文案（`review.step` 可覆盖）。
DEFAULT_REVIEW_STEP = (
    "回顾全流程中各节点的操作过程与产出，检查整体目标是否达成、"
    "是否存在遗漏、冲突或未完成项，输出一份复盘结论。"
)


class PortType(StrEnum):
    """端口数据类型。"""

    string = "string"
    number = "number"
    boolean = "boolean"
    object = "object"
    any = "any"


class Trigger(StrEnum):
    """输入就绪策略。"""

    all = "all"
    any = "any"


class NodeType(StrEnum):
    """节点类型（完整图 = enter + end + 任意中间节点）。"""

    enter = "enter"
    end = "end"
    step = "step"
    subgraph = "subgraph"


class FailurePolicy(StrEnum):
    """节点失败策略（图级）。"""

    fail = "fail"
    recover = "recover"


class Dispatch(StrEnum):
    """节点执行方式：缺省 subagent（独立上下文子 Agent）。"""

    inline = "inline"
    subagent = "subagent"


class GateFunction(StrEnum):
    """内置门控 op。"""

    check_output = "check_output"
    compare = "compare"
    manual = "manual"


class OnGateFalse(StrEnum):
    """边级门控失败策略。"""

    settle = "settle"
    defer = "defer"


class SideEffect(StrEnum):
    """节点副作用标注（决定恢复时能否自动重派）。"""

    none = "none"
    idempotent = "idempotent"
    non_idempotent = "non_idempotent"


class InputPort(BaseModel):
    """输入端口声明（JSON 键为 `port`，内部字段名为 `name`）。"""

    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(alias="port")
    port_type: PortType = PortType.any
    required: bool = True
    description: str | None = None


class OutputPort(BaseModel):
    """输出端口声明（JSON 键为 `port`，内部字段名为 `name`）。"""

    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(alias="port")
    port_type: PortType = PortType.any
    description: str | None = None


class GateDefinition(BaseModel):
    """门控定义。"""

    function: GateFunction
    params: dict[str, Any] = Field(default_factory=dict)


class McpNodeConfig(BaseModel):
    """节点装载的 MCP 配置（server 引用 + 工具白名单）。"""

    servers: list[str] = Field(default_factory=list)
    allow: list[str] = Field(default_factory=list)


class ReviewConfig(BaseModel):
    """自动复盘节点配置。"""

    enabled: bool = True
    step: str = DEFAULT_REVIEW_STEP
    dispatch: Dispatch = Dispatch.subagent


class GraphNode(BaseModel):
    """节点声明。

    `enter` / `end` 是标记节点（无业务字段）；`step` 是叶子步骤；
    `subgraph` 内部引用另一张图（`graph` 为图资产 ID）。
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    type: NodeType = NodeType.step
    name: str = ""
    step: str = ""
    graph: str | None = None
    skill: str | None = None
    mcp: McpNodeConfig | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    inputs: list[InputPort] = Field(default_factory=lambda: [InputPort(name="in")])
    outputs: list[OutputPort] = Field(default_factory=lambda: [OutputPort(name="out")])
    trigger: Trigger = Trigger.all
    dispatch: Dispatch = Dispatch.subagent
    max_attempts: int = Field(default=1, ge=1)
    timeout_ms: int = Field(default=900_000, ge=1)
    side_effect: SideEffect = SideEffect.none
    input_mapping: dict[str, str] = Field(default_factory=dict)
    output_mapping: dict[str, str] = Field(default_factory=dict)


class GraphEdge(BaseModel):
    """边声明。边是顶层实体；`(from, to)` 与 `(to, to_port)` 均有唯一性约束。"""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str | None = None
    from_node: str = Field(alias="from")
    to_node: str = Field(alias="to")
    to_port: str = "in"
    gate: GateDefinition | None = None
    on_gate_false: OnGateFalse = OnGateFalse.settle


class GraphDefinition(BaseModel):
    """通过结构校验的图定义（编译前结构）。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str
    version: str = DSL_SCHEMA_VERSION
    name: str = ""
    description: str = ""
    failure_policy: FailurePolicy = FailurePolicy.fail
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    nodes: list[GraphNode]
    edges: list[GraphEdge] = Field(default_factory=list)
    #: 预算（P1）：累计 token / cost 超限则整图失败（BUDGET_EXCEEDED）。
    max_tokens: int | None = None
    max_cost: float | None = None

    def node_map(self) -> dict[str, GraphNode]:
        """节点 id → 节点。"""
        return {node.id: node for node in self.nodes}
