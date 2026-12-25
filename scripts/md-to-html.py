#!/usr/bin/env python3
"""把 docs/*.md 方案文档转成与 docs/turn-navigation-plan.html 同风格的单文件 HTML。

只覆盖这类文档实际用到的 Markdown 子集：标题、表格、代码围栏、嵌套列表、引用块、
粗体 / 行内代码 / 链接。样式 token 直接复用 turn-navigation-plan.html，保证几份文档观感一致。

不带参数时沿用最早的默认值（docs/session-sync-plan.md → .html）；换文档时用
`--src/--out/--title/--lede/--chip/--date/--status` 覆盖：

    python3 scripts/md-to-html.py --src docs/usage-cost-plan.md --out docs/usage-cost-plan.html \\
        --title "用量费用计算方案" --lede "……" --chip "方案稿" --date 2026-12-23 --status "状态：待拍板"
"""

from __future__ import annotations

import argparse
import html
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "docs/session-sync-plan.md"
REF = ROOT / "docs/turn-navigation-plan.html"
OUT = ROOT / "docs/session-sync-plan.html"

TITLE = "会话消息实时多端同步方案（iOS ↔ 桌面端）"
LEDE = (
    "同一会话在手机（iOS）与电脑（浏览器）之间实时同步：一端在生成，另一端能看到同样的增量与工具进度；"
    "切换设备、断线、后台挂起之后都能接着看，不漏、不乱、不重复。"
)
CHIPS = [
    ("accent", "方案 v1"),
    ("", "2026-12-14"),
    ("", "状态：待评审，未实现"),
    ("", "参照 docs/turn-navigation-plan.md、docs/auth.md"),
]
DATE = "2026-12-14"
STATUS = "状态：待评审，未实现"
NOTE = "文中「现状」一节的每条结论都按当前代码核对，行号为核对时的实际位置。"

# 从同目录的既有文档里取 <style>，保证设计 token 与观感完全一致。
# 参考文件被挪走时退回内置的一份最小样式，不让转换直接失败。
FALLBACK_STYLE = """
  :root { --bg:#f5f6f7; --surface:#fff; --surface-2:#fafbfc; --line:rgb(0 0 0 / .07);
    --line-strong:#dfe2e6; --ink:#1a1b1e; --ink-2:#5b6168; --ink-3:#71767f;
    --accent:#4176e6; --accent-soft:#eef4ff; --warn:#a05c00; --warn-soft:#fdf3dd;
    --radius-card:12px; --radius-control:8px;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  body { margin:0; background:var(--bg); color:var(--ink); font-size:14px; line-height:1.6;
    font-family: system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif; }
  .page { max-width:960px; margin:0 auto; padding:40px 24px 80px; }
  h1 { font-size:27px; margin:0 0 12px; }
  code { font-family:var(--mono); background:var(--surface-2); border:1px solid var(--line);
    border-radius:4px; padding:.05em .32em; overflow-wrap:anywhere; }
  pre { padding:14px 16px; background:var(--surface-2); border:1px solid var(--line);
    border-radius:var(--radius-card); overflow-x:auto; font-family:var(--mono); }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  thead th { text-align:left; padding:10px 14px; background:var(--surface-2); }
  tbody td { padding:10px 14px; border-top:1px solid var(--line); vertical-align:top; }
  .table-wrap { overflow-x:auto; border:1px solid var(--line); border-radius:var(--radius-card); }
  .callout { display:flex; gap:10px; border:1px solid var(--line); border-left:3px solid var(--ink-3);
    border-radius:var(--radius-control); background:var(--surface); padding:12px 16px; margin:16px 0; }
  .callout.accent { border-left-color:var(--accent); background:var(--accent-soft); }
  .callout.warn { border-left-color:var(--warn); background:var(--warn-soft); }
"""


def load_style() -> str:
    match = (
        re.search(r"<style>(.*?)</style>", REF.read_text(encoding="utf-8"), re.S)
        if REF.exists()
        else None
    )
    return match.group(1) if match else FALLBACK_STYLE


STYLE = load_style()


# ---------------------------------------------------------------- 行内格式


def inline(text: str) -> str:
    """先转义，再套行内标记：`code` → **bold** → [text](url)。"""
    out = html.escape(text, quote=False)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    # 非贪婪：粗体里允许出现 `*`（如 **...`zhipuai/*`**），贪婪/排除式会漏掉这类行
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        r'<a href="\2" target="_blank" rel="noreferrer">\1</a>',
        out,
    )
    return out


