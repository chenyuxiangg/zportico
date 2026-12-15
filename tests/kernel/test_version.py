"""版本号只能有一处字面量：`src/portico/version.py`。

这里守住「单一来源」这个不变量——一旦有人在 pyproject/package.json/Dockerfile/CI 里
又写一份版本号，测试立刻失败，避免又回到多处手动同步。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from portico import __version__
from portico.version import __version__ as source_version

ROOT = Path(__file__).resolve().parents[2]
VERSION_FILE = ROOT / "src" / "portico" / "version.py"

SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def test_package_exports_source_version():
    """portico.__version__ 必须就是 version.py 里那个值，不能另有一份。"""
    assert __version__ == source_version
    assert SEMVER.match(__version__), f"版本号应是 x.y.z：{__version__}"


def test_version_file_has_single_literal():
    text = VERSION_FILE.read_text(encoding="utf-8")
    assignments = re.findall(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    assert assignments == [__version__]


def test_init_reexports_without_literal():
    """__init__.py 只做 re-export；自己写版本号就会和唯一来源脱节。"""
    text = (ROOT / "src" / "portico" / "__init__.py").read_text(encoding="utf-8")
    assert not re.search(r'__version__\s*=\s*["\']', text)
    assert "from .version import __version__" in text


def test_pyproject_reads_version_from_source():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert "version" not in project, "pyproject.toml 不应写死 version"
    assert project["dynamic"] == ["version"]
    hatch = data["tool"]["hatch"]["version"]
    assert hatch["path"] == "src/portico/version.py"
    assert hatch["expression"] == "__version__"


def test_web_package_has_no_version():
    text = (ROOT / "web" / "package.json").read_text(encoding="utf-8")
    assert '"version"' not in text, "web/package.json 不应有 version，前端版本来自 version.py"


def test_vite_injects_version_from_python_source():
    text = (ROOT / "web" / "vite.config.ts").read_text(encoding="utf-8")
    assert "../src/portico/version.py" in text
    assert "__APP_VERSION__" in text


def test_frontend_version_module_reads_injected_constant():
    text = (ROOT / "web" / "src" / "lib" / "version.ts").read_text(encoding="utf-8")
    assert "__APP_VERSION__" in text
    assert not re.search(r"['\"]\d+\.\d+\.\d+['\"]", text), "version.ts 不应写死版本号"


def test_dockerfile_does_not_take_version_arg():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "APP_VERSION" not in text, "Dockerfile 不应有 APP_VERSION 构建参数"
    assert "PORTICO_VERSION" not in text, "Dockerfile 不应覆盖 PORTICO_VERSION 环境变量"


def test_release_workflow_verifies_tag_against_source():
    text = (ROOT / ".github" / "workflows" / "release-image.yml").read_text(encoding="utf-8")
    assert "src/portico/version.py" in text
    assert "APP_VERSION" not in text


def test_bump_script_reports_consistent_state():
    """改版本脚本的自检也要通过：它就是给人和 CI 用的那份检查。"""
    import importlib.util

    path = ROOT / "scripts" / "bump-version.py"
    spec = importlib.util.spec_from_file_location("bump_version", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.read_version() == __version__
    assert module.check() == 0
