"""发布产物的布局契约。

CI（`scripts/build-release-artifact.sh`）与部署脚本（`scripts/update-rollback-host.sh`）
按同一份布局约定走：产物里必须有 VERSION、wheel、plugins/、dist/。
布局一改，部署就会装错或者把脏文件带上线，所以这里钉死。
"""

from __future__ import annotations

import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "build-release-artifact.sh"


def _source_tree(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    (src / "plugins" / "demo").mkdir(parents=True)
    (src / "plugins" / "demo" / "plugin.toml").write_text("[plugin]\nid = 'demo'\n", encoding="utf-8")
    (src / "web" / "dist").mkdir(parents=True)
    (src / "web" / "dist" / "index.html").write_text("<html></html>\n", encoding="utf-8")
    # 干扰项：__pycache__ 与 AppleDouble 影子文件都不该进发布包
    (src / "plugins" / "demo" / "__pycache__").mkdir()
    (src / "plugins" / "demo" / "__pycache__" / "x.pyc").write_bytes(b"\x00")
    (src / "plugins" / "demo" / "._plugin.toml").write_bytes(b"\x00\x05\x16\x07\xa3" * 10)
    return src


def _build(tmp_path: Path, version: str = "1.2.3") -> Path:
    src = _source_tree(tmp_path)
    wheel = tmp_path / "portico-1.2.3-py3-none-any.whl"
    wheel.write_bytes(b"fake wheel")
    out = tmp_path / "out"
    subprocess.run(
        [
            "bash",
            str(SCRIPT),
            "--version",
            version,
            "--output-dir",
            str(out),
            "--source-dir",
            str(src),
            "--wheel",
            str(wheel),
        ],
        check=True,
        capture_output=True,
    )
    return out / f"portico-release-{version}.tar.gz"


def test_artifact_contains_expected_layout(tmp_path: Path) -> None:
    tarball = _build(tmp_path)
    assert tarball.is_file()
    with tarfile.open(tarball) as tar:
        names = set(tar.getnames())
        assert "VERSION" in names
        assert "dist/index.html" in names
        assert "plugins/demo/plugin.toml" in names
        assert any(name.endswith(".whl") for name in names)
        version = tar.extractfile("VERSION").read().decode("utf-8").strip()  # type: ignore[union-attr]
        assert version == "1.2.3"


def test_artifact_excludes_pycache_and_appledouble(tmp_path: Path) -> None:
    """__pycache__ 会让插件加载到过期字节码；AppleDouble 影子文件按 UTF-8 读会抛解码错误。"""
    tarball = _build(tmp_path)
    with tarfile.open(tarball) as tar:
        names = tar.getnames()
    assert not [name for name in names if "__pycache__" in name]
    assert not [name for name in names if Path(name).name.startswith("._")]


def test_build_script_requires_version(tmp_path: Path) -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT), "--output-dir", str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "--version" in result.stderr


def test_build_script_requires_output_dir(tmp_path: Path) -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT), "--version", "1.2.3"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "--output-dir" in result.stderr