def plain(text: str) -> str:
    """去掉行内标记，用于目录 / 标题属性。"""
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    return re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)


# ---------------------------------------------------------------- 块级解析


class Converter:
    def __init__(self, md: str) -> None:
        lines = md.splitlines()
        # 跳过 H1 与两行 front-matter（由页头固定输出）
        start = 0
        for index, line in enumerate(lines):
            if line.startswith("## "):
                start = index
                break
        self.lines = lines[start:]
        self.toc: list[tuple[str, str]] = []

    # -- 主循环 ---------------------------------------------------

    def run(self) -> str:
        out: list[str] = []
        section_open = False
        i = 0
        n = len(self.lines)
        while i < n:
            line = self.lines[i]
            stripped = line.strip()

            if not stripped:
                i += 1
                continue

            if stripped.startswith("```"):
                if section_open:
                    pass
                lang = stripped[3:].strip()
                i += 1
                body: list[str] = []
                while i < n and not self.lines[i].strip().startswith("```"):
                    body.append(self.lines[i])
                    i += 1
                i += 1
                out.append(self.code(body, lang))
                continue

            if stripped.startswith("## ") and not stripped.startswith("### "):
                if section_open:
                    out.append("  </section>\n")
                heading = stripped[3:].strip()
                anchor, text = self.split_number(heading)
                self.toc.append((anchor, text))
                out.append(
                    f"\n  <!-- ================= {plain(text).split(' ')[0]} ================= -->"
                )
                out.append(f'  <section id="{anchor}">')
                out.append(
                    f'    <h2 class="sec"><span class="n">{plain(text).split(" ")[0]}</span>'
                    f"{inline(self.strip_number(text))}</h2>\n"
                )
                section_open = True
                i += 1
                continue

            if stripped.startswith("#### "):
                # 四级标题（`#### 10.3.1 四层职责`）：方案文档里细分成小节时用，
                # 编号样式与 h3 一致但小一号，避免整段退化成「#### xxx」的段落。
                heading = stripped[5:].strip()
                match = re.match(r"^(\d+\.\d+\.\d+)\s+(.*)$", heading)
                if match:
                    out.append(
                        f'    <h4><span class="n3">{match.group(1)}</span>'
                        f"{inline(match.group(2))}</h4>"
                    )
                else:
                    out.append(f"    <h4>{inline(heading)}</h4>")
                i += 1
                continue

            if stripped.startswith("### "):
                heading = stripped[4:].strip()
                match = re.match(r"^(\d+\.\d+)\s+(.*)$", heading)
                if match:
                    out.append(
                        f'    <h3><span class="n3">{match.group(1)}</span>{inline(match.group(2))}</h3>'
                    )
                else:
                    out.append(f"    <h3>{inline(heading)}</h3>")
                i += 1
                continue

            if stripped.startswith("|"):
                block: list[str] = []
                while i < n and self.lines[i].strip().startswith("|"):
                    block.append(self.lines[i].strip())
                    i += 1
                out.append(self.table(block))
                continue

            if re.match(r"^> ", stripped):
                block = []
                while i < n and re.match(r"^> ", self.lines[i].strip()):
                    block.append(self.lines[i].strip()[2:].strip())
                    i += 1
                out.append(self.quote(block))
                continue

            if re.match(r"^(\s*)([-*]|\d+\.)\s+", line):
                block = []
                while i < n:
                    cur = self.lines[i]
                    if not cur.strip():
                        # 列表内的空行：后面紧跟列表项才继续
                        j = i + 1
                        while j < n and not self.lines[j].strip():
                            j += 1
                        if j < n and re.match(r"^(\s*)([-*]|\d+\.)\s+", self.lines[j]):
                            i = j
                            continue
                        break
                    if (
                        re.match(r"^(\s*)([-*]|\d+\.)\s+", cur)
                        or cur.startswith("  ")
                        or cur.startswith("\t")
                    ):
                        block.append(cur)
                        i += 1
                        continue
                    break
                out.append(self.listing(block))
                continue

            # 普通段落：直到空行 / 块级标记
            para: list[str] = []
            while i < n:
                cur = self.lines[i]
                st = cur.strip()
                if not st:
                    break
                if st.startswith(("```", "|", "> ", "## ", "### ")):
                    break
                if re.match(r"^(\s*)([-*]|\d+\.)\s+", cur):
                    break
                para.append(st)
                i += 1
            out.append(self.paragraph(" ".join(para)))

        if section_open:
            out.append("  </section>\n")
        return "\n".join(out)

    # -- 片段生成 -------------------------------------------------

    @staticmethod
    def split_number(heading: str) -> tuple[str, str]:
        match = re.match(r"^(\d+)\.\s+(.*)$", heading)
        if match:
            return f"s{match.group(1)}", f"{match.group(1)} {match.group(2)}"
        return "s" + re.sub(r"\W+", "-", plain(heading))[:24], heading

    @staticmethod
    def strip_number(text: str) -> str:
        return re.sub(r"^\d+[.\s]\s*", "", text)

    def paragraph(self, text: str) -> str:
        warn = text.startswith("⚠") or text.startswith("**⚠")
        if re.fullmatch(r"\*\*[^*]+\*\*", text):
            return f'    <p class="label">{inline(text)}</p>'
        if warn:
            text = re.sub(r"^\*\*⚠️?\s*(.+?)\*\*\s*", r"**\1** ", text)
            text = re.sub(r"^⚠️?\s*", "", text)
            return f'    <div class="callout warn"><span class="mark">⚠</span><div>{inline(text)}</div></div>'
        return f"    <p>{inline(text)}</p>"

    def quote(self, block: list[str]) -> str:
        joined = " ".join(block)
        accent = " accent" if joined.startswith("取舍") or joined.startswith("如果将来") else ""
        return (
            f'    <div class="callout{accent}"><span class="mark">›</span>'
            f"<div>{inline(joined)}</div></div>"
        )

    def code(self, body: list[str], lang: str) -> str:
        text = html.escape("\n".join(body), quote=False)
        cls = f' class="lang-{lang}"' if lang else ""
        return f"    <pre><code{cls}>{text}</code></pre>"

    def table(self, block: list[str]) -> str:
        cells = [[c.strip() for c in row.strip("|").split("|")] for row in block]
        head, rest = cells[0], cells[2:]
        out = ['    <div class="table-wrap">', "      <table>", "        <thead>"]
        cells_html = "".join(f"<th>{inline(c)}</th>" for c in head)
        out.append(f"          <tr>{cells_html}</tr>")
        out += ["        </thead>", "        <tbody>"]
        for row in rest:
            cells_html = "".join(f"<td>{inline(c)}</td>" for c in row)
            out.append(f"          <tr>{cells_html}</tr>")
        out += ["        </tbody>", "      </table>", "    </div>"]
        return "\n".join(out)

    def listing(self, block: list[str]) -> str:
        items: list[dict] = []
        for raw in block:
            match = re.match(r"^(\s*)([-*]|\d+\.)\s+(.*)$", raw)
            if match:
                indent = len(match.group(1))
                items.append(
                    {
                        "indent": indent,
                        "ordered": match.group(2) not in ("-", "*"),
                        "text": match.group(3).strip(),
                        "children": [],
                    }
                )
            elif items:
                items[-1]["text"] += " " + raw.strip()
        return self.render_list(self.build_tree(items), indent=4)

    def build_tree(self, items: list[dict]) -> list[dict]:
        roots: list[dict] = []
        stack: list[dict] = []
        for item in items:
            while stack and stack[-1]["indent"] >= item["indent"]:
                stack.pop()
            if stack:
                stack[-1]["children"].append(item)
            else:
                roots.append(item)
            stack.append(item)
        return roots

    def render_list(self, nodes: list[dict], indent: int, level: int = 0) -> str:
        pad = " " * indent
        out: list[str] = []
        i = 0
        while i < len(nodes):
            ordered = nodes[i]["ordered"]
            group = []
            while i < len(nodes) and nodes[i]["ordered"] == ordered:
                group.append(nodes[i])
                i += 1
            tag = "ol" if ordered else "ul"
            out.append(f'{pad}<{tag} class="plain">')
            for node in group:
                text = inline(node["text"])
                if node["children"]:
                    out.append(f"{pad}  <li>{text}")
                    out.append(self.render_list(node["children"], indent + 4, level + 1))
                    out.append(f"{pad}  </li>")
                else:
                    out.append(f"{pad}  <li>{text}</li>")
            out.append(f"{pad}</{tag}>")
        return "\n".join(out)


