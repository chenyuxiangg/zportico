#!/usr/bin/env python3
"""改版本号：只改 `src/portico/version.py` 一处。

    python3 scripts/bump-version.py            # 0.1.81 → 0.1.82（patch +1）
    python3 scripts/bump-version.py 0.2.0      # 指定版本
    python3 scripts/bump-version.py --check    # 只校验各处引用是否一致

版本号在仓库里只有一份字面量（`src/portico/version.py`），`pyproject.toml`、
`web/vite.config.ts`、Dockerfile 全都从它派生，所以这里不需要同步任何别处。
CI 会校验 Git tag 与该文件一致，tag 打错会直接失败。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = ROOT / "src" / "portico" / "version.py"
PATTERN = re.compile(r'^__version__[ \t]*=[ \t]*["\']([^"\']+)["\'][ \t]*$', re.MULTILINE)
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def read_version() -> str:
    match = PATTERN.search(VERSION_FILE.read_text(encoding="utf-8"))
    if not match:
        raise SystemExit(f"无法从 {VERSION_FILE} 读取 __version__")
    return match.group(1)


def bump(version: str, part: str) -> str:
    match = SEMVER.match(version)
    if not match:
        raise SystemExit(f"版本号不是 x.y.z：{version}")
    major, minor, patch = (int(group) for group in match.groups())
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def check() -> int:
    """校验「版本号只有一处」没被后来的改动破坏。"""
    version = read_version()
    problems: list[str] = []

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    if 'dynamic = ["version"]' not in pyproject:
        problems.append("pyproject.toml 应声明 dynamic = [\"version\"]")
    if re.search(r'^version\s*=\s*"', pyproject, re.MULTILINE):
        problems.append("pyproject.toml 里仍有写死的 version")

    package_json = (ROOT / "web" / "package.json").read_text(encoding="utf-8")
    if '"version"' in package_json:
        problems.append("web/package.json 里仍有 version（前端版本应来自 src/portico/version.py）")

    for name in ("Dockerfile",):
        text = (ROOT / name).read_text(encoding="utf-8")
        if "APP_VERSION" in text:
            problems.append(f"{name} 仍引用 APP_VERSION（版本应由源码决定）")

    workflow = ROOT / ".github" / "workflows" / "release-image.yml"
    if workflow.exists():
        text = workflow.read_text(encoding="utf-8")
        if "APP_VERSION=" in text:
            problems.append("release-image.yml 仍传 APP_VERSION 构建参数")
        if "src/portico/version.py" not in text:
            problems.append("release-image.yml 应校验 tag 与 src/portico/version.py 一致")

    if problems:
        for problem in problems:
            print(f"✗ {problem}", file=sys.stderr)
        return 1

    print(f"✓ 版本号唯一来源 {VERSION_FILE.relative_to(ROOT)} = {version}")
    print("✓ pyproject.toml / web/package.json / Dockerfile / CI 均引用该文件")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="改版本号（只改 src/portico/version.py 一处）")
    parser.add_argument("version", nargs="?", help="目标版本，如 0.2.0；不给则 patch +1")
    parser.add_argument(
        "--part",
        choices=("major", "minor", "patch"),
        default="patch",
        help="不给版本号时递增哪一位（默认 patch）",
    )
    parser.add_argument("--check", action="store_true", help="只校验，不改文件")
    args = parser.parse_args(argv)

    if args.check:
        return check()

    current = read_version()
    target = args.version or bump(current, args.part)
    if not SEMVER.match(target):
        raise SystemExit(f"版本号必须是 x.y.z：{target}")
    if target == current:
        print(f"版本已经是 {current}，无需修改")
        return 0

    text = VERSION_FILE.read_text(encoding="utf-8")
    VERSION_FILE.write_text(PATTERN.sub(f'__version__ = "{target}"', text, count=1), encoding="utf-8")
    print(f"{current} → {target}（只改了 {VERSION_FILE.relative_to(ROOT)}）")
    print(f"接下来：git commit → ship（tag v{target}）")
    return check()


if __name__ == "__main__":
    raise SystemExit(main())
