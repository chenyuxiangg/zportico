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
    path_policy,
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


# ---------- 额外授权目录（项目级「可访问目录」） ----------


def _roots(tmp_path):
    """部署方划定的 allowed_roots 内部布局：一个父目录 + 两个子目录 + 外面的邻居。"""
    base = tmp_path / "code"
    base.mkdir()
    shared = base / "shared"
    shared.mkdir()
    scratch = base / "scratch"
    scratch.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    return str(base), str(shared), str(scratch), str(outside)


def test_extra_roots_rejected_when_relax_disabled(tmp_path):
    """额外授权目录 = 碰工作区之外 = 放宽：开关没开就不许存。"""
    base, shared, _, _ = _roots(tmp_path)
    kept, problems = check_project_policy(
        {"extra_read_roots": [shared]}, agent(allowed_roots=[base])
    )
    assert kept == {}
    assert any("超出了会话工作区" in problem for problem in problems)
    with pytest.raises(ProjectPolicyError) as exc:
        validate_project_policy(
            {"extra_read_roots": [shared]}, agent(allowed_roots=[base])
        )
    assert "allow_project_relax" in str(exc.value)


def test_extra_roots_allowed_when_relax_enabled(tmp_path):
    base, shared, scratch, _ = _roots(tmp_path)
    cfg = agent(allowed_roots=[base], allow_project_relax=True)
    kept, problems = check_project_policy(
        {"extra_read_roots": [shared], "extra_write_roots": [scratch]}, cfg
    )
    assert problems == []
    assert kept == {"extra_read_roots": [shared], "extra_write_roots": [scratch]}


def test_extra_roots_outside_allowed_roots_rejected_even_with_relax(tmp_path):
    """硬上限：就算放宽开关打开，也不能越出部署方划定的 allowed_roots。"""
    base, _, _, outside = _roots(tmp_path)
    cfg = agent(allowed_roots=[base], allow_project_relax=True)
    kept, problems = check_project_policy({"extra_read_roots": [outside]}, cfg)
    assert kept == {}
    assert any("不在部署方允许的目录范围内" in problem for problem in problems)
    # 写入口同样拒绝，且提示里点明是硬上限，而不是让部署方去开开关。
    with pytest.raises(ProjectPolicyError) as exc:
        validate_project_policy({"extra_write_roots": [outside]}, cfg)
    assert "allowed_roots 是硬上限" in str(exc.value)


def test_extra_roots_rejected_when_allowed_roots_unset(tmp_path):
    """没配 allowed_roots 就无从证明在范围内：fail-closed。"""
    _, shared, _, _ = _roots(tmp_path)
    cfg = agent(allowed_roots=[], allow_project_relax=True)
    kept, problems = check_project_policy({"extra_read_roots": [shared]}, cfg)
    assert kept == {}
    assert any("不在部署方允许的目录范围内" in problem for problem in problems)


def test_extra_root_equal_to_allowed_root_is_fine(tmp_path):
    """授权 allowed_roots 本身是合法上界（等于把整个允许区开放）。"""
    base, _, _, _ = _roots(tmp_path)
    cfg = agent(allowed_roots=[base], allow_project_relax=True)
    kept, problems = check_project_policy({"extra_read_roots": [base]}, cfg)
    assert problems == []
    assert kept == {"extra_read_roots": [base]}


def test_extra_root_symlink_escaping_allowed_roots_rejected(tmp_path):
    """符号链接指向 allowed_roots 之外：按 realpath 判，拒绝。"""
    base, _, _, outside = _roots(tmp_path)
    link = tmp_path / "code" / "sneaky"
    link.symlink_to(outside)
    cfg = agent(allowed_roots=[base], allow_project_relax=True)
    kept, problems = check_project_policy({"extra_read_roots": [str(link)]}, cfg)
    assert kept == {}
    assert any("不在部署方允许的目录范围内" in problem for problem in problems)


def test_extra_roots_do_not_leak_into_executor_or_approval_policy(tmp_path):
    """额外根只影响文件围栏：不该被当成沙箱/审批字段传下去。"""
    base, shared, scratch, _ = _roots(tmp_path)
    policy = {
        "extra_read_roots": [shared],
        "extra_write_roots": [scratch],
        "bash_sandbox": "bwrap",
    }
    assert "extra_read_roots" not in executor_policy(policy)
    assert "extra_write_roots" not in executor_policy(policy)
    assert "extra_read_roots" not in approval_policy(policy)
    assert path_policy(policy) == {
        "extra_read_roots": [shared],
        "extra_write_roots": [scratch],
    }


def test_path_policy_empty_when_unset(tmp_path):
    """没配额外根时 path_policy 为空 = 围栏行为与改动前完全一致。"""
    assert path_policy({}) == {}
    assert path_policy({"extra_read_roots": []}) == {}
    assert path_policy(None) == {}


def test_inherited_extra_roots_are_empty(tmp_path):
    """全局没有额外根这个概念：继承值恒为空列表。"""
    base, _, _, _ = _roots(tmp_path)
    cfg = agent(allowed_roots=[base])
    assert inherited_values(cfg)["extra_read_roots"] == []
    assert inherited_values(cfg)["extra_write_roots"] == []
    # 全局收紧 allowed_roots 之后，库里指向旧范围的额外根自动退化成空。
    cfg_wide = agent(allowed_roots=[base], allow_project_relax=True)
    overrides = {"extra_read_roots": [base + "/shared"]}
    assert effective_policy(cfg_wide, overrides) == {"extra_read_roots": [base + "/shared"]}
    cfg_narrow = agent(allowed_roots=[base + "/scratch"], allow_project_relax=True)
    assert effective_policy(cfg_narrow, overrides) == {}


def test_extra_roots_survive_payload_roundtrip(tmp_path):
    base, shared, scratch, _ = _roots(tmp_path)
    payload = check_project_policy(
        {"extra_read_roots": [shared], "extra_write_roots": [scratch]},
        agent(allowed_roots=[base], allow_project_relax=True),
    )[0]
    assert policy_from_payload(payload) == payload
