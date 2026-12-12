"""门控求值（移植自 zgraph-kernel/src/gate.rs，I7 不变式）。

语义基准：`docs/design/zportico-with-graph.html` §5.6。

通用规则：

- `path` 是点分标识符，求值时只在 JSON object 上逐级取键；缺失或中间节点
  不是 object 统一视为「路径不存在」。
- 路径不存在时：`equals`/`in` → `passed=False`、`error=None`（正常图分支）；
  `exists` 按参数判定。
- 任何求值异常 → `passed=False` + `error` 描述，**绝不抛错、绝不使 run 失败**。
- `verdict` 只进 trace/排障，不参与路由（路由只看 `passed`）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .dsl import GateDefinition, GateFunction

_MISSING = object()


@dataclass
class GateEvaluation:
    """单条出边的 gate 求值结果。"""

    edge_index: int
    passed: bool
    error: str | None = None
    verdict: Any = None


def evaluate_gate(
    gate: GateDefinition | None, output: Any, edge_index: int = 0
) -> GateEvaluation:
    """求值门控；`gate=None` 恒放行。"""
    if gate is None:
        return GateEvaluation(edge_index=edge_index, passed=True)
    if gate.function is GateFunction.check_output:
        passed, error = _check_output(gate, output)
    elif gate.function is GateFunction.compare:
        passed, error = _compare(gate, output)
    else:
        passed, error = _manual(gate)
    verdict = _verdict(gate, output, error is not None)
    return GateEvaluation(edge_index=edge_index, passed=passed, error=error, verdict=verdict)


def resolve_path(output: Any, path: str) -> Any:
    """按点分路径在 JSON object 上逐级取键；不存在返回内部哨兵。"""
    current: Any = output
    for segment in path.split("."):
        if not isinstance(current, dict) or segment not in current:
            return _MISSING
        current = current[segment]
    return current


def _verdict(gate: GateDefinition, output: Any, has_error: bool) -> Any:
    """提取门控判定值（仅 trace/排障，不参与路由）。"""
    if has_error:
        return None
    if gate.function not in (GateFunction.check_output, GateFunction.compare):
        return None
    params = gate.params if isinstance(gate.params, dict) else {}
    path = params.get("path")
    if not isinstance(path, str):
        return None
    resolved = resolve_path(output, path)
    return None if resolved is _MISSING else resolved


def _check_output(gate: GateDefinition, output: Any) -> tuple[bool, str | None]:
    params = gate.params
    if not isinstance(params, dict):
        return _invalid("check_output", "params must be a JSON object")
    path = params.get("path")
    if not isinstance(path, str):
        return _invalid("check_output", "params.path must be a string")
    resolved = resolve_path(output, path)
    if "equals" in params:
        return resolved is not _MISSING and resolved == params["equals"], None
    if "in" in params:
        candidates = params["in"]
        if not isinstance(candidates, list):
            return _invalid("check_output", "params.in must be an array")
        passed = resolved is not _MISSING and any(resolved == item for item in candidates)
        return passed, None
    if "exists" in params:
        expected = params["exists"]
        if not isinstance(expected, bool):
            return _invalid("check_output", "params.exists must be a bool")
        return (resolved is not _MISSING) == expected, None
    return _invalid("check_output", "params must contain exactly one of equals|in|exists")


def _compare(gate: GateDefinition, output: Any) -> tuple[bool, str | None]:
    params = gate.params
    if not isinstance(params, dict):
        return _invalid("compare", "params must be a JSON object")
    path = params.get("path")
    if not isinstance(path, str):
        return _invalid("compare", "params.path must be a string")
    op = params.get("op")
    if not isinstance(op, str):
        return _invalid("compare", "params.op must be a string")
    if "value" not in params:
        return _invalid("compare", "params.value is required")
    expected = params["value"]
    resolved = resolve_path(output, path)
    if op == "eq":
        return resolved is not _MISSING and resolved == expected, None
    if op == "ne":
        return resolved is not _MISSING and resolved != expected, None
    if op in ("in", "not_in"):
        return _membership(resolved, expected, op)
    if op in ("gt", "gte", "lt", "lte"):
        return _order(resolved, expected, op)
    return _invalid("compare", f"unknown op '{op}'")


def _membership(resolved: Any, expected: Any, op: str) -> tuple[bool, str | None]:
    if not isinstance(expected, list):
        return _invalid("compare", f"op '{op}' requires params.value to be an array")
    if resolved is _MISSING:
        return False, None
    contains = any(resolved == item for item in expected)
    return (not contains, None) if op == "not_in" else (contains, None)


def _order(resolved: Any, expected: Any, op: str) -> tuple[bool, str | None]:
    if not isinstance(expected, (int, float)) or isinstance(expected, bool):
        return _invalid(
            "compare",
            f"op '{op}' requires numeric operands (params.value got {_json_type(expected)})",
        )
    if resolved is _MISSING:
        return False, None
    if not isinstance(resolved, (int, float)) or isinstance(resolved, bool):
        return _invalid(
            "compare",
            f"op '{op}' requires numeric operands (path got {_json_type(resolved)})",
        )
    passed = {
        "gt": resolved > expected,
        "gte": resolved >= expected,
        "lt": resolved < expected,
        "lte": resolved <= expected,
    }[op]
    return passed, None


def _manual(gate: GateDefinition) -> tuple[bool, str | None]:
    params = gate.params
    if not isinstance(params, dict):
        return _invalid("manual", "params must be a JSON object")
    if "default" not in params:
        return False, None
    default = params["default"]
    if not isinstance(default, bool):
        return _invalid("manual", "params.default must be a bool")
    return default, None


def _invalid(op: str, detail: str) -> tuple[bool, str | None]:
    return False, f"{op}: {detail}"


def _json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__
