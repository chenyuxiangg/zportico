/** 统一 diff 的逐行解析：界面（工具卡 / Diff 视图）共用。 */

export type DiffLineKind = 'add' | 'del' | 'hunk' | 'ctx' | 'meta'

export interface DiffLine {
  kind: DiffLineKind
  text: string
  /** 旧文件行号（新增行没有）。 */
  oldLine: number | null
  /** 新文件行号（删除行没有）。 */
  newLine: number | null
}

const HUNK_RE = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/

/**
 * 把 `git diff` / `difflib.unified_diff` 的输出切成带行号的行。
 *
 * 文件头（`---` / `+++`）、hunk 头与 `\ No newline` 都作为 meta/hunk 行保留；
 * 正文按 `+` / `-` / 空格前缀归类，行号从 hunk 头给出的起点开始递增。
 */
export function parseDiff(diff: string): DiffLine[] {
  if (!diff) return []
  const lines: DiffLine[] = []
  let oldLine = 1
  let newLine = 1
  for (const raw of diff.split('\n')) {
    const hunk = HUNK_RE.exec(raw)
    if (hunk) {
      oldLine = Number(hunk[1])
      newLine = Number(hunk[2])
      lines.push({ kind: 'hunk', text: raw, oldLine: null, newLine: null })
      continue
    }
    if (
      raw.startsWith('---') ||
      raw.startsWith('+++') ||
      raw.startsWith('\\ No newline') ||
      raw.startsWith('diff --git') ||
      raw.startsWith('index ')
    ) {
      lines.push({ kind: 'meta', text: raw, oldLine: null, newLine: null })
      continue
    }
    if (raw.startsWith('+')) {
      lines.push({ kind: 'add', text: raw.slice(1), oldLine: null, newLine })
      newLine += 1
      continue
    }
    if (raw.startsWith('-')) {
      lines.push({ kind: 'del', text: raw.slice(1), oldLine, newLine: null })
      oldLine += 1
      continue
    }
    // 上下文行（统一 diff 以空格开头；有些实现直接给空行）
    const text = raw.startsWith(' ') ? raw.slice(1) : raw
    lines.push({ kind: 'ctx', text, oldLine, newLine })
    oldLine += 1
    newLine += 1
  }
  return lines
}
