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


def test_imports_come_from_this_checkout():
    """`import portico` 必须来自本 checkout 的 src，而不是 site-packages 里的安装副本。

    这是上面所有断言的前提：一旦被测的是安装副本，改完代码跑的仍是旧包，
    version 断言还会拿旧版本号跟这份 version.py 比，报「0.1.83 != 0.1.82」这种
    与改动无关的假失败（v0.1.83 发布时踩过一次，当时只靠 `PYTHONPATH=src` 绕过）。
    守卫由 pyproject.toml 的 `pythonpath = ["src"]` 提供，这里确保它没被人删掉。
    """
    import portico

    imported = Path(portico.__file__).resolve()
    expected = (ROOT / "src" / "portico").resolve()
    assert imported.is_relative_to(expected), (
        f"import portico 落到了 {imported}，应来自本 checkout 的 {expected}；"
        "请检查 pyproject.toml 的 [tool.pytest.ini_options] pythonpath 是否还在"
    )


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


def test_bump_script_rewrite_keeps_trailing_newline():
    """改版本时只替换版本字面量，不能把文件尾的换行吃掉。

    旧实现的正则用 `\\s*$` 收尾，`\\s` 会匹配到行尾换行符，替换后文件末尾少一个
    `\\n`，于是每次 bump 都在 diff 里多出「\\ No newline at end of file」。
    """
    import importlib.util

    path = ROOT / "scripts" / "bump-version.py"
    spec = importlib.util.spec_from_file_location("bump_version_nl", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    text = VERSION_FILE.read_text(encoding="utf-8")
    assert text.endswith("\n"), "version.py 应以换行结尾"
    rewritten = module.PATTERN.sub('__version__ = "9.9.9"', text, count=1)
    assert rewritten.endswith("\n"), "替换版本号后不应吃掉文件尾换行"
    assert '9.9.9' in rewritten
    assert rewritten.count("\n") == text.count("\n")


def test_dev_image_ships_files_the_version_tests_read():
    """dev 镜像必须带上本文件读的那几个文件，否则 CI 里的 pytest 会 FileNotFoundError。

    CI 在 `--target dev` 里跑 pytest，而 dev 阶段的 COPY 清单是刻意收窄的。
    本文件守不变量要读 Dockerfile / release-image.yml / scripts，一旦有人收紧
    这份清单，就得在这里先失败，而不是等 tag 推上去后 CI 跑 15 分钟才发现。
    """
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    dev_stage = text.split("FROM toolchain AS dev", 1)[1].split("\nFROM ", 1)[0]
    copied = _dev_stage_copy_sources(dev_stage)
    for required in ("tests", "Dockerfile", "scripts", ".github/workflows/release-image.yml"):
        assert required in copied, f"dev 镜像缺少 {required}，本文件的版本不变量测试会失败"


def _dev_stage_copy_sources(stage: str) -> set[str]:
    """从 dev 阶段的 COPY 指令里抽出被复制进镜像的仓库路径。"""
    import shlex

    sources: set[str] = set()
    for line in stage.splitlines():
        line = line.strip()
        if not line.upper().startswith("COPY "):
            continue
        parts = shlex.split(line)[1:]
        # 去掉 `--from=...` / `--chown=...` 这类选项
        parts = [p for p in parts if not p.startswith("--")]
        if len(parts) < 2:
            continue
        sources.update(parts[:-1])
    return {src.removeprefix("./").rstrip("/") for src in sources}
