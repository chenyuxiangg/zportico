import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Check, Copy, Download, WrapText, X } from 'lucide-react'

import { api } from '../../api/client'
import { fileBadge } from '../../lib/fileKinds'
import { formatBytes } from '../../lib/format'

interface FileViewerProps {
  open: boolean
  sessionId: string | null
  path: string
  onClose: () => void
}

/** 行号区域上限：再长就只渲染前一段，避免一次挂上万个节点。 */
const MAX_RENDER_LINES = 3000

function splitLines(content: string): string[] {
  if (!content) return []
  const lines = content.split('\n')
  // 末尾换行不额外算一行
  if (lines.length > 1 && lines[lines.length - 1] === '') lines.pop()
  return lines
}

/**
 * 文件内容查看器：带行号、折行开关、复制与下载。
 *
 * 与 HTML 渲染共用同一个文件接口与查询键（['file', sessionId, path]），
 * 从哪个入口打开都命中同一份缓存；正文里不渲染任何标记，纯文本展示。
 */
export function FileViewer({ open, sessionId, path, onClose }: FileViewerProps) {
  const [wrap, setWrap] = useState(true)
  const [copied, setCopied] = useState(false)
  const dialogRef = useRef<HTMLDivElement>(null)
  const closeRef = useRef(onClose)
  closeRef.current = onClose
  const fileQuery = useQuery({
    queryKey: ['file', sessionId, path],
    queryFn: () => api.readFile(sessionId ?? '', path),
    enabled: open && Boolean(sessionId) && Boolean(path),
    retry: false,
  })

  useEffect(() => {
    if (open) setCopied(false)
  }, [open, path])

  useEffect(() => {
    if (!open) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') closeRef.current()
    }
    window.addEventListener('keydown', onKey)
    // 打开即把焦点放进对话框，Esc / Tab 不用先点一下
    dialogRef.current?.focus()
    return () => window.removeEventListener('keydown', onKey)
  }, [open])

  const content = fileQuery.data?.content ?? ''
  const lines = useMemo(() => splitLines(content), [content])
  const shown = lines.length > MAX_RENDER_LINES ? lines.slice(0, MAX_RENDER_LINES) : lines
  const trimmed = lines.length > MAX_RENDER_LINES

  if (!open) return null

  const error = fileQuery.isError
    ? fileQuery.error instanceof Error
      ? fileQuery.error.message
      : '读取文件失败'
    : null
  const name = path.slice(path.lastIndexOf('/') + 1)
  const dir = path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : ''
  const size = fileQuery.data?.size
  const meta = [
    dir || '工作区根目录',
    size !== undefined ? formatBytes(size) : null,
    lines.length > 0 ? `${lines.length} 行` : null,
    fileQuery.data?.truncated ? '内容已截断' : null,
  ]
    .filter(Boolean)
    .join(' · ')

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(content)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1600)
    } catch {
      setCopied(false)
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-3 md:p-6">
      <button
        type="button"
        aria-label="关闭文件查看器"
        onClick={onClose}
        className="absolute inset-0 bg-black/40 backdrop-blur-[1px]"
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={`${path} 预览`}
        tabIndex={-1}
        className="relative flex h-[86vh] w-full max-w-5xl flex-col overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface shadow-pop focus:outline-none"
      >
        <header className="flex items-start gap-3 border-b border-line px-4 py-2.5">
          <span
            aria-hidden="true"
            className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-[var(--radius-control)] border border-line bg-surface-2 font-mono text-[10px] tracking-tight text-accent"
          >
            {fileBadge(path)}
          </span>
          <div className="min-w-0 flex-1">
            <p className="truncate text-14 font-medium text-ink" title={path}>
              {name}
            </p>
            <p className="truncate font-mono text-13 text-ink-3" title={path}>
              {meta || '文本预览'}
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              aria-pressed={wrap}
              aria-label={wrap ? '关闭自动折行' : '开启自动折行'}
              title={wrap ? '关闭自动折行' : '开启自动折行'}
              onClick={() => setWrap((on) => !on)}
              className={`flex h-7 w-7 items-center justify-center rounded-[6px] hover:bg-surface-2 ${
                wrap ? 'text-accent' : 'text-ink-3 hover:text-ink'
              }`}
            >
              <WrapText className="h-4 w-4" strokeWidth={1.5} aria-hidden="true" />
            </button>
            <button
              type="button"
              onClick={() => void copy()}
              aria-label={`复制 ${path} 的内容`}
              title="复制全文"
              className="flex h-7 w-7 items-center justify-center rounded-[6px] text-ink-3 hover:bg-surface-2 hover:text-ink"
            >
              {copied ? (
                <Check className="h-4 w-4 text-ok" strokeWidth={1.5} aria-hidden="true" />
              ) : (
                <Copy className="h-4 w-4" strokeWidth={1.5} aria-hidden="true" />
              )}
            </button>
            {sessionId ? (
              <a
                href={`/api/v1/sessions/${encodeURIComponent(sessionId)}/download?path=${encodeURIComponent(path)}`}
                aria-label={`下载 ${path}`}
                title="下载"
                className="flex h-7 w-7 items-center justify-center rounded-[6px] text-ink-3 hover:bg-surface-2 hover:text-ink"
              >
                <Download className="h-4 w-4" strokeWidth={1.5} aria-hidden="true" />
              </a>
            ) : null}
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭"
              className="flex h-7 w-7 items-center justify-center rounded-[6px] text-ink-3 hover:bg-surface-2 hover:text-ink"
            >
              <X className="h-4 w-4" strokeWidth={1.5} aria-hidden="true" />
            </button>
          </div>
        </header>

        {error ? (
          <p className="px-4 py-3 text-13 text-bad">{error}</p>
        ) : fileQuery.isLoading ? (
          <p className="px-4 py-3 text-13 text-ink-3">正在读取文件…</p>
        ) : (
          <div className="min-h-0 flex-1 overflow-auto overscroll-contain bg-surface">
            {/* 折行时按容器宽度排版，关掉折行才让内容撑开横向滚动 */}
            <div
              className={`${wrap ? 'w-full' : 'w-max min-w-full'} py-2 font-mono text-13 leading-[1.65] text-ink-2`}
            >
              {shown.map((line, index) => (
                <div key={index} className="group flex items-start hover:bg-surface-2">
                  <span
                    aria-hidden="true"
                    className="tnum sticky left-0 w-11 shrink-0 select-none border-r border-line bg-surface px-2 text-right text-ink-3 group-hover:bg-surface-2"
                  >
                    {index + 1}
                  </span>
                  <span
                    className={`min-w-0 flex-1 pr-4 pl-3 ${
                      wrap ? 'whitespace-pre-wrap break-words' : 'whitespace-pre'
                    }`}
                  >
                    {line || ' '}
                  </span>
                </div>
              ))}
              {shown.length === 0 ? <p className="px-4 text-13 text-ink-3">空文件</p> : null}
            </div>
          </div>
        )}

        {trimmed ? (
          <p className="border-t border-line px-4 py-1.5 text-13 text-warn">
            只显示前 {MAX_RENDER_LINES} 行，下载后可看完整内容。
          </p>
        ) : null}
      </div>
    </div>
  )
}
