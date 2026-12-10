import { useMemo, useState } from 'react'

import type { Session } from '../../api/types'
import { Settings } from 'lucide-react'

import { PlusIcon, TrashIcon } from '../../components/icons'
import { formatTime } from '../../lib/format'

interface SessionSidebarProps {
  sessions: Session[]
  activeId: string | null
  loading: boolean
  onSelect: (id: string) => void
  onCreate: () => void
  onDelete: (id: string) => void
  onOpenSettings: () => void
  /** 当前工作区的短名（页脚展示）。 */
  workspaceLabel?: string | null
}

/**
 * 左侧会话列表（v2）：品牌 + 主操作 + 搜索 + 单行会话。
 * 单行只留标题与相对时间；删除只在 hover 的设备上出现，避免噪声。
 */
export function SessionSidebar({
  sessions,
  activeId,
  loading,
  onSelect,
  onCreate,
  onDelete,
  onOpenSettings,
  workspaceLabel,
}: SessionSidebarProps) {
  const [query, setQuery] = useState('')
  const filtered = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return sessions
    return sessions.filter((session) =>
      (session.title || '未命名会话').toLowerCase().includes(keyword),
    )
  }, [sessions, query])

  return (
    <aside className="flex h-full w-[236px] shrink-0 flex-col border-r border-line bg-surface-2">
      <div className="flex items-center gap-2.5 px-3.5 pb-2.5 pt-3.5">
        <span
          className="flex h-7 w-7 items-center justify-center rounded-[7px] bg-accent font-brand text-[12px] font-semibold text-white"
          aria-hidden="true"
        >
          Z
        </span>
        <span className="font-brand text-15 font-semibold tracking-tight text-ink">ZPortico</span>
        <span className="ml-auto text-[10.5px] text-ink-3">v0.1.0</span>
      </div>

      <div className="px-3 pb-2.5">
        <button
          type="button"
          onClick={onCreate}
          className="flex h-[30px] w-full items-center justify-center gap-1.5 rounded-[var(--radius-control)] bg-[#16181d] text-13 font-medium text-white transition-colors duration-150 hover:bg-[#26292e]"
        >
          <PlusIcon className="h-3.5 w-3.5" />
          新建会话
        </button>
      </div>

      <div className="px-3 pb-2">
        <input
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="搜索会话…"
          aria-label="搜索会话"
          className="h-7 w-full rounded-[7px] border border-line-strong bg-surface px-2.5 text-13 text-ink placeholder:text-ink-3 focus:border-accent focus:outline-none"
        />
      </div>

      <nav className="flex-1 overflow-y-auto px-2 pb-3" aria-label="会话列表">
        {loading && <p className="px-2 py-2 text-13 text-ink-3">加载中…</p>}
        {!loading && filtered.length === 0 && (
          <p className="px-2 py-2 text-13 text-ink-3">
            {sessions.length === 0 ? '还没有会话' : '没有匹配的会话'}
          </p>
        )}
        <ul className="space-y-0.5">
          {filtered.map((session) => {
            const active = session.id === activeId
            const isWorktree = session.worktree_status === 'active' && session.branch
            return (
              <li key={session.id}>
                <div
                  className={`group flex h-8 items-center gap-1 rounded-[7px] px-2 ${
                    active ? 'bg-selected' : 'hover:bg-surface'
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => onSelect(session.id)}
                    aria-current={active ? 'true' : undefined}
                    title={session.title || '未命名会话'}
                    className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
                  >
                    <span
                      className={`min-w-0 flex-1 truncate text-13 font-medium ${
                        active ? 'text-accent-strong' : 'text-ink'
                      }`}
                    >
                      {session.title || '未命名会话'}
                    </span>
                    {isWorktree ? (
                      <span
                        className="shrink-0 rounded bg-accent-soft px-1 py-px text-[10px] text-accent"
                        aria-label={`分支 ${session.branch}`}
                      >
                        ⑂
                      </span>
                    ) : null}
                    <span className="tnum shrink-0 text-[10.5px] text-ink-3">
                      {formatTime(session.updated_at)}
                    </span>
                  </button>
                  <button
                    type="button"
                    onClick={() => onDelete(session.id)}
                    aria-label={`删除会话：${session.title || '未命名会话'}`}
                    className="shrink-0 rounded p-1 text-ink-3 opacity-0 transition-opacity duration-150 hover:text-bad focus-visible:opacity-100 [@media(hover:hover)]:group-hover:opacity-100"
                  >
                    <TrashIcon className="h-3.5 w-3.5" />
                  </button>
                </div>
              </li>
            )
          })}
        </ul>
      </nav>

      <div className="flex items-center gap-2 border-t border-line px-3 py-2.5 text-12 text-ink-2">
        <button
          type="button"
          onClick={onOpenSettings}
          aria-label="设置"
          title="设置"
          className="flex h-9 w-9 items-center justify-center rounded-[8px] text-ink-2 hover:bg-surface hover:text-ink"
        >
          <Settings className="h-[20px] w-[20px]" strokeWidth={1.6} aria-hidden="true" />
        </button>
        <span className="ml-auto max-w-[110px] truncate text-[11px] text-ink-3" title={workspaceLabel ?? ''}>
          {workspaceLabel ?? '未选择工作区'}
        </span>
      </div>
    </aside>
  )
}
