#!/usr/bin/env bash
# 构建发布产物：wheel + 插件源码 + 前端静态产物，打成一个 tarball。
#
# 产物布局（部署脚本按这个布局解）：
#   portico-release-<版本>.tar.gz
#   ├── VERSION            # 版本号，部署端据此核对
#   ├── portico-<版本>-py3-none-any.whl
#   ├── plugins/           # 插件源码（内核按 root/plugins 路径加载）
#   └── dist/              # 前端静态产物
#
# 默认在 CI 的 dev 镜像里跑（/app 是源码，镜像里已有 web/dist）；
# 也可传 --source-dir / --wheel 在别处跑（测试就是这么用的）。
set -euo pipefail

VERSION=""
OUT=""
SRC="/app"
WHEEL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --version) VERSION="${2:-}"; shift 2 ;;
    --output-dir) OUT="${2:-}"; shift 2 ;;
    --source-dir) SRC="${2:-}"; shift 2 ;;
    --wheel) WHEEL="${2:-}"; shift 2 ;;
    *) echo "未知参数：$1" >&2; exit 2 ;;
  esac
done

[ -n "$VERSION" ] || { echo "缺少 --version" >&2; exit 2; }
[ -n "$OUT" ] || { echo "缺少 --output-dir" >&2; exit 2; }
[ -d "$SRC" ] || { echo "源码目录不存在：$SRC" >&2; exit 2; }
# 前端产物由 CI 的 dev 镜像在 web 构建阶段产出；缺了就早失败，别打出半成品包。
[ -d "$SRC/web/dist" ] || {
  echo "缺少前端产物：$SRC/web/dist（CI 里由 dev 镜像的 web 构建阶段产出）" >&2
  exit 2
}

mkdir -p "$OUT"
cd "$SRC"

echo "== 1) wheel =="
rm -f "$OUT"/portico-*.whl "$OUT"/portico-release-*.tar.gz
if [ -n "$WHEEL" ]; then
  cp "$WHEEL" "$OUT/"
else
  # 优先用镜像里已装好的构建后端（--no-build-isolation，不联网）；
  # 没有后端时退回构建隔离，让 pip 按配置的 index 拉后端。
  if ! python -m pip wheel --no-deps --no-build-isolation -w "$OUT" "$SRC"; then
    echo "构建后端不可用，改用构建隔离重试"
    python -m pip wheel --no-deps -w "$OUT" "$SRC"
  fi
fi

echo "== 2) 收集插件源码与前端产物 =="
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
cp -a "$SRC/plugins" "$STAGE/plugins"
cp -a "$SRC/web/dist" "$STAGE/dist"
# 发布包里不该有 __pycache__ 与 macOS 的 AppleDouble 影子文件：
# 前者会让插件加载到过期字节码，后者按 UTF-8 读会直接抛解码错误。
find "$STAGE" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "$STAGE" -name '._*' -delete
printf '%s\n' "$VERSION" > "$STAGE/VERSION"
cp "$OUT"/portico-*.whl "$STAGE/"

echo "== 3) 打包 =="
# 逐项归档（不归档 "."，否则成员名带 "./" 前缀）；COPYFILE_DISABLE=1 与
# --no-xattrs 用来挡掉 macOS 的 bsdtar 自造 AppleDouble 成员（`._xxx`）。
# 那些成员在 Linux 上解出来是垃圾文件，被当 SQL/配置读会抛解码错误。
(cd "$STAGE" && COPYFILE_DISABLE=1 tar --no-xattrs --exclude='._*' \
  -czf "$OUT/portico-release-$VERSION.tar.gz" VERSION plugins dist portico-*.whl)
ls -l "$OUT"
echo "产物：$OUT/portico-release-$VERSION.tar.gz"
