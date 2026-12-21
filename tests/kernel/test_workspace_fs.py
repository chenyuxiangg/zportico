"""WorkspaceFS 的路径围栏测试（zgraph jail 语义移植）。

规则照 docs/zgraph-assessment.md §3.1：词法拒绝 `..` → realpath 解析符号链接 →
组件级前缀 → 敏感文件默认拒绝 → 写入只允许普通文件。
"""

from __future__ import annotations

import pytest

from portico.kernel.errors import InvalidRequest, PermissionDenied
from portico.kernel.fs import WorkspaceFS, is_sensitive_path


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "src").mkdir()
    (root / "src" / "calc.py").write_text("def divide(a, b):\n    return a / b\n", encoding="utf-8")
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    return WorkspaceFS(root)


def test_read_inside_root(ws):
    text = ws.read_text("src/calc.py")
    assert "divide" in text
    assert ws.exists("README.md")
    assert ws.is_dir("src")


def test_absolute_path_inside_root_ok(ws, tmp_path):
    text = ws.read_text(str(tmp_path / "workspace" / "README.md"))
    assert "demo" in text


@pytest.mark.parametrize(
    "bad",
    ["../outside.txt", "src/../../escape.txt", "../../etc/passwd"],
)
def test_lexical_dotdot_rejected(ws, bad):
    with pytest.raises(PermissionDenied) as exc:
        ws.read_text(bad)
    assert exc.value.code == "path_escape"