# ---------------------------------------------------------------- 组装


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="把 docs/*.md 方案文档转成单文件 HTML")
    parser.add_argument("--src", default=None, help="源 Markdown（相对仓库根或绝对路径）")
    parser.add_argument("--out", default=None, help="输出 HTML；缺省与源同名 .html")
    parser.add_argument("--title", default=None, help="页面标题（H1）")
    parser.add_argument("--lede", default=None, help="页头导语")
    parser.add_argument("--chip", action="append", default=None, help="页头标签，可重复；第一个带 accent 样式")
    parser.add_argument("--date", default=None, help="页脚日期")
    parser.add_argument("--status", default=None, help="页脚状态文案")
    parser.add_argument("--note", default=None, help="页头小字注（缺省用内置文案；传空串则不显示）")
    return parser.parse_args(argv)


def apply_args(args: argparse.Namespace) -> None:
    global SRC, OUT, TITLE, LEDE, CHIPS, DATE, STATUS, NOTE
    if args.src:
        SRC = Path(args.src) if Path(args.src).is_absolute() else ROOT / args.src
    if args.out:
        OUT = Path(args.out) if Path(args.out).is_absolute() else ROOT / args.out
    else:
        OUT = SRC.with_suffix(".html")
    if args.title:
        TITLE = args.title
    if args.lede:
        LEDE = args.lede
    if args.chip:
        CHIPS = [("accent" if index == 0 else "", text) for index, text in enumerate(args.chip)]
    if args.date:
        DATE = args.date
    if args.status:
        STATUS = args.status
    if args.note is not None:
        NOTE = args.note


