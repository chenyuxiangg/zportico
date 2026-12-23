import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ChevronRight, CornerLeftUp, FileText, Folder } from 'lucide-react'

import { api } from '../../api/client'
import type { Session } from '../../api/types'
import { formatBytes, formatTokens } from '../../lib/format'
import { fileBadge, isHtmlPath } from '../../lib/fileKinds'
import { baseName, groupByDirectory } from '../../lib/fileTree'
import { useDocumentVisible } from '../../lib/useDocumentVisible'
import { DiffView } from './DiffView'
import { FileViewer } from './FileViewer'
import { HtmlPreview } from './HtmlPreview'
import { hasWorktree, isWorktreeMerged, worktreeTarget } from './worktreeState'

interface RightPanelProps {
  /** 桌面端宽度（px）；不传走默认宽度类，移动端抽屉用 w-full 覆盖。 */
  width?: number
  session: Session | undefined
}

type Tab = 'files' | 'worktree'

/** 单文件 diff：右键入口（文件树 / Worktree 变更）共用。 */
function useFileDiff(sessionId: string | null, path: string | null) {
  return useQuery({
    queryKey: ['file-diff', sessionId, path],
    queryFn: () => api.getFileDiff(sessionId ?? '', path ?? ''),
    enabled: Boolean(sessionId && path),
    staleTime: 0,
    retry: false,
  })
}

function diffErrorOf(query: { isError: boolean; error: unknown }): string | null {
  if (!query.isError) return null
  return query.error instanceof Error ? query.error.message : '读取 diff 失败'
}

/**
 * 右栏（v2）：文件 / Worktree 两个 tab。
 * 文件 tab 是工作区目录树 + 文件查看器；Worktree tab 是分支信息与按目录分层的变更文件。
 */
export function RightPanel({ width, session }: RightPanelProps) {
  // ?panel=worktree 深链（验收截图/分享用），默认文件
  const [tab, setTab] = useState<Tab>(() =>
    typeof window !== 'undefined' &&
    new URLSearchParams(window.location.search).get('panel') === 'worktree'
      ? 'worktree'
      : 'files',
  )
  const active = hasWorktree(session)

  return (
    <aside
      data-testid="right-panel"
      style={width ? { width } : undefined}
      className="flex h-full w-[296px] shrink-0 flex-col overflow-hidden border-l border-line bg-surface-2"
    >
      <div className="flex gap-0.5 border-b border-line px-2.5 pt-2" role="tablist" aria-label="右栏">
        {(
          [
            ['files', '文件'],
            ['worktree', 'Worktree'],
          ] as const
        ).map(([key, label]) => (
          <button
            key={key}
            role="tab"
            type="button"
            aria-selected={tab === key}
            onClick={() => setTab(key)}
            className={`flex-1 rounded-t-[7px] px-2 py-1.5 text-13 ${
              tab === key ? 'bg-surface font-medium text-ink' : 'text-ink-2 hover:text-ink'
            }`}
          >
            {label}
          </button>
        ))}
      </div>
      {tab === 'files' ? (
        <FilesTab sessionId={session?.id ?? null} />
      ) : active ? (
        <WorktreeTab session={session} />
      ) : (
        <p className="px-4 py-4 text-13 text-ink-3">没有 worktree</p>
      )}
    </aside>
  )
}

