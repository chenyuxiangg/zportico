import { useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api } from '../../api/client'
import type { MergeResponse, QualityGateResponse, Session, ShipResponse } from '../../api/types'
import { formatTokens } from '../../lib/format'
import { isHtmlPath } from '../../lib/fileKinds'
import { DiffView } from './DiffView'
import { HtmlPreview } from './HtmlPreview'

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
 * 文件 tab 是工作区目录树 + 文本预览；Worktree tab 是分支、变更文件、合并入口。
 */
export function RightPanel({ width, session }: RightPanelProps) {
  // ?panel=worktree 深链（验收截图/分享用），默认文件
  const [tab, setTab] = useState<Tab>(() =>
    typeof window !== 'undefined' &&
    new URLSearchParams(window.location.search).get('panel') === 'worktree'
      ? 'worktree'
      : 'files',
  )
  const active = session?.worktree_status === 'active' || session?.worktree_status === 'merged'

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

/** 文件树（按目录懒加载）+ 文本预览。 */
function FilesTab({ sessionId }: { sessionId: string | null }) {
  const [path, setPath] = useState('.')
  const [selected, setSelected] = useState<string | null>(null)
  const [diffPath, setDiffPath] = useState<string | null>(null)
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

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="flex items-center gap-1.5 px-3 py-2 font-mono text-11 text-ink-3">
        <button
          type="button"
          onClick={() => {
            setPath('.')
            setSelected(null)
          }}
          className="rounded px-1 hover:bg-surface hover:text-ink"
        >
          根
        </button>
        <span className="truncate">{path === '.' ? '' : `/${path}`}</span>
        {path !== '.' ? (
          <button
            type="button"
            onClick={() => {
              const parent = path.includes('/') ? path.slice(0, path.lastIndexOf('/')) : '.'
              setPath(parent)
              setSelected(null)
            }}
            className="ml-auto rounded px-1 text-accent hover:bg-surface"
          >
            上一级
          </button>
        ) : null}
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-2 pb-2">
        {filesQuery.isError ? (
          <p className="px-2 py-2 text-13 text-bad">
            {filesQuery.error instanceof Error ? filesQuery.error.message : '读取目录失败'}
          </p>
        ) : null}
        <ul className="font-mono text-[11.5px]">
          {(filesQuery.data?.entries ?? []).map((entry) => (
            <li key={entry.path}>
              <button
                type="button"
                onClick={() => {
                  if (entry.type === 'dir') {
                    setPath(entry.path)
                    setSelected(null)
                  } else {
                    setSelected(entry.path)
                  }
                }}
                className={`flex w-full items-center gap-1.5 rounded px-1.5 py-1 text-left hover:bg-surface ${
                  selected === entry.path ? 'bg-selected text-ink' : 'text-ink-2'
                }`}
              >
                <span className="w-3 text-ink-3" aria-hidden="true">
                  {entry.type === 'dir' ? '▸' : '·'}
                </span>
                <span className="truncate">{entry.name}</span>
                {entry.size !== null ? (
                  <span className="tnum ml-auto text-[10px] text-ink-3">{entry.size} B</span>
                ) : null}
              </button>
            </li>
          ))}
        </ul>
        {filesQuery.data && filesQuery.data.entries.length === 0 ? (
          <p className="px-2 py-2 text-13 text-ink-3">空目录</p>
        ) : null}
      </div>
      {selected ? (
        <div className="flex min-h-0 flex-[1.2] flex-col border-t border-line">
          <div className="flex items-center gap-2 px-3 py-1.5 text-11 text-ink-3">
            <span className="truncate font-mono">{selected}</span>
            {isHtmlPath(selected) ? (
              <button
                type="button"
                onClick={() => setPreviewPath(selected)}
                aria-label={`预览 ${selected}`}
                className="ml-auto shrink-0 rounded-[6px] border border-line-strong px-1.5 py-0.5 text-[10.5px] text-ink-2 hover:bg-surface"
              >
                预览 HTML
              </button>
            ) : null}
            <button
              type="button"
              onClick={() => setDiffPath(selected)}
              aria-label={`查看 ${selected} 的 diff`}
              className={`shrink-0 rounded-[6px] border border-line-strong px-1.5 py-0.5 text-[10.5px] text-ink-2 hover:bg-surface ${
                isHtmlPath(selected) ? '' : 'ml-auto'
              }`}
            >
              Diff
            </button>
            {fileQuery.data ? (
              <span className="tnum shrink-0">{fileQuery.data.size} B</span>
            ) : null}
          </div>
          {fileQuery.isError ? (
            <p className="px-3 py-2 text-13 text-bad">
              {fileQuery.error instanceof Error ? fileQuery.error.message : '读取文件失败'}
            </p>
          ) : (
            <pre className="ade-diff min-h-0 flex-1 overflow-auto px-3 pb-3 text-ink-2">
              {fileQuery.data?.content ?? '加载中…'}
            </pre>
          )}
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
      <HtmlPreview
        open={previewPath !== null}
        sessionId={sessionId}
        path={previewPath ?? ''}
        onClose={() => setPreviewPath(null)}
      />
    </div>
  )
}

/** Worktree tab：分支、变更文件、质量门占位与合并主操作。 */
function WorktreeTab({ session }: { session: Session }) {
  const queryClient = useQueryClient()
  const [diffPath, setDiffPath] = useState<string | null>(null)
  const [merging, setMerging] = useState(false)
  const [shipping, setShipping] = useState(false)
  const [gateRunning, setGateRunning] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [merged, setMerged] = useState(false)
  const [gate, setGate] = useState<QualityGateResponse | null>(null)
  const [mergeResult, setMergeResult] = useState<MergeResponse | null>(null)
  const [shipResult, setShipResult] = useState<ShipResponse | null>(null)
  const statusQuery = useQuery({
    queryKey: ['worktree', session.id],
    queryFn: () => api.getWorktree(session.id),
    enabled: session.worktree_status === 'active' || session.worktree_status === 'merged',
    refetchInterval: 3000,
    retry: false,
  })
  const status = statusQuery.data
  const files = status?.files ?? []
  const diffQuery = useFileDiff(session.id, diffPath)
  const total = useMemo(
    () =>
      files.reduce(
        (acc, file) => ({ added: acc.added + file.added, removed: acc.removed + file.removed }),
        { added: 0, removed: 0 },
      ),
    [files],
  )
  const done = merged || session.worktree_status === 'merged'

  const runGate = async () => {
    setGateRunning(true)
    setError(null)
    try {
      // 手动点「运行质量门」= 明确要求重跑，不能被同 HEAD 的缓存挡住。
      const result = await api.runQualityGate(session.id, { force: true })
      setGate(result)
      return result
    } catch (err) {
      setError(err instanceof Error ? err.message : '质量门执行失败')
      return null
    } finally {
      setGateRunning(false)
    }
  }

  const handleMerge = async () => {
    if (merging || done) return
    setMerging(true)
    setError(null)
    try {
      // 服务端会在合并前跑质量门（脏工作树强制重跑）；失败返回 409 并带上原因，
      // 这里必须把错误显示出来，不能像以前那样静默 return。
      const merged_ = await api.mergeWorktree(session.id)
      setMergeResult(merged_)
      setMerged(true)
      await queryClient.invalidateQueries({ queryKey: ['sessions'] })
      await queryClient.invalidateQueries({ queryKey: ['worktree', session.id] })
    } catch (err) {
      setError(err instanceof Error ? err.message : '合并失败')
    } finally {
      setMerging(false)
    }
  }

  const handleShip = async () => {
    if (shipping || done) return
    setShipping(true)
    setError(null)
    try {
      // 发布 = 质量门 → 合并 main → push origin → 打 tag 并推送（触发 CI 构建镜像）。
      const result = await api.shipWorktree(session.id, { push: true, tag: true })
      setShipResult(result)
      setMergeResult(result.merge)
      setMerged(true)
      await queryClient.invalidateQueries({ queryKey: ['sessions'] })
      await queryClient.invalidateQueries({ queryKey: ['worktree', session.id] })
      if (result.push_error) setError(result.push_error)
    } catch (err) {
      setError(err instanceof Error ? err.message : '发布失败')
    } finally {
      setShipping(false)
    }
  }

  return (
    <div className="flex flex-col gap-3 overflow-y-auto px-3 py-3">
      <div className="min-w-0">
        <p className="break-all text-13 text-ink-2">
          <span className="font-mono text-accent">{session.branch}</span>
          <span className="text-ink-3"> · 基于 {status?.base_ref ?? session.base_ref ?? 'HEAD'}</span>
        </p>
        {status ? (
          <p className="tnum mt-0.5 text-[11px] text-ink-3">
            {status.commits_ahead} 个提交 · {files.length} 个文件变更
            {status.dirty ? ' · 工作区有未提交改动' : ''}
          </p>
        ) : null}
      </div>

      {files.length > 0 ? (
        <div className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface">
          {files.map((file) => (
            <button
              key={file.path}
              type="button"
              onClick={() => setDiffPath(file.path)}
              aria-label={`查看 ${file.path} 的 diff`}
              title={`查看 ${file.path} 的 diff`}
              className="flex w-full items-center gap-2 border-b border-line px-2.5 py-1.5 text-left last:border-b-0 hover:bg-surface-2"
            >
              <span className="min-w-0 flex-1 truncate font-mono text-[11.5px] text-ink-2">
                {file.path}
              </span>
              <span className="tnum shrink-0 text-[11px] text-ok">+{file.added}</span>
              <span className="tnum shrink-0 text-[11px] text-bad">−{file.removed}</span>
              <span className="shrink-0 text-[10px] text-ink-3" aria-hidden="true">
                diff
              </span>
            </button>
          ))}
          <div className="flex items-center gap-2 bg-surface-2 px-2.5 py-1.5 text-[11px] text-ink-3">
            <span>合计</span>
            <span className="tnum ml-auto text-ok">+{formatTokens(total.added)}</span>
            <span className="tnum text-bad">−{formatTokens(total.removed)}</span>
          </div>
        </div>
      ) : (
        <p className="text-13 text-ink-3">还没有变更文件。</p>
      )}

      {/* 质量门：合并前必须全绿；结果按 HEAD 缓存 */}
      <div className="rounded-[var(--radius-card)] border border-line bg-surface px-2.5 py-2">
        <div className="flex items-center gap-2">
          <span className="text-[11.5px] font-medium text-ink">质量门</span>
          {gate ? (
            <span className={`text-[11px] ${gate.passed ? 'text-ok' : 'text-bad'}`}>
              {gate.passed ? '全绿' : '未通过'}
              {gate.cached ? ' · 缓存' : ''}
            </span>
          ) : (
            <span className="text-[11px] text-ink-3">未运行</span>
          )}
          <button
            type="button"
            onClick={() => void runGate()}
            disabled={gateRunning || done}
            className="ml-auto h-6 shrink-0 rounded-[6px] border border-line-strong px-2 text-[11px] text-ink-2 hover:bg-surface-2 disabled:opacity-50"
          >
            {gateRunning ? '运行中…' : '运行质量门'}
          </button>
        </div>
        {gate ? (
          <div className="mt-2 flex flex-col gap-1">
            {gate.checks.length === 0 ? (
              <p className="text-[11px] text-ink-3">没有配置门禁命令，直接通过。</p>
            ) : (
              gate.checks.map((check) => (
                <details key={check.name} className="group">
                  <summary className="flex cursor-pointer list-none items-center gap-2 text-[11px]">
                    <span className={check.passed ? 'text-ok' : 'text-bad'}>
                      {check.passed ? '✓' : '✕'}
                    </span>
                    <span className="text-ink-2">{check.name}</span>
                    <span className="tnum ml-auto text-ink-3">{(check.duration_ms / 1000).toFixed(1)}s</span>
                  </summary>
                  <pre className="ade-diff mt-1 max-h-40 overflow-auto rounded bg-surface-2 p-2 text-[10.5px] text-ink-2">
                    {check.output || '（无输出）'}
                  </pre>
                </details>
              ))
            )}
          </div>
        ) : null}
      </div>

      {error ? <p className="text-13 text-bad">{error}</p> : null}

      {mergeResult ? (
        <div className="rounded-[var(--radius-card)] border border-line bg-surface px-2.5 py-2 text-[11px] text-ink-2">
          <p className="text-ok">已合并到 {mergeResult.target}</p>
          {shipResult ? (
            <p className={shipResult.pushed ? 'text-ok' : 'text-warn'}>
              {shipResult.pushed
                ? `已推送 origin/${mergeResult.target}`
                : '未推送（仅本地合并）'}
              {shipResult.tag ? ` · tag ${shipResult.tag} 已推送` : ''}
            </p>
          ) : null}
          {mergeResult.reloaded.map((item) => (
            <p key={item.id} className={item.ok ? 'text-ink-2' : 'text-bad'}>
              重载插件 {item.id}：{item.ok ? '成功' : item.error}
            </p>
          ))}
          {mergeResult.warnings.map((warning) => (
            <p key={warning} className="text-warn">
              {warning}
            </p>
          ))}
        </div>
      ) : null}

      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={handleMerge}
          disabled={merging || shipping || done || !status || status.commits_ahead === 0}
          title="只做质量门 + 合并，不推送远端"
          className="h-8 shrink-0 whitespace-nowrap rounded-[var(--radius-control)] border border-line-strong px-3 text-13 font-medium text-ink-2 transition-colors duration-150 hover:bg-surface-2 disabled:cursor-not-allowed disabled:opacity-40"
        >
          {done ? '已合并' : merging ? '合并中…' : '只合并到 main'}
        </button>
        <button
          type="button"
          onClick={handleShip}
          disabled={merging || shipping || done || !status || status.commits_ahead === 0}
          title="质量门 → 合并 main → push origin → 打 tag 并推送（触发 CI）"
          className="h-8 shrink-0 whitespace-nowrap rounded-[var(--radius-control)] bg-[#16181d] px-3 text-13 font-medium text-white transition-colors duration-150 hover:bg-[#26292e] disabled:cursor-not-allowed disabled:bg-[color-mix(in_srgb,var(--ade-ink)_12%,transparent)] disabled:text-ink-3"
        >
          {shipping ? '发布中…' : '合并并发布'}
        </button>
      </div>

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
