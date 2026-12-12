"""节点 / Run 状态机与迁移矩阵（逐字照抄 zgraph-kernel/src/types.rs）。

语义基准：`docs/design/zportico-with-graph.html` §6.3。
差异：zgraph 由内核决定迁移；这里由主 Agent 通过图控制工具发起，
内核用同一张矩阵做合法性守卫。
"""

from __future__ import annotations

from enum import StrEnum


class NodeStatus(StrEnum):
    """节点实例状态（与 zgraph 00 §0.3 一致）。"""

    Pending = "Pending"
    Ready = "Ready"
    Running = "Running"
    WaitingHuman = "WaitingHuman"
    Completed = "Completed"
    Crashed = "Crashed"
    TimedOut = "TimedOut"
    Cancelled = "Cancelled"
    Skipped = "Skipped"


class RunStatus(StrEnum):
    """run 状态。"""

    Running = "Running"
    Paused = "Paused"
    Completed = "Completed"
    Failed = "Failed"
    Cancelled = "Cancelled"


_TERMINAL = frozenset(
    {
        NodeStatus.Completed,
        NodeStatus.Crashed,
        NodeStatus.TimedOut,
        NodeStatus.Cancelled,
        NodeStatus.Skipped,
    }
)

_ACTIVE = frozenset(
    {
        NodeStatus.Pending,
        NodeStatus.Ready,
        NodeStatus.Running,
        NodeStatus.WaitingHuman,
    }
)

#: 01 §1.2.3 迁移矩阵的可执行版本（I2）。
_TRANSITIONS: frozenset[tuple[NodeStatus, NodeStatus]] = frozenset(
    {
        (NodeStatus.Pending, NodeStatus.WaitingHuman),
        (NodeStatus.Pending, NodeStatus.Ready),
        (NodeStatus.Pending, NodeStatus.Cancelled),
        (NodeStatus.Pending, NodeStatus.Skipped),
        (NodeStatus.Ready, NodeStatus.Running),
        (NodeStatus.Ready, NodeStatus.Cancelled),
        (NodeStatus.Running, NodeStatus.Completed),
        (NodeStatus.Running, NodeStatus.Crashed),
        (NodeStatus.Running, NodeStatus.TimedOut),
        (NodeStatus.Running, NodeStatus.Cancelled),
        (NodeStatus.WaitingHuman, NodeStatus.Completed),
        (NodeStatus.WaitingHuman, NodeStatus.TimedOut),
        (NodeStatus.WaitingHuman, NodeStatus.Cancelled),
    }
)

#: recover 模式额外允许 `Running → Ready`（重试回退）。
_RECOVER_TRANSITIONS = _TRANSITIONS | frozenset({(NodeStatus.Running, NodeStatus.Ready)})


def is_terminal(status: NodeStatus) -> bool:
    """是否终态（终态之间不存在合法迁移）。"""
    return status in _TERMINAL


def is_active(status: NodeStatus) -> bool:
    """是否为活跃/等待状态（非终态且仍让 run 保持不静默）。"""
    return status in _ACTIVE


def can_transition(source: NodeStatus, target: NodeStatus, *, recover: bool = False) -> bool:
    """迁移是否合法；`recover=True` 时额外允许 Running→Ready（重试）。"""
    allowed = _RECOVER_TRANSITIONS if recover else _TRANSITIONS
    return (source, target) in allowed


def is_run_terminal(status: RunStatus) -> bool:
    """run 是否终态。"""
    return status in (RunStatus.Completed, RunStatus.Failed, RunStatus.Cancelled)
