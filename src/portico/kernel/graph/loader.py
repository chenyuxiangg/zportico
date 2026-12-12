"""图加载：校验（R 子集）+ graph_hash + 编译 + 图资产路径发现。

语义基准：`docs/design/zportico-with-graph.html` §5.1 / §5.9 / §6.2。
校验在编译前完成；`graph_hash` 覆盖用户声明全字段（派生复盘节点不参与）。
"""

from __future__ import annotations

import glob as globlib
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .compile import CompiledGraph, compile_graph
from .dsl import DSL_SCHEMA_VERSION, GraphDefinition, GraphNode, NodeType

NODE_ID_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MCP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

RESERVED_IDS = frozenset({"enter", "end", "__review__"})
MAX_MCP_SERVERS = 16
MAX_DEPTH = 4

#: 对外错误码（与设计文档 §9.3 一致）。
CODE_RESERVED_ID = "GRAPH_RESERVED_ID"
CODE_ID_CONFLICT = "GRAPH_ID_CONFLICT"
CODE_NOT_FOUND = "GRAPH_NOT_FOUND"
CODE_REFERENCE_CYCLE = "GRAPH_REFERENCE_CYCLE"
CODE_DEPTH_EXCEEDED = "GRAPH_DEPTH_EXCEEDED"


class GraphLoadError(ValueError):
    """图加载/校验失败；`errors` 是逐条人类可读描述。"""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("；".join(errors))


def load_graph(data: Any) -> CompiledGraph:
    """解析、校验并编译一张图。"""
    try:
        definition = GraphDefinition.model_validate(data)
    except ValidationError as exc:
        raise GraphLoadError([f"图定义结构非法：{exc}"]) from exc
    errors = validate(definition)
    if errors:
        raise GraphLoadError(errors)
    payload = canonical_json(definition)
    graph_hash = _hash(payload)
    return compile_graph(definition, graph_hash, payload)


def validate(definition: GraphDefinition) -> list[str]:
    """执行结构校验（R 子集），返回错误列表（空 = 通过）。"""
    errors: list[str] = []
    _validate_graph_header(definition, errors)
    node_ids = [node.id for node in definition.nodes]
    _validate_nodes(definition, errors)
    _validate_edges(definition, node_ids, errors)
    _validate_complete_graph(definition, errors)
    return errors


def canonical_json(definition: GraphDefinition) -> str:
    """确定性规范化 JSON（用于 graph_hash 与 trace）。"""
    data = definition.model_dump(by_alias=True, mode="json")
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def graph_hash_of(definition: GraphDefinition) -> str:
    """图的 BLAKE2b 指纹（16 hex）。"""
    return _hash(canonical_json(definition))


def discover_graph_paths(paths: list[str]) -> dict[str, GraphDefinition]:
    """按配置路径发现 `.json` 图文件，返回 id → 定义；同名冲突 fail-closed。"""
    catalog: dict[str, GraphDefinition] = {}
    sources: dict[str, str] = {}
    for raw in paths:
        for match in _expand(raw):
            path = Path(match)
            if not path.is_file() or path.suffix.lower() != ".json":
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise GraphLoadError([f"读取图文件失败 {path}: {exc}"]) from exc
            if not isinstance(data, dict):
                raise GraphLoadError([f"图文件 {path} 顶层必须是 JSON object"])
            graph_id = str(data.get("id") or path.stem).strip()
            data["id"] = graph_id
            if graph_id in catalog:
                raise GraphLoadError(
                    [
                        f"{CODE_ID_CONFLICT}: '{graph_id}' 同时来自 "
                        f"{sources[graph_id]} 与 {path}"
                    ]
                )
            try:
                catalog[graph_id] = GraphDefinition.model_validate(data)
            except ValidationError as exc:
                raise GraphLoadError([f"图文件 {path} 解析失败：{exc}"]) from exc
            sources[graph_id] = str(path)
    return catalog


def resolve_subgraph_depth(
    definition: GraphDefinition, catalog: dict[str, GraphDefinition]
) -> list[str]:
    """校验子图引用的存在性、引用环与嵌套深度（DFS）。"""
    errors: list[str] = []
    _resolve(definition, catalog, [], 0, errors)
    return errors


