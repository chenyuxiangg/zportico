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
    )
    joined = " ".join(argv)
    assert "--unshare-all" in argv
    assert "--die-with-parent" in argv
    assert argv[argv.index("--ro-bind") : argv.index("--ro-bind") + 3] == ["--ro-bind", "/", "/"]
    assert argv[argv.index("--bind") : argv.index("--bind") + 3] == ["--bind", str(ws), str(ws)]
    # /tmp 是 tmpfs，且必须在工作区 bind 之前（工作区可能就在 /tmp 下）
    assert argv.index("--tmpfs") < argv.index("--bind")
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
        allow_network=False,
    )
    assert "--unshare-all" in argv
    assert "--share-net" not in argv


async def test_bash_runs_through_fake_bwrap(ws: Path, tmp_path: Path) -> None:
    args_file = tmp_path / "bwrap-args.txt"
    bwrap = _fake_bwrap(tmp_path, args_file)
    tools = CodeTools(
        Config(bash_sandbox="bwrap", bwrap_bin=str(bwrap)),
        allow_bash=True,
    )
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
        allow_bash=True,
    )
    with pytest.raises(ValueError) as excinfo:
        await tools.execute("bash", {"command": "echo hi"}, context={"workspace": str(ws)})
    assert "sandbox_unavailable" in str(excinfo.value)


async def test_none_mode_does_not_use_bwrap(ws: Path, tmp_path: Path) -> None:
    args_file = tmp_path / "bwrap-args.txt"
    bwrap = _fake_bwrap(tmp_path, args_file)
    tools = CodeTools(
        Config(bash_sandbox="none", bwrap_bin=str(bwrap)),
        allow_bash=True,
    )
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
    argv = build_bwrap_argv(bwrap="bwrap", workspace=ws, command="true", env={})
    assert argv.count("--unshare-all") == 1


def test_argv_can_skip_proc_mount_for_containers(ws: Path) -> None:
    argv = build_bwrap_argv(
        bwrap="bwrap", workspace=ws, command="true", env={}, mount_proc=False
    )
    assert "--proc" not in argv
    assert "--dev" in argv


def test_argv_masks_secret_paths(ws: Path, tmp_path: Path) -> None:
    data = tmp_path / "data"
    config = tmp_path / "config"
    ssh = tmp_path / "ssh"
    for path in (data, config, ssh):
        path.mkdir()
    missing = tmp_path / "missing"
    argv = build_bwrap_argv(
        bwrap="bwrap",
        workspace=ws,
        command="true",
        env={},
        mask_paths=[str(data), str(config), str(ssh), str(missing)],
    )
    for path in (data, config, ssh):
        index = argv.index(str(path))
        assert argv[index - 1] == "--tmpfs"
    assert str(missing) not in argv
    # 遮蔽必须在只读根之后、工作区 bind 之前
    assert argv.index("--ro-bind") < argv.index(str(data)) < argv.index("--bind")