def main(argv: list[str] | None = None) -> None:
    apply_args(parse_args(argv))
    conv = Converter(SRC.read_text(encoding="utf-8"))
    body = conv.run()

    toc_items = "\n".join(
        f'        <li><a href="#{anchor}"><span class="n">{plain(title).split(" ")[0]}</span>'
        f"{inline(Converter.strip_number(title))}</a></li>"
        for anchor, title in conv.toc
    )
    chips = "\n".join(
        f'      <span class="chip{" " + kind if kind else ""}">{html.escape(text, quote=False)}</span>'
        for kind, text in CHIPS
    )
    note = f'    <p class="note">{html.escape(NOTE, quote=False)}</p>\n' if NOTE else ""
    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>{TITLE} · ZPortico</title>
<style>{STYLE}
  /* ===== 本文档新增：三级标题编号 / 标签段 / 语言标记 ===== */
  h3 {{
    font-size: 15px;
    font-weight: 600;
    margin: 28px 0 10px;
  }}

  h4 {{
    font-size: 13.5px;
    font-weight: 600;
    margin: 20px 0 8px;
    color: var(--ink-2);
  }}

  h3 .n3 {{
    font-variant-numeric: tabular-nums;
    color: var(--ink-3);
    font-weight: 600;
    margin-right: 8px;
  }}
  p.label {{
    font-size: 13px;
    color: var(--ink-3);
    letter-spacing: 0.02em;
    margin: 20px 0 6px;
  }}
  p.label strong {{ color: var(--ink-2); font-weight: 600; }}
  p.note {{
    font-size: 12px;
    color: var(--ink-3);
    margin: 14px 0 0;
  }}
  .callout > div {{ min-width: 0; }}
</style>
</head>
<body>
<div class="page">

  <header class="doc-head">
    <div class="eyebrow"><span class="dot"></span>ZPortico · 技术方案</div>
    <h1>{TITLE}</h1>
    <p class="lede">
      {LEDE}
    </p>
    <div class="meta">
{chips}
    </div>
{note}  </header>

  <nav class="toc" aria-label="目录">
    <h2>目录</h2>
    <ol>
{toc_items}
    </ol>
  </nav>
{body}

  <footer>
    <span>{TITLE} · v1</span>
    <span>{DATE}</span>
    <span>{STATUS}</span>
    <span>由 <code>{SRC.relative_to(ROOT)}</code> 生成，单文件自包含：无外链样式、无脚本，可离线打开 / 直接打印</span>
  </footer>

</div>
</body>
</html>
"""
    OUT.write_text(doc, encoding="utf-8")
    print(
        f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size} bytes, {len(doc.splitlines())} lines)"
    )


if __name__ == "__main__":
    main()
