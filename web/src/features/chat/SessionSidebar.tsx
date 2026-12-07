import type { Session } from '../../api/types'
import { Button } from '../../components/Button'
import { PlusIcon, TrashIcon } from '../../components/icons'
import { formatTime } from '../../lib/format'

interface SessionSidebarProps {
  sessions: Session[]
  activeId: string | null
  loading: boolean
  onSelect: (id: string) => void
  onCreate: () => void
  onDelete: (id: string) => void
}

/** 左侧会话列表：新建、切换、删除。 */
export function SessionSidebar({
  sessions,
  activeId,
  loading,
  onSelect,
  onCreate,
  onDelete,
}: SessionSidebarProps) {
  return (
    <aside className="flex h-full w-72 shrink-0 flex-col border-r border-slate-200 bg-white">
      <div className="flex items-center justify-between px-4 py-3">
        <h2 className="text-sm font-semibold text-slate-700">会话</h2>
        <Button variant="primary" onClick={onCreate} aria-label="新建会话">
          <PlusIcon />
          新建
        </Button>
      </div>

      <nav className="flex-1 overflow-y-auto px-2 pb-4" aria-label="会话列表">
        {loading && <p className="px-2 py-2 text-sm text-slate-400">加载中…</p>}
        {!loading && sessions.length === 0 && (
          <p className="px-2 py-2 text-sm text-slate-400">还没有会话</p>
        )}
        <ul className="space-y-1">
          {sessions.map((session) => {
            const active = session.id === activeId
            return (
              <li key={session.id}>
                <div
                  className={`group flex items-center gap-1 rounded-lg px-2 py-2 ${
                    active ? 'bg-portico-50 text-portico-800' : 'text-slate-700 hover:bg-slate-100'
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => onSelect(session.id)}
                    aria-current={active ? 'true' : undefined}
                    className="min-w-0 flex-1 text-left"
                  >
                    <span className="block truncate text-sm font-medium">
                      {session.title || '未命名会话'}
                    </span>
                    <span className="block truncate text-xs text-slate-400">
                      {session.message_count} 条 · {formatTime(session.updated_at)}
                      {session.model ? ` · ${session.model}` : ''}
                    </span>
                  </button>
                  <button
                    type="button"
                    onClick={() => onDelete(session.id)}
                    aria-label={`删除会话 ${session.title || session.id}`}
                    className="rounded p-1 text-slate-400 opacity-0 transition-opacity hover:text-red-600 focus-visible:opacity-100 group-hover:opacity-100"
                  >
                    <TrashIcon />
                  </button>
                </div>
              </li>
            )
          })}
        </ul>
      </nav>
    </aside>
  )
}
