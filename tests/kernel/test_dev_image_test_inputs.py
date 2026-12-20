"""dev 镜像必须带上「测试要读的每一个仓库文件」。

CI 在 `--target dev` 里跑 pytest，而 dev 阶段的 COPY 清单是刻意收窄的：只复制运行时
与测试需要的路径。仓库根上任何被测试读到的文件一旦没进这份清单，pytest 就以
FileNotFoundError 失败 —— 本地全绿、只有 CI 红，定位一轮要等十几分钟 CI
（v0.1.81 漏了 release-image.yml、v0.1.103 漏了 docker-compose.yml，各挂过一次）。

本文件把这条不变量变成可复算的判据：扫出全部测试文件里「以仓库根为基准」的
字面量路径读，逐条核对 dev 镜像（连同它继承的 toolchain 层）的 COPY 清单是否覆盖；
缺一个就在这里先红，而不是等 tag 推上去后 CI 跑十几分钟才发现。
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "Dockerfile"
TESTS_DIR = ROOT / "tests"

DEV_STAGE = "dev"

# `Path(__file__).resolve().parents[N]` 后面接的一串字面量路径
_PARENTS_CHAIN = re.compile(r'parents\[(\d+)\]\s*((?:\s*/\s*"[^"]+")+)')
# `NAME = Path(__file__).resolve().parents[N]` —— 行尾即止，后面再接路径的就不是仓库根
_PARENTS_ASSIGN = re.compile(
    r'^\s*([A-Z][A-Z0-9_]*)\s*=\s*Path\(__file__\)\.resolve\(\)\.parents\[(\d+)\]\s*$',
    re.MULTILINE,
)
# 命名基准变量后面接的一串字面量路径
_NAMED_CHAIN = re.compile(r'\b([A-Z][A-Z0-9_]*)\s*((?:\s*/\s*"[^"]+")+)')
# 字面量路径段
_SEGMENT = re.compile(r'"([^"]+)"')
# Dockerfile 的 FROM
_FROM = re.compile(r'^FROM\s+(\S+)(?:\s+AS\s+(\S+))?$', re.IGNORECASE)


def _chain_to_path(chain: str) -> str:
    return "/".join(_SEGMENT.findall(chain))


def _repo_root_bases(text: str, py: Path) -> set[str]:
    """这个文件里哪些命名变量直接指向仓库根。

    只有直接指向仓库根的变量，其后接的字面量才是「仓库相对路径」；
    `PLUGIN_DIR = parents[3] / "plugins" / "x"` 这种指向子目录的，
    以及再往后接一层路径的，都不算仓库根基准。
    """
    bases: set[str] = set()
    for name, depth in _PARENTS_ASSIGN.findall(text):
        try:
            base = py.resolve().parents[int(depth)]
        except IndexError:
            continue
        if base == ROOT:
            bases.add(name)
    return bases


def _repo_relative_reads() -> dict[str, list[str]]:
    """扫出测试文件里以仓库根为基准的字面量路径读。"""
    found: dict[str, list[str]] = {}
    for py in sorted(TESTS_DIR.rglob("*.py")):
        try:
            text = py.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        bases = _repo_root_bases(text, py)
        paths: set[str] = set()
        for depth, chain in _PARENTS_CHAIN.findall(text):
            try:
                base = py.resolve().parents[int(depth)]
            except IndexError:
                continue
            if base == ROOT:
                paths.add(_chain_to_path(chain))
        for name, chain in _NAMED_CHAIN.findall(text):
            if name in bases:
                paths.add(_chain_to_path(chain))
        if paths:
            found[str(py.relative_to(ROOT))] = sorted(paths)
    return found


def _parse_stages(text: str) -> dict[str, tuple[str | None, list[str]]]:
    """阶段别名 -> (base, 该阶段的指令行)。"""
    stages: dict[str, tuple[str | None, list[str]]] = {}
    current: str | None = None
    base: str | None = None
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        m = _FROM.match(line)
        if m:
            if current is not None:
                stages[current] = (base, lines)
            base = m.group(1)
            current = m.group(2) or f"__stage_{len(stages)}"
            lines = []
            continue
        if current is not None:
            lines.append(line)
    if current is not None:
        stages[current] = (base, lines)
    return stages


def _dev_stage_copy_lines(text: str) -> list[str]:
    """dev 镜像实际继承到的阶段链（dev ← toolchain）上的 COPY 指令。"""
    stages = _parse_stages(text)
    chain: list[str] = []
    name: str | None = DEV_STAGE
    seen: set[str] = set()
    while name and name in stages and name not in seen:
        seen.add(name)
        base, lines = stages[name]
        chain.extend(lines)
        name = base if base in stages else None
    return chain


def _repo_relative(path: str) -> str | None:
    """把镜像内的路径换算成仓库相对路径；不在仓库范围内的返回 None。"""
    p = path.removeprefix("./")
    if p.startswith("/app/"):
        p = p[len("/app/"):]
    elif p.startswith("/"):
        return None
    p = p.rstrip("/")
    return p or None


def _coverage(text: str) -> tuple[set[str], set[str]]:
    """返回 (前缀覆盖集合, 精确覆盖集合)。

    `COPY src ./src` 覆盖 src/ 下的全部；`COPY --from=web /build/web/dist ./web/dist`
    里的源不在仓库里，只能按落点算精确覆盖。
    """
    prefixes: set[str] = set()
    exact: set[str] = set()
    for line in _dev_stage_copy_lines(text):
        line = line.strip()
        if not line.upper().startswith("COPY "):
            continue
        parts = shlex.split(line)[1:]
        # 去掉 `--from=...` / `--chown=...` 这类选项
        parts = [p for p in parts if not p.startswith("--")]
        if len(parts) < 2:
            continue
        *sources, dest = parts
        for src in sources:
            rel = _repo_relative(src)
            if rel:
                prefixes.add(rel)
        rel_dest = _repo_relative(dest)
        if rel_dest and not dest.endswith("/"):
            exact.add(rel_dest)
    return prefixes, exact


def _covered(path: str, prefixes: set[str], exact: set[str]) -> bool:
    """COPY 了目录就等于带上了目录下的东西。"""
    if path in exact or path in prefixes:
        return True
    return any(path.startswith(src + "/") for src in prefixes)


def test_dev_image_covers_every_repo_file_the_tests_read():
    """测试读到的仓库文件，dev 镜像必须都带上，否则 CI 里 pytest 会 FileNotFoundError。"""
    reads = _repo_relative_reads()
    prefixes, exact = _coverage(DOCKERFILE.read_text(encoding="utf-8"))
    missing = [
        f"{file} -> {path}"
        for file, paths in sorted(reads.items())
        for path in paths
        if not _covered(path, prefixes, exact)
    ]
    assert not missing, "dev 镜像的 COPY 清单缺少测试要读的仓库文件：\n" + "\n".join(missing)


def test_the_scan_itself_finds_repo_reads():
    """守卫不能空转：扫不出东西等于没有判据，所以这里钉住几条已知的真实读。"""
    reads = _repo_relative_reads()
    assert len(reads) >= 8, f"扫到的测试文件太少，扫描规则可能失效：{sorted(reads)}"
    flat = {path for paths in reads.values() for path in paths}
    for known in (
        "docker-compose.yml",
        "src/portico/version.py",
        ".github/workflows/release-image.yml",
        "scripts/bump-version.py",
        "deploy/portico.container.yaml",
        "plugins/api_v1",
    ):
        assert known in flat, f"扫描没认出这条已知的仓库读：{known}"


def test_known_repo_reads_are_in_the_dev_image():
    """把上面几条已知的读，单独对着 COPY 清单核一遍。"""
    prefixes, exact = _coverage(DOCKERFILE.read_text(encoding="utf-8"))
    for known in (
        "docker-compose.yml",
        "src/portico/version.py",
        ".github/workflows/release-image.yml",
        "scripts/bump-version.py",
        "deploy/portico.container.yaml",
        "pyproject.toml",
        "tests",
        "Dockerfile",
        "web/dist",
    ):
        assert _covered(known, prefixes, exact), f"dev 镜像没带上 {known}"
