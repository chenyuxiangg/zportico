"""项目级沙箱覆盖的纯函数用例：白名单、只能更严、失效退化。

这一层是「项目配置能不能放宽全局边界」的唯一把关点，所以逐条钉死：

- 只有五个白名单字段能被覆盖，其余（allowed_roots / 预算 / worktree 根）一律拒绝；
- 默认只能收紧：沙箱模式往前、断网、审批更保守、白名单/遮蔽清单收窄；
- 放宽要么被丢掉（读路径），要么整份写入被拒（写路径），
  `agent.allow_project_relax` 打开后才允许；
- 全局事后收紧时，旧的项目覆盖自动退化成继承，而不是继续放宽。
"""

from __future__ import annotations

import pytest

from portico.kernel.config import AgentConfig
from portico.kernel.sandbox_policy import (
    PROJECT_POLICY_FIELDS,
    ProjectPolicyError,
    approval_policy,
    check_project_policy,
    effective_policy,
    executor_policy,
    inherited_values,
    policy_from_payload,
    resolved_values,
    validate_project_policy,
)


def agent(**kwargs) -> AgentConfig:
    return AgentConfig(**kwargs)


# ---------- 白名单 ----------


def test_only_whitelisted_fields_are_accepted():
    kept, problems = check_project_policy(
        {"bash_sandbox": "bwrap", "allowed_roots": ["/"], "max_turn_cost": 0},
        agent(bash_sandbox="none"),
    )
    assert kept == {"bash_sandbox": "bwrap"}
    assert problems == []
    # 未知字段在写入口是硬错误：界面不该以为它存进去了。
    with pytest.raises(ProjectPolicyError) as exc:
        validate_project_policy(
            {"bash_sandbox": "bwrap", "allowed_roots": ["/"]}, agent(bash_sandbox="none")
        )
    assert "allowed_roots" in str(exc.value)


def test_unset_fields_are_newer_kept_out_of_the_policy():
    kept, _ = check_project_policy({"bash_sandbox": None, "sandbox_network": None}, agent())
    assert kept == {}


# ---------- 只能更严 ----------


def test_stricter_sandbox_is_accepted():
    # 全局 auto → 项目 bwrap：更严，允许。
    kept, problems = check_project_policy({"bash_sandbox": "bwrap"}, agent(bash_sandbox="auto"))
    assert kept == {"bash_sandbox": "bwrap"}
    assert problems == []


def test_looser_sandbox_is_rejected():
    kept, problems = check_project_policy({"bash_sandbox": "none"}, agent(bash_sandbox="bwrap"))
    assert kept == {}
    assert problems and "更宽松" in problems[0]


def test_network_can_only_be_turned_off():
    kept, _ = check_project_policy({"sandbox_network": False}, agent(sandbox_network=True))
    assert kept == {"sandbox_network": False}
    kept, problems = check_project_policy({"sandbox_network": True}, agent(sandbox_network=False))
    assert kept == {}
    assert problems and "不能单独放开网络" in problems[0]


def test_approval_mode_can_only_get_stricter():
    kept, _ = check_project_policy({"approval_mode": "always"}, agent(approval_mode="manual"))
    assert kept == {"approval_mode": "always"}
    kept, problems = check_project_policy({"approval_mode": "auto"}, agent(approval_mode="manual"))
    assert kept == {}
    assert problems and "更宽松" in problems[0]


def test_auto_approve_can_only_shrink():
    kept, _ = check_project_policy(
        {"auto_approve": ["read"]}, agent(auto_approve=["read", "glob"])
    )
    assert kept == {"auto_approve": ["read"]}
    kept, problems = check_project_policy(
        {"auto_approve": ["read", "bash"]}, agent(auto_approve=["read"])
    )
    assert kept == {}
    assert problems and "bash" in problems[0]


def test_secret_masks_can_only_grow():
    kept, _ = check_project_policy(
        {"secret_masks": ["/a", "/b"]}, agent(secret_masks=["/a"])
    )
    assert kept == {"secret_masks": ["/a", "/b"]}
    kept, problems = check_project_policy({"secret_masks": []}, agent(secret_masks=["/a"]))
    assert kept == {}
    assert problems and "/a" in problems[0]


def test_bad_value_type_drops_only_that_field():
    kept, problems = check_project_policy(
        {"bash_sandbox": "chroot", "sandbox_network": False}, agent(bash_sandbox="auto")
    )
    assert kept == {"sandbox_network": False}
    assert problems and "bash_sandbox" in problems[0]


# ---------- 放宽开关 ----------


def test_relax_switch_allows_loosening():
    kept, problems = check_project_policy(
        {"bash_sandbox": "none", "sandbox_network": True},
        agent(bash_sandbox="bwrap", sandbox_network=False, allow_project_relax=True),
    )
    assert problems == []
    assert kept == {"bash_sandbox": "none", "sandbox_network": True}


def test_relax_switch_is_read_from_global_agent_when_not_passed():
    cfg = agent(bash_sandbox="bwrap", allow_project_relax=True)
    assert effective_policy(cfg, {"bash_sandbox": "none"}) == {"bash_sandbox": "none"}


# ---------- 全局事后收紧 → 退化继承 ----------


def test_stale_override_degrades_to_inherit_after_global_tightens():
    # 写入时全局是 none，项目选了 auto 之外更松的配置；之后部署方收紧到 bwrap。
    stored = {"bash_sandbox": "auto"}
    assert effective_policy(agent(bash_sandbox="none"), stored) == {"bash_sandbox": "auto"}
    assert effective_policy(agent(bash_sandbox="bwrap"), stored) == {}


def test_resolved_values_falls_back_per_field():
    stored = {"bash_sandbox": "auto", "approval_mode": "always"}
    values = resolved_values(agent(bash_sandbox="bwrap", approval_mode="manual"), stored)
    assert values["bash_sandbox"] == "bwrap"  # 过期的那项退化成全局
    assert values["approval_mode"] == "always"  # 仍然更严的那项照用


def test_inherited_values_reports_global_defaults():
    values = inherited_values(agent(bash_sandbox="bwrap", auto_approve=["read"]))
    assert values["bash_sandbox"] == "bwrap"
    assert values["auto_approve"] == ["read"]
    assert values["secret_masks"] == []
    assert set(values) == set(PROJECT_POLICY_FIELDS)


# ---------- 执行侧/审批侧的切片 ----------


def test_executor_and_approval_slices_are_disjoint():
    policy = {
        "bash_sandbox": "bwrap",
        "sandbox_network": False,
        "secret_masks": ["/a"],
        "approval_mode": "always",
        "auto_approve": ["read"],
    }
    assert set(executor_policy(policy)) == {"bash_sandbox", "sandbox_network", "secret_masks"}
    assert set(approval_policy(policy)) == {"approval_mode", "auto_approve"}
    assert executor_policy(None) == {}
    assert approval_policy("坏数据") == {}


def test_policy_from_payload_ignores_junk():
    assert policy_from_payload({"bash_sandbox": "bwrap", "x": 1}) == {"bash_sandbox": "bwrap"}
    assert policy_from_payload(None) == {}
    assert policy_from_payload(["nope"]) == {}
