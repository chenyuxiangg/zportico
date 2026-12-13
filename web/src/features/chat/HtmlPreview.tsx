import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { X } from 'lucide-react'

import { api } from '../../api/client'

interface HtmlPreviewProps {
  open: boolean
  sessionId: string | null
  path: string
  onClose: () => void
}

/**
 * HTML 文档预览：用沙箱 iframe 渲染，`srcDoc` 直接注入内容。
 *
 * iframe 不带 `allow-same-origin`，页面处于 opaque origin，拿不到本站 localStorage /
 * cookie，也不能通过 DOM 访问父页面；脚本、表单与弹窗仍可用，方便看自包含的 HTML 报告。
 */
export function HtmlPreview({ open, sessionId, path, onClose }: HtmlPreviewProps) {
  const [mode, setMode] = useState<'preview' | 'source'>('preview')
  const closeRef = useRef(onClose)
  closeRef.current = onClose
  const fileQuery = useQuery({
    queryKey: ['file', sessionId, path],
    queryFn: () => api.readFile(sessionId ?? '', path),
    enabled: open && Boolean(sessionId) && Boolean(path),
    retry: false,
  })

  useEffect(() => {
    if (open) setMode('preview')
  }, [open, path])

  useEffect(() => {
    if (!open) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') closeRef.current()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open])

  if (!open) return null

  const error = fileQuery.isError
    ? fileQuery.error instanceof Error
      ? fileQuery.error.message
      : '读取 HTML 失败'
    : null
  const content = fileQuery.data?.content ?? ''

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-3 md:p-6">
      <button
        type="button"
        aria-label="关闭 HTML 预览"
        onClick={onClose}
        className="absolute inset-0 bg-black/40 backdrop-blur-[1px]"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`${path} 预览`}
        className="relative flex h-[86vh] w-full max-w-6xl flex-col overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface shadow-pop"
      >
        <header className="flex items-center gap-2 border-b border-line px-4 py-2.5">
          <div className="min-w-0 flex-1">
            <p className="truncate text-13 font-medium text-ink">{path}</p>
            <p className="truncate text-[11px] text-ink-3">
              浏览器沙箱渲染 · 页面不能读取本站数据
              {fileQuery.data ? ` · ${fileQuery.data.size} B` : ''}
              {fileQuery.data?.truncated ? ' · 内容已截断' : ''}
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-0.5 rounded-[6px] border border-line p-0.5">
            {(
              [
                ['preview', '预览'],
                ['source', '源码'],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                aria-pressed={mode === key}
                onClick={() => setMode(key)}
                className={`rounded-[5px] px-2 py-0.5 text-[11px] ${
                  mode === key ? 'bg-surface-2 font-medium text-ink' : 'text-ink-3 hover:text-ink'
                }`}
              >
                {label}
              </button>
            ))}
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-[6px] text-ink-3 hover:bg-surface-2 hover:text-ink"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </header>

        {error ? (
          <p className="px-4 py-3 text-13 text-bad">{error}</p>
        ) : fileQuery.isLoading ? (
          <p className="px-4 py-3 text-13 text-ink-3">正在读取 HTML…</p>
        ) : mode === 'source' ? (
          <pre className="ade-diff min-h-0 flex-1 overflow-auto bg-surface px-4 py-3 text-ink-2">
            {content}
          </pre>
        ) : (
          <iframe
            title={`${path} 预览`}
            sandbox="allow-scripts allow-forms allow-modals allow-popups"
            referrerPolicy="no-referrer"
            srcDoc={content}
            className="min-h-0 w-full flex-1 border-0 bg-white"
          />
        )}

      </div>
    </div>
  )
}
