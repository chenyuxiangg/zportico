import { useEffect, useRef } from 'react'
import { useQuery } from '@tanstack/react-query'
import { X } from 'lucide-react'

import { api } from '../../api/client'

interface TextPreviewProps {
  open: boolean
  sessionId: string | null
  path: string
  onClose: () => void
}

/** 普通文本文件的预览：与 HTML 渲染共用同一个文件接口与缓存键。 */
export function TextPreview({ open, sessionId, path, onClose }: TextPreviewProps) {
  const closeRef = useRef(onClose)
  closeRef.current = onClose
  const fileQuery = useQuery({
    queryKey: ['file', sessionId, path],
    queryFn: () => api.readFile(sessionId ?? '', path),
    enabled: open && Boolean(sessionId) && Boolean(path),
    retry: false,
  })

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
      : '读取文件失败'
    : null

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-3 md:p-6">
      <button
        type="button"
        aria-label="关闭文件预览"
        onClick={onClose}
        className="absolute inset-0 bg-black/40 backdrop-blur-[1px]"
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-label={`${path} 预览`}
        className="relative flex max-h-[84vh] w-full max-w-4xl flex-col overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface shadow-pop"
      >
        <header className="flex items-center gap-3 border-b border-line px-4 py-2.5">
          <div className="min-w-0 flex-1">
            <p className="truncate text-13 font-medium text-ink">{path}</p>
            <p className="truncate text-[11px] text-ink-3">
              {fileQuery.data ? `${fileQuery.data.size} B` : '文本预览'}
              {fileQuery.data?.truncated ? ' · 内容已截断' : ''}
            </p>
          </div>
          {sessionId ? (
            <a
              href={`/api/v1/sessions/${encodeURIComponent(sessionId)}/download?path=${encodeURIComponent(path)}`}
              className="shrink-0 rounded-[6px] border border-line-strong px-2 py-1 text-[11.5px] text-ink-2 hover:bg-surface-2"
            >
              下载
            </a>
          ) : null}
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
          <p className="px-4 py-3 text-13 text-ink-3">正在读取文件…</p>
        ) : (
          <pre className="ade-diff min-h-0 flex-1 overflow-auto bg-surface px-4 py-3 text-ink-2">
            {fileQuery.data?.content ?? ''}
          </pre>
        )}
      </div>
    </div>
  )
}