def _resolve(
    definition: GraphDefinition,
    catalog: dict[str, GraphDefinition],
    stack: list[str],
    depth: int,
    errors: list[str],
) -> None:
    if depth > MAX_DEPTH:
        errors.append(f"{CODE_DEPTH_EXCEEDED}: 嵌套深度超过 {MAX_DEPTH}")
        return
    for node in definition.nodes:
        if node.type is not NodeType.subgraph or not node.graph:
            continue
        if node.graph in stack:
            errors.append(f"{CODE_REFERENCE_CYCLE}: {definition.id} → {node.graph}")
            continue
        child = catalog.get(node.graph)
        if child is None:
            errors.append(f"{CODE_NOT_FOUND}: '{node.graph}' 不在图资产目录中")
            continue
        _resolve(child, catalog, [*stack, definition.id], depth + 1, errors)


def _validate_graph_header(definition: GraphDefinition, errors: list[str]) -> None:
    if definition.version != DSL_SCHEMA_VERSION:
        errors.append(f"version 必须是 {DSL_SCHEMA_VERSION}，实际 {definition.version}")
    if not graph_id_valid(definition.id):
        errors.append(f"id '{definition.id}' 非法（须匹配 {NODE_ID_RE.pattern}）")
    elif definition.id in RESERVED_IDS:
        errors.append(f"{CODE_RESERVED_ID}: '{definition.id}' 是保留字")


def graph_id_valid(value: str) -> bool:
    """id 是否满足命名规范（全小写、字母/数字/下划线、不能数字开头）。"""
    return bool(NODE_ID_RE.match(value))


def _validate_nodes(definition: GraphDefinition, errors: list[str]) -> None:
    if len(definition.nodes) < 2:
        errors.append("节点数必须 ≥ 2（enter + end）")
    node_ids = [node.id for node in definition.nodes]
    if len(node_ids) != len(set(node_ids)):
        errors.append("节点 id 重复")
    for node in definition.nodes:
        _validate_node(node, errors)


def _validate_node(node: GraphNode, errors: list[str]) -> None:
    if not graph_id_valid(node.id):
        errors.append(f"节点 id '{node.id}' 非法（须匹配 {NODE_ID_RE.pattern}）")
    if node.id in RESERVED_IDS and not _is_marker(node):
        errors.append(f"{CODE_RESERVED_ID}: 节点 '{node.id}' 使用了保留字")
    input_names = [port.name for port in node.inputs]
    if len(input_names) != len(set(input_names)):
        errors.append(f"节点 {node.id} 的 input 端口名重复")
    output_names = [port.name for port in node.outputs]
    if len(output_names) != len(set(output_names)):
        errors.append(f"节点 {node.id} 的 output 端口名重复")
    if node.skill is not None and not SKILL_NAME_RE.match(node.skill):
        errors.append(f"节点 {node.id} 的 skill '{node.skill}' 非法")
    if node.mcp is not None:
        if len(node.mcp.servers) > MAX_MCP_SERVERS or len(node.mcp.allow) > MAX_MCP_SERVERS:
            errors.append(f"节点 {node.id} 的 mcp servers/allow 超过 {MAX_MCP_SERVERS}")
        for name in node.mcp.servers:
            if not MCP_NAME_RE.match(name):
                errors.append(f"节点 {node.id} 的 mcp server '{name}' 非法")
    if node.type is NodeType.subgraph and not node.graph:
        errors.append(f"节点 {node.id} 是 subgraph，但缺少 graph（子图 ID）")
    if node.type is NodeType.step and not node.step.strip():
        errors.append(f"节点 {node.id} 是 step，但缺少 step（自然语言步骤）")


def _is_marker(node: GraphNode) -> bool:
    if node.id == "enter":
        return node.type is NodeType.enter
    if node.id == "end":
        return node.type is NodeType.end
    return False


def _validate_edges(definition: GraphDefinition, node_ids: list[str], errors: list[str]) -> None:
    node_map = definition.node_map()
    seen_from_to: set[tuple[str, str]] = set()
    seen_to_port: set[tuple[str, str]] = set()
    for index, edge in enumerate(definition.edges):
        if edge.from_node not in node_map:
            errors.append(f"边 #{index} 的 from '{edge.from_node}' 不存在")
        target = node_map.get(edge.to_node)
        if target is None:
            errors.append(f"边 #{index} 的 to '{edge.to_node}' 不存在")
        elif edge.to_port not in [port.name for port in target.inputs]:
            errors.append(
                f"边 #{index} 的 to_port '{edge.to_port}' 不是节点 {edge.to_node} 声明的 input"
            )
        key_from_to = (edge.from_node, edge.to_node)
        if key_from_to in seen_from_to:
            errors.append(f"边 #{index} 重复：({edge.from_node}→{edge.to_node})")
        seen_from_to.add(key_from_to)
        key_to_port = (edge.to_node, edge.to_port)
        if key_to_port in seen_to_port:
            errors.append(f"节点 {edge.to_node} 端口 '{edge.to_port}' 有多条入边")
        seen_to_port.add(key_to_port)