/** 文件树（按目录懒加载）+ 选中文件的查看器入口。 */
function FilesTab({ sessionId }: { sessionId: string | null }) {
  const [path, setPath] = useState('.')
  const [selected, setSelected] = useState<string | null>(null)
  const [diffPath, setDiffPath] = useState<string | null>(null)
  const [viewerPath, setViewerPath] = useState<string | null>(null)
  const [previewPath, setPreviewPath] = useState<string | null>(null)
  const filesQuery = useQuery({
    queryKey: ['files', sessionId, path],
    queryFn: () => api.listFiles(sessionId ?? '', path),
    enabled: Boolean(sessionId),
    retry: false,
  })
  const fileQuery = useQuery({
    queryKey: ['file', sessionId, selected],
    queryFn: () => api.readFile(sessionId ?? '', selected ?? ''),
    enabled: Boolean(sessionId && selected),
    retry: false,
  })
  const diffQuery = useFileDiff(sessionId, diffPath)

  if (!sessionId) {
    return <p className="px-4 py-4 text-13 text-ink-3">先选一个会话。</p>
  }

  const entries = filesQuery.data?.entries ?? []
  const crumbs = path === '.' ? [] : path.split('/')

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex min-w-0 items-center gap-1 px-2.5 py-2 text-13 text-ink-3">
        <button
          type="button"
          onClick={() => {
            setPath('.')
            setSelected(null)
          }}
          className="shrink-0 rounded px-1 text-ink-2 hover:bg-surface hover:text-ink"
        >
          根
        </button>
        {crumbs.map((name, index) => {
          const target = crumbs.slice(0, index + 1).join('/')
          return (
            <span key={target} className="flex min-w-0 items-center gap-1">
              <ChevronRight className="h-3 w-3 shrink-0 text-ink-3" strokeWidth={1.5} aria-hidden="true" />
              <button
                type="button"
                onClick={() => {
                  setPath(target)
                  setSelected(null)
                }}
                className="min-w-0 truncate rounded px-1 hover:bg-surface hover:text-ink"
                title={target}
              >
                {name}
              </button>
            </span>
          )
        })}
        {path !== '.' ? (
          <button
            type="button"
            aria-label="上一级目录"
            onClick={() => {
              const parent = path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : '.'
              setPath(parent)
              setSelected(null)
            }}
            className="ml-auto flex shrink-0 items-center gap-1 rounded px-1 text-accent hover:bg-surface"
          >
            <CornerLeftUp className="h-3.5 w-3.5" strokeWidth={1.5} aria-hidden="true" />
            上一级
          </button>
        ) : null}
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-1.5 pb-2">
        {filesQuery.isError ? (
          <p className="px-2 py-2 text-13 text-bad">
            {filesQuery.error instanceof Error ? filesQuery.error.message : '读取目录失败'}
          </p>
        ) : null}
        <ul className="flex flex-col gap-px">
          {entries.map((entry) => {
            const isDir = entry.type === 'dir'
            return (
              <li key={entry.path}>
                <button
                  type="button"
                  onClick={() => {
                    if (isDir) {
                      setPath(entry.path)
                      setSelected(null)
                    } else {
                      setSelected(entry.path)
                    }
                  }}
                  title={entry.path}
                  className={`flex w-full items-center gap-1.5 rounded-[6px] px-1.5 py-1 text-left text-13 hover:bg-surface ${
                    selected === entry.path ? 'bg-selected text-ink' : 'text-ink-2'
                  }`}
                >
                  {isDir ? (
                    <Folder
                      className="h-3.5 w-3.5 shrink-0 text-ink-3"
                      strokeWidth={1.5}
                      aria-hidden="true"
                    />
                  ) : (
                    <FileText
                      className="h-3.5 w-3.5 shrink-0 text-ink-3"
                      strokeWidth={1.5}
                      aria-hidden="true"
                    />
                  )}
                  <span className="truncate">{entry.name}</span>
                  {entry.size !== null ? (
                    <span className="tnum ml-auto shrink-0 text-12 text-ink-3">
                      {formatBytes(entry.size)}
                    </span>
                  ) : null}
                </button>
              </li>
            )
          })}
        </ul>
        {filesQuery.data && entries.length === 0 ? (
          <p className="px-2 py-2 text-13 text-ink-3">空目录</p>
        ) : null}
      </div>

      {selected ? (
        <div className="border-t border-line px-2.5 py-2.5">
          <div className="flex items-center gap-2 rounded-[var(--radius-card)] border border-line bg-surface px-2.5 py-2 shadow-card">
            <span
              aria-hidden="true"
              className="flex h-8 w-8 shrink-0 items-center justify-center rounded-[var(--radius-control)] border border-line bg-surface-2 font-mono text-11 tracking-tight text-accent"
            >
              {fileBadge(selected)}
            </span>
            <div className="min-w-0 flex-1">
              <p className="truncate text-13 font-medium text-ink" title={selected}>
                {baseName(selected)}
              </p>
              <p className="tnum truncate text-12 text-ink-3">
                {fileQuery.data ? formatBytes(fileQuery.data.size) : '…'}
              </p>
            </div>
            <div className="flex shrink-0 items-center gap-1">
              <button
                type="button"
                onClick={() => {
                  if (isHtmlPath(selected)) setPreviewPath(selected)
                  else setViewerPath(selected)
                }}
                aria-label={`预览 ${selected}`}
                className="rounded-[6px] border border-line-strong px-2 py-1 text-12 text-ink-2 hover:bg-surface-2"
              >
                {isHtmlPath(selected) ? '预览 HTML' : '打开'}
              </button>
              <button
                type="button"
                onClick={() => setDiffPath(selected)}
                aria-label={`查看 ${selected} 的 diff`}
                className="rounded-[6px] border border-line-strong px-2 py-1 text-12 text-ink-2 hover:bg-surface-2"
              >
                Diff
              </button>
            </div>
          </div>
        </div>
      ) : null}

      <DiffView
        open={diffPath !== null}
        title={diffPath ?? ''}
        path={diffPath ?? undefined}
        base={diffQuery.data?.base}
        diff={diffQuery.data?.diff ?? ''}
        added={diffQuery.data?.added}
        removed={diffQuery.data?.removed}
        untracked={diffQuery.data?.untracked}
        truncated={diffQuery.data?.truncated}
        loading={diffQuery.isLoading}
        error={diffErrorOf(diffQuery)}
        onClose={() => setDiffPath(null)}
      />
      <FileViewer
        open={viewerPath !== null}
        sessionId={sessionId}
        path={viewerPath ?? ''}
        onClose={() => setViewerPath(null)}
      />
      <HtmlPreview
        open={previewPath !== null}
        sessionId={sessionId}
        path={previewPath ?? ''}
        onClose={() => setPreviewPath(null)}
      />
    </div>
  )
}

