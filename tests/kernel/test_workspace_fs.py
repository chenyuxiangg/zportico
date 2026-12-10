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