def _validate_complete_graph(definition: GraphDefinition, errors: list[str]) -> None:
    enters = [node for node in definition.nodes if node.type is NodeType.enter]
    ends = [node for node in definition.nodes if node.type is NodeType.end]
    if len(enters) != 1:
        errors.append(f"完整图必须恰有一个 enter 节点，实际 {len(enters)}")
    if len(ends) != 1:
        errors.append(f"完整图必须恰有一个 end 节点，实际 {len(ends)}")
    if len(enters) == 1 and _in_degree(definition, enters[0].id) != 0:
        errors.append(f"enter 节点 {enters[0].id} 入度必须为 0")
    if len(ends) == 1 and _out_degree(definition, ends[0].id) != 0:
        errors.append(f"end 节点 {ends[0].id} 出度必须为 0")
    if len(enters) != 1 or len(ends) != 1:
        return
    _validate_coverage(definition, errors)
    if _has_cycle(definition):
        errors.append("图包含环（v1 仅支持 DAG）")
    if not _connected(definition, enters[0].id, ends[0].id):
        errors.append("图不连通（存在从 enter 不可达或到 end 不可达的节点）")


def _validate_coverage(definition: GraphDefinition, errors: list[str]) -> None:
    for node in definition.nodes:
        if node.type is NodeType.enter:
            continue
        covered = {edge.to_port for edge in definition.edges if edge.to_node == node.id}
        missing = {port.name for port in node.inputs if port.required} - covered
        if missing:
            errors.append(f"节点 {node.id} 的 required 入边端口 {sorted(missing)} 没有入边")


def _in_degree(definition: GraphDefinition, node_id: str) -> int:
    return sum(1 for edge in definition.edges if edge.to_node == node_id)


def _out_degree(definition: GraphDefinition, node_id: str) -> int:
    return sum(1 for edge in definition.edges if edge.from_node == node_id)


def _has_cycle(definition: GraphDefinition) -> bool:
    indegree = {node.id: 0 for node in definition.nodes}
    adjacency: dict[str, list[str]] = {node.id: [] for node in definition.nodes}
    for edge in definition.edges:
        if edge.from_node not in adjacency or edge.to_node not in indegree:
            continue
        indegree[edge.to_node] += 1
        adjacency[edge.from_node].append(edge.to_node)
    queue = [node_id for node_id, degree in indegree.items() if degree == 0]
    seen = 0
    while queue:
        current = queue.pop()
        seen += 1
        for target in adjacency[current]:
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    return seen != len(definition.nodes)


def _connected(definition: GraphDefinition, enter_id: str, end_id: str) -> bool:
    forward = _reach(definition, enter_id, forward=True)
    backward = _reach(definition, end_id, forward=False)
    all_ids = {node.id for node in definition.nodes}
    return all_ids <= forward and all_ids <= backward


def _reach(definition: GraphDefinition, start: str, *, forward: bool) -> set[str]:
    adjacency: dict[str, list[str]] = {node.id: [] for node in definition.nodes}
    for edge in definition.edges:
        if edge.from_node not in adjacency or edge.to_node not in adjacency:
            continue
        if forward:
            adjacency[edge.from_node].append(edge.to_node)
        else:
            adjacency[edge.to_node].append(edge.from_node)
    seen: set[str] = {start}
    queue = [start]
    while queue:
        current = queue.pop()
        for target in adjacency[current]:
            if target not in seen:
                seen.add(target)
                queue.append(target)
    return seen


def _hash(payload: str) -> str:
    return hashlib.blake2b(payload.encode("utf-8"), digest_size=8).hexdigest()


def _expand(raw: str) -> list[str]:
    expanded = str(Path(raw).expanduser())
    if any(char in raw for char in "*?["):
        return sorted(globlib.glob(expanded, recursive=True))
    path = Path(expanded)
    if path.is_dir():
        return sorted(globlib.glob(str(path / "**" / "*.json"), recursive=True))
    return [expanded]