/** Worktree tab：分支、基线、按目录分层且可滚动的变更文件与单个文件的 diff。 */
function WorktreeTab({ session }: { session: Session }) {
  const [diffPath, setDiffPath] = useState<string | null>(null)
  const visible = useDocumentVisible()
  const statusQuery = useQuery({
    queryKey: ['worktree', session.id],
    queryFn: () => api.getWorktree(session.id),
    enabled: hasWorktree(session),
    refetchInterval: visible ? 3000 : false,
    retry: false,
  })
  const status = statusQuery.data
  const merged = isWorktreeMerged(session, status)
  const target = worktreeTarget(status)
  const files = useMemo(() => status?.files ?? [], [status])
  const groups = useMemo(() => groupByDirectory(files), [files])
  const diffQuery = useFileDiff(session.id, diffPath)
  const total = useMemo(
    () =>
      files.reduce(
        (acc, file) => ({ added: acc.added + file.added, removed: acc.removed + file.removed }),
        { added: 0, removed: 0 },
      ),
    [files],
  )

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2.5 px-3 py-3">
      <div className="min-w-0">
        <p className="break-all text-13 text-ink-2">
          <span className="font-mono text-accent">{session.branch}</span>
          <span className="text-ink-3"> · 基于 {status?.base_ref ?? session.base_ref ?? 'HEAD'}</span>
        </p>
        {status ? (
          <p className="tnum mt-0.5 text-12 text-ink-3">
            {status.commits_ahead} 个提交 · {files.length} 个文件变更
            {status.dirty ? ' · 工作区有未提交改动' : ''}
          </p>
        ) : null}
      </div>

      {files.length > 0 ? (
        <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain rounded-[var(--radius-card)] border border-line bg-surface">
          {groups.map((group) => (
            <section key={group.dir || '.'}>
              <div className="sticky top-0 z-10 flex items-center gap-1.5 border-b border-line bg-surface-2 px-2.5 py-1">
                <Folder className="h-3 w-3 shrink-0 text-ink-3" strokeWidth={1.5} aria-hidden="true" />
                <span
                  className="truncate font-mono text-12 text-ink-3"
                  title={group.dir || '根目录'}
                  style={{ paddingLeft: Math.max(0, group.depth - 1) * 8 }}
                >
                  {group.dir || '根目录'}
                </span>
                <span className="tnum ml-auto shrink-0 text-11 text-ink-3">
                  {group.files.length}
                </span>
              </div>
              {group.files.map((file) => (
                <button
                  key={file.path}
                  type="button"
                  onClick={() => setDiffPath(file.path)}
                  aria-label={`查看 ${file.path} 的 diff`}
                  title={`查看 ${file.path} 的 diff`}
                  className="flex w-full items-center gap-2 border-b border-line px-2.5 py-1.5 text-left last:border-b-0 hover:bg-surface-2"
                  style={{ paddingLeft: 10 + Math.max(0, group.depth) * 8 }}
                >
                  <span className="min-w-0 flex-1 truncate font-mono text-12 text-ink-2">
                    {baseName(file.path)}
                  </span>
                  <span className="tnum shrink-0 text-12 text-ok">+{file.added}</span>
                  <span className="tnum shrink-0 text-12 text-bad">−{file.removed}</span>
                </button>
              ))}
            </section>
          ))}
        </div>
      ) : merged ? (
        <p className="text-13 text-ink-3">上次合并后还没有新的改动。</p>
      ) : (
        <p className="text-13 text-ink-3">还没有变更文件。</p>
      )}

      {files.length > 0 ? (
        <div className="flex shrink-0 items-center gap-2 px-0.5 text-12 text-ink-3">
          <span>合计 {files.length} 个文件</span>
          <span className="tnum ml-auto text-ok">+{formatTokens(total.added)}</span>
          <span className="tnum text-bad">−{formatTokens(total.removed)}</span>
        </div>
      ) : null}

      {merged ? (
        <p className="shrink-0 text-12 leading-relaxed text-ink-3">
          {files.length > 0
            ? `已合并到 ${target}；工作区还有 ${files.length} 个未提交改动。`
            : `已合并到 ${target}。`}
        </p>
      ) : null}

      <DiffView
        open={diffPath !== null}
        title={diffPath ?? ''}
        path={diffPath ?? undefined}
        base={diffQuery.data?.base}
        diff={diffQuery.data?.diff ?? ''}
        added={diffQuery.data?.added}
        removed={diffQuery.data?.removed}
        untracked={diffQuery.data?.untracked}
        truncated={diffQuery.data?.truncated}
        loading={diffQuery.isLoading}
        error={diffErrorOf(diffQuery)}
        onClose={() => setDiffPath(null)}
      />
    </div>
  )
}
