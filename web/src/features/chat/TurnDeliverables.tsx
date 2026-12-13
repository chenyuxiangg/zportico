import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'

import { api } from '../../api/client'
import { isHtmlPath } from '../../lib/fileKinds'
import { DiffView } from './DiffView'
import { HtmlPreview } from './HtmlPreview'
import { TextPreview } from './TextPreview'
import type { TurnFile } from './turnFiles'

interface TurnDeliverablesProps {
  sessionId: string | null
  files: TurnFile[]
}

function extensionOf(path: string): string {
  const match = /\.([a-z0-9]+)$/i.exec(path)
  return match ? match[1].toUpperCase().slice(0, 4) : 'FILE'
}

function downloadUrl(sessionId: string | null, path: string): string | null {
  if (!sessionId) return null
  return `/api/v1/sessions/${encodeURIComponent(sessionId)}/download?path=${encodeURIComponent(path)}`
}

/**
 * 一轮结束后的产出文件卡片（DSH turn-tail 的对应实现）。
 *
 * 数据来自成功的 write/edit/present 工具结果，最后由模型正文之后统一展示：
 * 文件可预览（HTML 走沙箱渲染、文本走预览弹层）、可看 diff、可下载。
 */
export function TurnDeliverables({ sessionId, files }: TurnDeliverablesProps) {
  const [preview, setPreview] = useState<TurnFile | null>(null)
  const [diffFile, setDiffFile] = useState<TurnFile | null>(null)
  const diffQuery = useQuery({
    queryKey: ['file-diff', sessionId, diffFile?.path],
    queryFn: () => api.getFileDiff(sessionId ?? '', diffFile?.path ?? ''),
    enabled: Boolean(sessionId && diffFile && diffFile.diff === null),
    staleTime: 0,
    retry: false,
  })

  if (files.length === 0) return null

  const metaDiff = diffFile?.diff ?? null
  const diffText = metaDiff ?? diffQuery.data?.diff ?? ''
  const diffError = diffQuery.isError
    ? diffQuery.error instanceof Error
      ? diffQuery.error.message
      : '读取 diff 失败'
    : null

  return (
    <section
      data-testid="turn-deliverables"
      aria-label="本轮产出文件"
      className="flex flex-col gap-2"
    >
      <p className="text-[11px] text-ink-3">本轮产出 · {files.length} 个文件</p>
      <div className="grid gap-2 sm:grid-cols-2">
        {files.map((file) => {
          const html = isHtmlPath(file.path)
          const href = downloadUrl(sessionId, file.path)
          return (
            <div
              key={file.path}
              data-turn-file={file.path}
              className="flex min-w-0 items-center gap-2.5 rounded-[var(--radius-card)] border border-line bg-surface px-2.5 py-2"
            >
              <span
                aria-hidden="true"
                className="flex h-8 w-8 shrink-0 items-center justify-center rounded-[8px] border border-line bg-surface-2 font-mono text-[9px] text-accent"
              >
                {extensionOf(file.path)}
              </span>
              <div className="min-w-0 flex-1">
                <p className="truncate text-[12.5px] font-medium text-ink" title={file.path}>
                  {file.name}
                </p>
                <p className="truncate font-mono text-[10.5px] text-ink-3">{file.path}</p>
                <p className="flex items-center gap-1.5 text-[10px] text-ink-3">
                  <span>{file.presented ? '交付' : '已修改'}</span>
                  {file.added !== null ? <span className="text-ok">+{file.added}</span> : null}
                  {file.removed !== null ? <span className="text-bad">−{file.removed}</span> : null}
                </p>
              </div>
              <div className="flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  onClick={() => setPreview(file)}
                  aria-label={`${html ? '渲染' : '预览'} ${file.path}`}
                  className="rounded-[6px] border border-line-strong px-1.5 py-1 text-[10.5px] text-ink-2 hover:bg-surface-2"
                >
                  {html ? '渲染' : '预览'}
                </button>
                <button
                  type="button"
                  onClick={() => setDiffFile(file)}
                  aria-label={`查看 ${file.path} 的 diff`}
                  className="rounded-[6px] border border-line-strong px-1.5 py-1 text-[10.5px] text-ink-2 hover:bg-surface-2"
                >
                  Diff
                </button>
                {href ? (
                  <a
                    href={href}
                    aria-label={`下载 ${file.path}`}
                    className="rounded-[6px] px-1.5 py-1 text-[10.5px] text-ink-3 hover:bg-surface-2 hover:text-ink"
                  >
                    下载
                  </a>
                ) : null}
              </div>
            </div>
          )
        })}
      </div>

      {preview ? (
        isHtmlPath(preview.path) ? (
          <HtmlPreview
            open
            sessionId={sessionId}
            path={preview.path}
            onClose={() => setPreview(null)}
          />
        ) : (
          <TextPreview
            open
            sessionId={sessionId}
            path={preview.path}
            onClose={() => setPreview(null)}
          />
        )
      ) : null}

      <DiffView
        open={diffFile !== null}
        title={diffFile?.path ?? ''}
        path={diffFile?.path ?? undefined}
        diff={diffText}
        added={metaDiff !== null ? (diffFile?.added ?? 0) : diffQuery.data?.added}
        removed={metaDiff !== null ? (diffFile?.removed ?? 0) : diffQuery.data?.removed}
        untracked={diffQuery.data?.untracked}
        truncated={diffQuery.data?.truncated}
        loading={diffQuery.isLoading}
        error={diffError}
        onClose={() => setDiffFile(null)}
      />
    </section>
  )
}