def test_absolute_path_outside_root_rejected(ws, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    with pytest.raises(PermissionDenied) as exc:
        ws.read_text(str(outside))
    assert exc.value.code == "path_escape"


def test_symlink_escape_rejected(ws, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = ws.root / "link.txt"
    link.symlink_to(outside)
    with pytest.raises(PermissionDenied) as exc:
        ws.read_text("link.txt")
    assert exc.value.code == "path_escape"


def test_symlink_dir_escape_rejected_on_write(ws, tmp_path):
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    link_dir = ws.root / "linkdir"
    link_dir.symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(PermissionDenied):
        ws.write_text("linkdir/new.txt", "x")


def test_write_through_missing_path_with_symlinked_parent_rejected(ws, tmp_path):
    outside_dir = tmp_path / "outside_dir2"
    outside_dir.mkdir()
    link_dir = ws.root / "linkdir2"
    link_dir.symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(PermissionDenied):
        ws.write_text("linkdir2/sub/new.txt", "x")


@pytest.mark.parametrize(
    "sensitive",
    [
        ".env",
        ".env.local",
        "server.pem",
        "id_rsa",
        "id_rsa.pub",
        "id_ed25519",
        "db.key",
        "vault.kdbx",
    ],
)
def test_is_sensitive_path_matches(sensitive):
    assert is_sensitive_path(f"src/{sensitive}")
    assert is_sensitive_path(sensitive)


@pytest.mark.parametrize("plain", ["main.py", "src/calc.py", "docs/design.md", "envelope.txt"])
def test_is_sensitive_path_allows_plain_names(plain):
    assert not is_sensitive_path(plain)


@pytest.mark.parametrize("dir_name", [".git", "node_modules", ".ssh"])
def test_sensitive_dirs_rejected_for_read(ws, dir_name):
    (ws.root / dir_name).mkdir()
    with pytest.raises(PermissionDenied) as exc:
        ws.read_text(f"{dir_name}/config")
    assert exc.value.code == "sensitive"


def test_sensitive_read_can_be_explicitly_allowed(ws):
    (ws.root / ".env").write_text("TOKEN=1", encoding="utf-8")
    assert "TOKEN" in ws.read_text(".env", allow_sensitive=True)


def test_sensitive_write_rejected(ws):
    with pytest.raises(PermissionDenied):
        ws.write_text("certs/server.pem", "key")


def test_write_to_directory_rejected(ws):
    with pytest.raises(PermissionDenied) as exc:
        ws.write_text("src", "x")
    assert exc.value.code == "not_regular_file"


def test_write_is_atomic_and_creates_parents(ws):
    ws.write_text("pkg/sub/new.py", "print('hi')\n")
    assert (ws.root / "pkg" / "sub" / "new.py").read_text(encoding="utf-8") == "print('hi')\n"
    assert not list(ws.root.glob("**/*.portico-tmp"))


def test_empty_and_dot_paths_rejected(ws):
    with pytest.raises(InvalidRequest):
        ws.read_text("")
    with pytest.raises(InvalidRequest):
        ws.read_text("   ")


def test_root_must_be_existing_directory(tmp_path):
    with pytest.raises(InvalidRequest):
        WorkspaceFS(tmp_path / "missing")


# ---------- 项目级额外授权根 ----------


def _extra_layout(tmp_path):
    """工作区 + 一个额外可读目录 + 一个额外可写目录 + 一个未授权的邻居。"""
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "inside.txt").write_text("inside\n", encoding="utf-8")
    reads = tmp_path / "shared-docs"
    reads.mkdir()
    (reads / "spec.md").write_text("# spec\n", encoding="utf-8")
    writes = tmp_path / "scratch"
    writes.mkdir()
    (writes / "note.txt").write_text("old\n", encoding="utf-8")
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")
    return ws, reads, writes, outside


def test_extra_read_root_allows_read(tmp_path):
    ws_dir, reads, _, _ = _extra_layout(tmp_path)
    fs = WorkspaceFS(ws_dir, extra_read=[reads])
    assert fs.read_text(reads / "spec.md") == "# spec\n"
    assert fs.exists(reads / "spec.md")


def test_extra_read_root_denies_write(tmp_path):
    """只读根就是只读：写进去要按越界拒绝，不能悄悄降级成可写。"""
    ws_dir, reads, _, _ = _extra_layout(tmp_path)
    fs = WorkspaceFS(ws_dir, extra_read=[reads])
    with pytest.raises(PermissionDenied) as excinfo:
        fs.write_text(reads / "new.txt", "x")
    assert excinfo.value.code == "path_escape"


def test_extra_write_root_implies_read(tmp_path):
    ws_dir, _, writes, _ = _extra_layout(tmp_path)
    fs = WorkspaceFS(ws_dir, extra_write=[writes])
    assert fs.read_text(writes / "note.txt") == "old\n"
    fs.write_text(writes / "note.txt", "new\n")
    assert (writes / "note.txt").read_text() == "new\n"


def test_unauthorized_sibling_still_rejected(tmp_path):
    """授权了一个目录不等于授权了它的邻居。"""
    ws_dir, reads, _, outside = _extra_layout(tmp_path)
    fs = WorkspaceFS(ws_dir, extra_read=[reads])
    with pytest.raises(PermissionDenied) as excinfo:
        fs.read_text(outside / "secret.txt")
    assert excinfo.value.code == "path_escape"


def test_dotdot_still_rejected_with_extra_roots(tmp_path):
    """有额外根也不能用 `..`：词法层先行拒绝，不给解析后仍在里面的侥幸。"""
    ws_dir, reads, _, _ = _extra_layout(tmp_path)
    fs = WorkspaceFS(ws_dir, extra_read=[reads])
    with pytest.raises(PermissionDenied) as excinfo:
        fs.resolve(f"{reads}/../private/secret.txt")
    assert excinfo.value.code == "path_escape"


def test_relative_path_still_resolves_against_workspace(tmp_path):
    """相对路径始终相对工作区：授权额外根不该让相对路径改变目标。"""
    ws_dir, reads, _, _ = _extra_layout(tmp_path)
    fs = WorkspaceFS(ws_dir, extra_read=[reads])
    assert fs.resolve("inside.txt") == (ws_dir / "inside.txt").resolve()
    # 额外根里有 spec.md，但相对路径不会被解析过去——落点仍是工作区内。
    assert fs.resolve("spec.md") == (ws_dir / "spec.md").resolve()
    assert not (ws_dir / "spec.md").exists()


def test_sensitive_files_rejected_inside_extra_root(tmp_path):
    """额外根不是「免检查区」：里面的 .env / .git 一样拒绝。"""
    ws_dir, reads, _, _ = _extra_layout(tmp_path)
    (reads / ".env").write_text("TOKEN=1\n", encoding="utf-8")
    (reads / ".git").mkdir()
    fs = WorkspaceFS(ws_dir, extra_read=[reads])
    with pytest.raises(PermissionDenied) as excinfo:
        fs.read_text(reads / ".env")
    assert excinfo.value.code == "sensitive"
    with pytest.raises(PermissionDenied) as excinfo:
        fs.read_text(reads / ".git" / "config")
    assert excinfo.value.code == "sensitive"


def test_symlink_in_extra_root_pointing_outside_rejected(tmp_path):
    """额外根里的符号链接指向未授权处：按 realpath 判定，拒绝。"""
    ws_dir, reads, _, outside = _extra_layout(tmp_path)
    (reads / "link.txt").symlink_to(outside / "secret.txt")
    fs = WorkspaceFS(ws_dir, extra_read=[reads])
    with pytest.raises(PermissionDenied) as excinfo:
        fs.read_text(reads / "link.txt")
    assert excinfo.value.code == "path_escape"


def test_symlinked_extra_root_is_normalized(tmp_path):
    """额外根本身是符号链接：按真实位置算，仍然可读。"""
    ws_dir, reads, _, _ = _extra_layout(tmp_path)
    alias = tmp_path / "docs-alias"
    alias.symlink_to(reads)
    fs = WorkspaceFS(ws_dir, extra_read=[alias])
    assert fs.read_text(reads / "spec.md") == "# spec\n"
    assert fs.read_text(alias / "spec.md") == "# spec\n"


def test_write_root_cannot_escape_through_symlinked_parent(tmp_path):
    """可写根里，穿符号链接写到外面仍然拒绝（与主围栏同一规则）。"""
    ws_dir, _, writes, outside = _extra_layout(tmp_path)
    (writes / "escape").symlink_to(outside)
    fs = WorkspaceFS(ws_dir, extra_write=[writes])
    with pytest.raises(PermissionDenied) as excinfo:
        fs.write_text(writes / "escape" / "pwn.txt", "x")
    assert excinfo.value.code == "path_escape"


def test_workspace_duplicate_and_blank_roots_are_ignored(tmp_path):
    """把工作区本身或空串重复配进来不该出错，也不该重复计算。"""
    ws_dir, reads, _, _ = _extra_layout(tmp_path)
    fs = WorkspaceFS(ws_dir, extra_read=[str(ws_dir), "", "   ", reads, reads])
    assert fs.extra_roots == (reads.resolve(),)
    assert fs.read_text("inside.txt") == "inside\n"


def test_no_extra_roots_keeps_original_behavior(tmp_path):
    """不给额外根 = 与改动前完全一致。"""
    ws_dir, _, _, outside = _extra_layout(tmp_path)
    fs = WorkspaceFS(ws_dir)
    assert fs.extra_roots == ()
    with pytest.raises(PermissionDenied):
        fs.read_text(outside / "secret.txt")
