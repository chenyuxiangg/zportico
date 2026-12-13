import { useEffect, useMemo } from 'react'
import { X } from 'lucide-react'

import { parseDiff } from '../../lib/diff'

interface DiffViewProps {
  open: boolean
  /** 对话框标题（一般是文件名）。 */
  title: string
  path?: string
  /** 基线标签：commit SHA 会缩短成 8 位展示。 */
  base?: string
  diff: string
  added?: number
  removed?: number
  untracked?: boolean
  truncated?: boolean
  loading?: boolean
  error?: string | null
  onClose: () => void
}

function shortBase(base: string): string {
  return /^[0-9a-f]{12,40}$/i.test(base) ? base.slice(0, 8) : base
}

/** 统一的 Diff 视图：工具卡、文件树与 Worktree 变更列表共用。 */
export function DiffView({
  open,
  title,
  path,
  base,
  diff,
  added,
  removed,
  untracked,
  truncated,
  loading,
  error,
  onClose,
}: DiffViewProps) {
  const lines = useMemo(() => parseDiff(diff), [diff])

  useEffect(() => {
    if (!open) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open) return null

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-3 md:p-6">
      <button
        type="button"
        aria-label="关闭 Diff 视图"
        onClick={onClose}
        className="absolute inset-0 bg-black/40 backdrop-blur-[1px]"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`${title} diff`}
        className="relative flex max-h-[84vh] w-full max-w-5xl flex-col overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface shadow-pop"
      >
        <header className="flex items-center gap-3 border-b border-line px-4 py-2.5">
          <div className="min-w-0 flex-1">
            <p className="truncate text-13 font-medium text-ink">{title}</p>
            <p className="truncate font-mono text-[11px] text-ink-3">
              {path ?? title}
              {base ? ` · 基线 ${shortBase(base)}` : ''}
              {untracked ? ' · 新文件' : ''}
            </p>
          </div>
          <span className="tnum shrink-0 text-[11.5px] text-ok">+{added ?? 0}</span>
          <span className="tnum shrink-0 text-[11.5px] text-bad">−{removed ?? 0}</span>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-[6px] text-ink-3 hover:bg-surface-2 hover:text-ink"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>

        <div className="ade-diff min-h-0 flex-1 overflow-auto py-1.5">
          {loading ? (
            <p className="px-4 py-3 text-13 text-ink-3">正在读取 diff…</p>
          ) : error ? (
            <p className="px-4 py-3 text-13 text-bad">{error}</p>
          ) : lines.length === 0 ? (
            <p className="px-4 py-3 text-13 text-ink-3">这个文件没有改动。</p>
          ) : (
            lines.map((line, index) => (
              <div key={index} className={`ade-diff-row ${line.kind}`}>
                <span className="ln tnum" aria-hidden="true">
                  {line.oldLine ?? ''}
                </span>
                <span className="ln tnum" aria-hidden="true">
                  {line.newLine ?? ''}
                </span>
                <span className="code">{line.text || ' '}</span>
              </div>
            ))
          )}
        </div>

        {truncated ? (
          <p className="border-t border-line px-4 py-1.5 text-[11px] text-warn">
            diff 超过上限，只显示前一段。
          </p>
        ) : null}
      </div>
    </div>
  )
}
