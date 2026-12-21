"""宿主原生部署的契约：安装脚本必须把三处踩过的坑堵住。

这三个坑都在线上真实发生过，而且当初都漏在「文档里写过、脚本里没做」：

1. 漏配 git 身份 —— 容器镜像里有 `git config --system user.name/email`，
   宿主原生少了这一步，agent 提交直接报 `Author identity unknown`；
2. `.git` 里混进别的属主的文件 —— 容器时代 git 以 root 跑，宿主上服务账号
   写不动那些对象目录，git add 报 "insufficient permission for adding an object"；
3. 审批模式被改回 auto —— 工具一律不经人工确认直接执行，界面上不再弹选择框。

这里把三条钉在脚本上：删掉任何一步，测试先红。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTALL_SCRIPT = ROOT / "scripts" / "install-host-service.sh"
UNIT = ROOT / "deploy" / "zportico.service"

#: 安装脚本里把 approval_mode 改回 manual 的那条规则（脚本改了这里就红）。
APPROVAL_SED_RULE = (
    r"s/^\([[:space:]]*approval_mode:[[:space:]]*\)[^[:space:]#]*\(.*\)$/\1manual\2/"
)


def _script_text() -> str:
    return INSTALL_SCRIPT.read_text(encoding="utf-8")


def _script_commands() -> list[str]:
    """脚本里真正会被执行的行（去掉注释行与空行）。

    只看注释会被骗过去：注释里也写着 `git config --system user.name`，
    把命令删掉而注释留着，子串断言照样绿 —— 那样的判据等于没有。
    """
    lines: list[str] = []
    for raw in _script_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        lines.append(line)
    return lines


def test_install_script_is_valid_bash() -> None:
    """脚本会被部署机直接执行，语法错要在这里先红。"""
    result = subprocess.run(
        ["bash", "-n", str(INSTALL_SCRIPT)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_install_script_sets_system_git_identity() -> None:
    """系统级 git 身份：容器镜像有，宿主原生必须有（否则 agent 提交不了）。"""
    commands = _script_commands()
    assert any(
        line.startswith("git config --system user.name") for line in commands
    ), commands
    assert any(
        line.startswith("git config --system user.email") for line in commands
    ), commands


def test_install_script_fixes_workspace_ownership() -> None:
    """工作区属主要对齐到服务账号，否则 .git 里别的属主的文件就写不动。"""
    commands = _script_commands()
    assert any(line.startswith("chown -R") for line in commands), commands
    assert any("safe.directory" in line for line in commands), commands


def test_install_script_flips_approval_mode_to_manual() -> None:
    """审批模式必须是 manual：auto 等于「不经人工确认直接在真实机器上动手」。"""
    commands = _script_commands()
    assert any(
        line.startswith("sed -i.bak") and APPROVAL_SED_RULE in line for line in commands
    ), commands
    assert any(line.strip() == '"manual"' for line in commands) or any(
        "manual" in line for line in commands
    ), commands


def test_install_script_flips_auto_to_manual_in_a_real_config(tmp_path: Path) -> None:
    """拿真实 YAML 跑一遍脚本里那条规则：auto 必须被改成 manual。"""
    config = tmp_path / "portico.yaml"
    config.write_text(
        "agent:\n  allowed_roots:\n  - /workspaces\n  approval_mode: auto\n  auto_approve: []\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["sed", "-i.bak", APPROVAL_SED_RULE, str(config)], check=True, capture_output=True
    )
    assert "approval_mode: manual" in config.read_text(encoding="utf-8")


def test_systemd_unit_keeps_hardening_and_env_file() -> None:
    """单元模板不能把硬化与密钥注入弄丢（这两个是宿主部署的安全底线）。"""
    text = UNIT.read_text(encoding="utf-8")
    assert "EnvironmentFile=" in text
    assert "ProtectSystem=strict" in text
    assert "ProtectHome=read-only" in text
    assert "/workspaces" in text
