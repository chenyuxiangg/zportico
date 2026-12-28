"""Linux bash 沙箱（bubblewrap）的接线测试。

macOS 上跑不了真正的 bwrap，这里验证两件事：
- 命令行拼装：只读根、工作区可写、tmpfs 先于工作区 bind、网络跟随配置、环境清空；
- 执行接线：用假 bwrap（记录参数后 exec）确认 Python 执行器把 bash 交给它，
  并验证 bwrap 缺失时 fail-closed、none 模式不套沙箱。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from plugins.tools_code.portico_tools_code import CodeTools, Config
from plugins.tools_code.tools_code_linux import build_bwrap_argv, find_bwrap


def _fake_bwrap(tmp_path: Path, args_file: Path) -> Path:
    script = tmp_path / "bwrap"
    script.write_text(
        "#!/bin/sh\n"
        f'printf \'%s\\n\' "$@" > "{args_file}"\n'
        'while [ "$1" != "--" ] && [ $# -gt 0 ]; do shift; done\n'
        "shift\n"
        'exec "$@"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def test_argv_is_readonly_root_workspace_rw_and_shares_network_by_default(ws: Path) -> None:
    argv = build_bwrap_argv(
        bwrap="/usr/bin/bwrap",
        workspace=ws,
        command="echo hi",
        env={"PATH": "/usr/bin:/bin", "HOME": str(ws), "TMPDIR": "/tmp"},
        mask_paths=[],
    )
    joined = " ".join(argv)
    assert "--unshare-all" in argv
    assert "--die-with-parent" in argv
    assert argv[argv.index("--ro-bind") : argv.index("--ro-bind") + 3] == ["--ro-bind", "/", "/"]
    assert argv[argv.index("--bind") : argv.index("--bind") + 3] == ["--bind", str(ws), str(ws)]
    # /tmp 是 tmpfs，且必须在工作区 bind 之前（工作区可能就在 /tmp 下）；
    # 更关键的是必须在 `--ro-bind / /` 之后，否则只读根会把 /tmp 盖回只读。
    assert argv.index("--ro-bind") < argv.index("--tmpfs") < argv.index("--bind")
    assert "--clearenv" in argv
    assert "--setenv" in argv
    assert "--proc" in argv
    assert argv[-6:] == ["--", "/bin/bash", "--noprofile", "--norc", "-c", "echo hi"]
    assert "echo hi" in argv
    assert "unshare-net" not in joined  # 由 --unshare-all 覆盖，不重复传
    # 对齐 DSH：沙箱只管文件效果，网络默认与宿主共享。
    assert "--share-net" in argv
    assert argv.index("--unshare-all") < argv.index("--share-net")


def test_argv_can_deny_network(ws: Path) -> None:
    argv = build_bwrap_argv(
        bwrap="/usr/bin/bwrap",
        workspace=ws,
        command="echo hi",
        env={},
        mask_paths=[],
        allow_network=False,
    )
    assert "--unshare-all" in argv
    assert "--share-net" not in argv


async def test_bash_runs_through_fake_bwrap(ws: Path, tmp_path: Path) -> None:
    args_file = tmp_path / "bwrap-args.txt"
    bwrap = _fake_bwrap(tmp_path, args_file)
    tools = CodeTools(
        Config(bash_sandbox="bwrap", bwrap_bin=str(bwrap)),
        allow_bash=True, mask_paths=[])
    result = await tools.execute(
        "bash", {"command": "printf 'hi %s' \"$0\""}, context={"workspace": str(ws)}
    )
    assert result.meta["exit_code"] == 0
    assert result.meta["sandbox"] == "bwrap"
    assert "hi" in result.value
    args = args_file.read_text(encoding="utf-8").splitlines()
    assert "--unshare-all" in args
    assert str(ws) in args
    assert "printf 'hi %s' \"$0\"" in args


async def test_bash_without_bwrap_fails_closed(ws: Path) -> None:
    tools = CodeTools(
        Config(bash_sandbox="bwrap", bwrap_bin="/nonexistent/bwrap"),
        allow_bash=True, mask_paths=[])
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("bash", {"command": "echo hi"}, context={"workspace": str(ws)})
    assert "sandbox_unavailable" in str(excinfo.value)


async def test_none_mode_does_not_use_bwrap(ws: Path, tmp_path: Path) -> None:
    args_file = tmp_path / "bwrap-args.txt"
    bwrap = _fake_bwrap(tmp_path, args_file)
    tools = CodeTools(
        Config(bash_sandbox="none", bwrap_bin=str(bwrap)),
        allow_bash=True, mask_paths=[])
    result = await tools.execute("bash", {"command": "echo plain"}, context={"workspace": str(ws)})
    assert result.meta["sandbox"] == "none"
    assert "plain" in result.value
    assert not args_file.exists()


def test_find_bwrap_prefers_existing_path(tmp_path: Path) -> None:
    script = tmp_path / "bwrap"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    assert find_bwrap(str(script)) == str(script)
    assert find_bwrap(str(tmp_path / "missing")) is None


def test_argv_has_no_duplicate_namespace_flags(ws: Path) -> None:
    argv = build_bwrap_argv(
        bwrap="bwrap", workspace=ws, command="true", env={}, mask_paths=[]
    )
    assert argv.count("--unshare-all") == 1


def test_argv_can_skip_proc_mount_for_containers(ws: Path) -> None:
    argv = build_bwrap_argv(
        bwrap="bwrap",
        workspace=ws,
        command="true",
        env={},
        mask_paths=[],
        mount_proc=False,
    )
    assert "--proc" not in argv
    assert "--dev" in argv


def test_argv_masks_required_secret_paths(ws: Path, tmp_path: Path) -> None:
    """必须遮蔽的路径存在时挂空 tmpfs。"""
    data = tmp_path / "data"
    config = tmp_path / "config"
    for path in (data, config):
        path.mkdir()
    argv = build_bwrap_argv(
        bwrap="bwrap",
        workspace=ws,
        command="true",
        env={},
        mask_paths=[str(data), str(config)],
    )
    for path in (data, config):
        index = argv.index(str(path))
        assert argv[index - 1] == "--tmpfs"
    # 遮蔽必须在只读根之后、工作区 bind 之前
    assert argv.index("--ro-bind") < argv.index(str(data)) < argv.index("--bind")


def test_argv_raises_when_required_mask_is_missing(ws: Path, tmp_path: Path) -> None:
    """必须遮蔽的路径不存在 = 沙箱保证不了：直接报错，不静默跳过。

    旧实现是「路径不存在就跳过」，换部署形态后遮蔽会静默失效，
    agent 的 bash 就能直接读到 secrets.yaml 与模型密钥。
    """
    missing = tmp_path / "missing"
    with pytest.raises(ValueError, match="必须遮蔽的路径不存在"):
        build_bwrap_argv(
            bwrap="bwrap",
            workspace=ws,
            command="true",
            env={},
            mask_paths=[str(missing)],
        )


def test_argv_masks_optional_paths_when_present(ws: Path, tmp_path: Path) -> None:
    """可选遮蔽的路径存在才遮蔽，不存在就跳过（如容器里没有 ~/.ssh）。"""
    ssh = tmp_path / "ssh"
    ssh.mkdir()
    argv = build_bwrap_argv(
        bwrap="bwrap",
        workspace=ws,
        command="true",
        env={},
        mask_paths=[],
        optional_mask_paths=[str(ssh), str(tmp_path / "nope")],
    )
    assert argv[argv.index(str(ssh)) - 1] == "--tmpfs"
    assert str(tmp_path / "nope") not in argv


# ---------- 项目级额外授权可写目录 ----------


def test_extra_write_roots_are_bound_readwrite(ws: Path, tmp_path: Path) -> None:
    """额外可写根要显式 --bind：`--ro-bind / /` 只给了只读。"""
    extra = tmp_path / "cache"
    extra.mkdir()
    argv = build_bwrap_argv(
        bwrap="/usr/bin/bwrap",
        workspace=ws,
        command="echo hi",
        env={"PATH": "/usr/bin:/bin"},
        mask_paths=[],
        extra_write_roots=[str(extra)],
    )
    flat = " ".join(argv)
    assert f"--bind {extra} {extra}" in flat


def test_mask_wins_over_extra_write_root(ws: Path, tmp_path: Path) -> None:
    """落在遮蔽路径里的额外根必须跳过：遮蔽不能被 --bind 重新打开。

    bwrap 按参数顺序生效，mask 先挂 tmpfs、后挂的 bind 会盖住它——所以这里
    不是「靠顺序」而是**显式跳过**，避免以后调整顺序时悄悄漏掉。
    """
    secret = tmp_path / "secret-dir"
    secret.mkdir()
    inner = secret / "nested"
    inner.mkdir()
    argv = build_bwrap_argv(
        bwrap="/usr/bin/bwrap",
        workspace=ws,
        command="echo hi",
        env={"PATH": "/usr/bin:/bin"},
        mask_paths=[str(secret)],
        extra_write_roots=[str(secret), str(inner)],
    )
    flat = " ".join(argv)
    assert f"--bind {secret} {secret}" not in flat
    assert f"--bind {inner} {inner}" not in flat
    # 遮蔽本身还在。
    assert f"--tmpfs {secret}" in flat


def test_extra_write_root_inside_workspace_is_not_duplicated(ws: Path) -> None:
    """额外根等于工作区时不必再 bind 一次（已经在可写挂载里）。"""
    argv = build_bwrap_argv(
        bwrap="/usr/bin/bwrap",
        workspace=ws,
        command="echo hi",
        env={"PATH": "/usr/bin:/bin"},
        mask_paths=[],
        extra_write_roots=[str(ws)],
    )
    assert argv.count("--bind") == 1


def test_extra_write_roots_skip_nonexistent_and_files(ws: Path, tmp_path: Path) -> None:
    """不存在或不是目录的路径直接跳过：挂不上还硬塞会让整个 bash 起不来。"""
    missing = tmp_path / "gone"
    a_file = tmp_path / "afile.txt"
    a_file.write_text("x\n", encoding="utf-8")
    argv = build_bwrap_argv(
        bwrap="/usr/bin/bwrap",
        workspace=ws,
        command="echo hi",
        env={"PATH": "/usr/bin:/bin"},
        mask_paths=[],
        extra_write_roots=[str(missing), str(a_file)],
    )
    flat = " ".join(argv)
    assert str(missing) not in flat
    assert str(a_file) not in flat


def test_no_extra_write_roots_keeps_argv_unchanged(ws: Path) -> None:
    """不传额外根时命令行与改动前一致（只有 /tmp 与工作区两处挂载）。"""
    argv = build_bwrap_argv(
        bwrap="/usr/bin/bwrap",
        workspace=ws,
        command="echo hi",
        env={"PATH": "/usr/bin:/bin"},
        mask_paths=[],
    )
    assert argv.count("--bind") == 1
