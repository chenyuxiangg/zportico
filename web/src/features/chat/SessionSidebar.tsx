import { useMemo, useState } from 'react'
import { FileText, KeyRound, Pencil, RefreshCw, Settings, ShieldCheck } from 'lucide-react'

import type { GraphModelSummary, Project, Session } from '../../api/types'
import { ChevronIcon, PlusIcon, TrashIcon } from '../../components/icons'
import { formatTime } from '../../lib/format'
import { APP_VERSION } from '../../lib/version'
import { hasWorktree } from './worktreeState'

interface SessionSidebarProps {
  /** 桌面端宽度（px）；不传走默认宽度类，移动端抽屉用 w-full 覆盖。 */
  width?: number
  sessions: Session[]
  projects: Project[]
  activeId: string | null
  loading: boolean
  onSelect: (id: string) => void
  onCreate: () => void
  onCreateProject: () => void
  onCreateInProject: (projectId: string) => void
  onSyncProject: (projectId: string) => Promise<void>
  onEditProjectAgents: (project: Project) => void
  onEditProjectSandbox: (project: Project) => void
  onEditProjectTokens: (project: Project) => void
  onDelete: (id: string) => void
  onRename: (id: string, title: string) => void
  onOpenSettings: () => void
  workspaceLabel?: string | null
  graphModels?: GraphModelSummary[]
  graphModelId?: string
  onGraphModelChange?: (id: string) => void
  onOpenGraphModels?: () => void
}

function SessionRow({
  session,
  active,
  indented,
  onSelect,
  onDelete,
  onRename,
}: {
  session: Session
  active: boolean
  indented?: boolean
  onSelect: (id: string) => void
  onDelete: (id: string) => void
  onRename: (id: string, title: string) => void
}) {
  const isWorktree = hasWorktree(session)
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(session.title || '')
  const save = () => {
    const next = draft.trim()
    setEditing(false)
    if (next && next !== (session.title || '')) onRename(session.id, next)
  }
  return (
    <li>
      <div
        className={`group flex h-8 items-center gap-1 rounded-[7px] px-2 ${
          indented ? 'ml-1' : ''
        } ${active ? 'bg-selected' : 'hover:bg-surface'}`}
      >
        {editing ? (
          <input
            autoFocus
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onBlur={save}
            onKeyDown={(event) => {
              if (event.key === 'Enter') save()
              if (event.key === 'Escape') {
                setEditing(false)
                setDraft(session.title || '')
              }
            }}
            aria-label="会话标题"
            className="h-6 min-w-0 flex-1 rounded border border-line-strong bg-surface px-1.5 text-13 text-ink focus:outline-none"
          />
        ) : (
        <button
          type="button"
          onClick={() => onSelect(session.id)}
          onDoubleClick={() => {
            setDraft(session.title || '')
            setEditing(true)
          }}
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
        )}
        {editing ? null : (
          <>
        <button
          type="button"
          onClick={() => {
            setDraft(session.title || '')
            setEditing(true)
          }}
          aria-label={`重命名会话：${session.title || '未命名会话'}`}
          className="shrink-0 rounded p-1 text-ink-3 opacity-100 transition-opacity duration-150 hover:text-ink focus-visible:opacity-100 [@media(hover:hover)]:opacity-0 [@media(hover:hover)]:group-hover:opacity-100"
        >
          <Pencil className="h-3.5 w-3.5" />
        </button>
        <button
          type="button"
          onClick={() => onDelete(session.id)}
          aria-label={`删除会话：${session.title || '未命名会话'}`}
          className="shrink-0 rounded p-1 text-ink-3 opacity-100 transition-opacity duration-150 hover:text-bad focus-visible:opacity-100 [@media(hover:hover)]:opacity-0 [@media(hover:hover)]:group-hover:opacity-100"
        >
          <TrashIcon className="h-3.5 w-3.5" />
        </button>
          </>
        )}
      </div>
    </li>
  )
}

/**
 * 左侧列表：品牌 + 新建 + 搜索 + 项目分组 / 普通对话。
 * 普通对话不归属项目；项目内可以继续新建对话。
 */
export function SessionSidebar({
  width,
  sessions,
  projects,
  activeId,
  loading,
  onSelect,
  onCreate,
  onCreateProject,
  onCreateInProject,
  onSyncProject,
  onEditProjectAgents,
  onEditProjectSandbox,
  onEditProjectTokens,
  onDelete,
  onRename,
  onOpenSettings,
  workspaceLabel,
  graphModels = [],
  graphModelId = '',
  onGraphModelChange,
  onOpenGraphModels,
}: SessionSidebarProps) {
  const [query, setQuery] = useState('')
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({})
  const [syncingProject, setSyncingProject] = useState<string | null>(null)
  const syncProject = async (projectId: string) => {
    if (syncingProject) return
    setSyncingProject(projectId)
    try {
      await onSyncProject(projectId)
    } finally {
      setSyncingProject(null)
    }
  }
  const keyword = query.trim().toLowerCase()
  const matches = (session: Session) =>
    !keyword || (session.title || '未命名会话').toLowerCase().includes(keyword)

  const plain = useMemo(
    () => sessions.filter((session) => !session.project_id && matches(session)),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [sessions, keyword],
  )
  const byProject = useMemo(() => {
    const map: Record<string, Session[]> = {}
    for (const session of sessions) {
      if (!session.project_id) continue
      map[session.project_id] = map[session.project_id] ?? []
      map[session.project_id].push(session)
    }
    return map
  }, [sessions])

  const visibleProjects = useMemo(
    () =>
      projects
        .map((project) => {
          const nameMatches = !keyword || project.name.toLowerCase().includes(keyword)
          const items = (byProject[project.id] ?? []).filter(
            (session) => nameMatches || matches(session),
          )
          return { project, items, nameMatches }
        })
        .filter((entry) => !keyword || entry.nameMatches || entry.items.length > 0),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [projects, byProject, keyword],
  )

  const toggle = (projectId: string) =>
    setCollapsed((current) => ({ ...current, [projectId]: !current[projectId] }))

  const empty = !loading && plain.length === 0 && visibleProjects.length === 0

  return (
    <aside
      data-testid="session-sidebar"
      style={width ? { width } : undefined}
      className="flex h-full w-[236px] shrink-0 flex-col border-r border-line bg-surface-2"
    >
      <div className="flex items-center gap-2.5 px-3.5 pb-2.5 pt-3.5">
        <span
          className="flex h-7 w-7 items-center justify-center rounded-[7px] bg-accent font-brand text-[12px] font-semibold text-white"
          aria-hidden="true"
        >
          Z
        </span>
        <span className="font-brand text-15 font-semibold tracking-tight text-ink">ZPortico</span>
        <span className="ml-auto text-[10.5px] text-ink-3">v{APP_VERSION}</span>
      </div>

      <div className="flex gap-1.5 px-3 pb-2.5">
        <button
          type="button"
          onClick={onCreate}
          className="flex h-[30px] flex-1 items-center justify-center gap-1.5 rounded-[var(--radius-control)] bg-[#16181d] text-13 font-medium text-white transition-colors duration-150 hover:bg-[#26292e]"
        >
          <PlusIcon className="h-3.5 w-3.5" />
          新建会话
        </button>
        <button
          type="button"
          onClick={onCreateProject}
          aria-label="新建项目"
          title="新建项目"
          className="flex h-[30px] w-9 items-center justify-center rounded-[var(--radius-control)] border border-line-strong bg-surface text-ink-2 hover:bg-surface-2"
        >
          <PlusIcon className="h-3.5 w-3.5" />
        </button>
      </div>

      {graphModels.length > 0 && onGraphModelChange ? (
        <div className="px-3 pb-2">
          <label className="mb-1 block text-[10.5px] text-ink-3" htmlFor="graph-model-select">
            新会话图模型
          </label>
          <select
            id="graph-model-select"
            value={graphModelId}
            onChange={(event) => onGraphModelChange(event.target.value)}
            className="h-[30px] w-full rounded-[var(--radius-control)] border border-line-strong bg-surface px-2 text-12 text-ink-2"
            aria-label="新会话图模型"
          >
            <option value="">无图（普通对话）</option>
            {graphModels.map((model) => (
              <option key={model.id} value={model.id}>
                {model.name || model.id}
              </option>
            ))}
          </select>
        </div>
      ) : null}

      <div className="px-3 pb-2">
        <input
          type="search"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="搜索会话或项目…"
          aria-label="搜索会话或项目"
          className="h-7 w-full rounded-[7px] border border-line-strong bg-surface px-2.5 text-13 text-ink placeholder:text-ink-3 focus:outline-none"
        />
      </div>

      <nav className="flex-1 overflow-y-auto px-2 pb-3" aria-label="会话与项目列表">
        {loading && <p className="px-2 py-2 text-13 text-ink-3">加载中…</p>}
        {empty && (
          <p className="px-2 py-2 text-13 text-ink-3">
            {sessions.length === 0 && projects.length === 0 ? '还没有会话' : '没有匹配的会话'}
          </p>
        )}

        {visibleProjects.length > 0 ? (
          <div className="mb-2">
            <p className="px-2 pb-1 pt-1 text-[10.5px] font-medium uppercase tracking-wide text-ink-3">
              项目
            </p>
            {visibleProjects.map(({ project, items }) => {
              const open = !collapsed[project.id]
              return (
                <div key={project.id} className="mb-0.5">
                  <div className="group flex h-8 items-center gap-1 rounded-[7px] px-2 hover:bg-surface">
                    <button
                      type="button"
                      onClick={() => toggle(project.id)}
                      aria-expanded={open}
                      className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
                    >
                      <ChevronIcon
                        className={`h-3 w-3 shrink-0 text-ink-3 transition-transform duration-150 ${
                          open ? 'rotate-90' : ''
                        }`}
                      />
                      <span className="truncate text-13 font-medium text-ink">{project.name}</span>
                      <span className="tnum shrink-0 text-[10.5px] text-ink-3">
                        {project.session_count}
                      </span>
                    </button>
                    <button
                      type="button"
                      onClick={() => onEditProjectAgents(project)}
                      aria-label={`编辑项目 ${project.name} 的 Agent 配置`}
                      title="项目 Agent 配置（AGENTS.md，保存后下一轮生效）"
                      className="shrink-0 rounded p-1 text-ink-3 hover:text-ink"
                    >
                      <FileText className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => onEditProjectSandbox(project)}
                      aria-label={`设置项目 ${project.name} 的沙箱权限`}
                      title="项目沙箱权限（只能比全局更严，保存后下一轮工具调用生效）"
                      className="shrink-0 rounded p-1 text-ink-3 hover:text-ink"
                    >
                      <ShieldCheck className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => onEditProjectTokens(project)}
                      aria-label={`设置项目 ${project.name} 的工作令牌`}
                      title="项目工作令牌（项目下会话实时继承）"
                      className="shrink-0 rounded p-1 text-ink-3 hover:text-ink"
                    >
                      <KeyRound className="h-3.5 w-3.5" />
                    </button>
                    <button
                      type="button"
                      onClick={() => void syncProject(project.id)}
                      disabled={syncingProject !== null}
                      aria-label={`同步项目 ${project.name} 的代码`}
                      title="从远端同步项目代码（服务端执行；已有会话 worktree 不变）"
                      className="shrink-0 rounded p-1 text-ink-3 hover:text-ink disabled:opacity-40"
                    >
                      <RefreshCw
                        className={`h-3.5 w-3.5 ${syncingProject === project.id ? 'animate-spin' : ''}`}
                      />
                    </button>
                    <button
                      type="button"
                      onClick={() => onCreateInProject(project.id)}
                      aria-label={`在项目 ${project.name} 中新建对话`}
                      title="在项目中新建对话"
                      className="shrink-0 rounded p-1 text-ink-3 hover:text-ink"
                    >
                      <PlusIcon className="h-3.5 w-3.5" />
                    </button>
                  </div>
                  {open ? (
                    <ul className="mt-0.5 space-y-0.5 border-l border-line pl-1.5">
                      {items.length > 0 ? (
                        items.map((session) => (
                          <SessionRow
                            key={session.id}
                            session={session}
                            indented
                            active={session.id === activeId}
                            onSelect={onSelect}
                            onDelete={onDelete}
                            onRename={onRename}
                          />
                        ))
                      ) : (
                        <li className="px-2 py-1 text-[11px] text-ink-3">暂无对话</li>
                      )}
                    </ul>
                  ) : null}
                </div>
              )
            })}
          </div>
        ) : null}

        {plain.length > 0 || visibleProjects.length === 0 ? (
          <div>
            {visibleProjects.length > 0 ? (
              <p className="px-2 pb-1 pt-1 text-[10.5px] font-medium uppercase tracking-wide text-ink-3">
                对话
              </p>
            ) : null}
            <ul className="space-y-0.5">
              {plain.map((session) => (
                <SessionRow
                  key={session.id}
                  session={session}
                  active={session.id === activeId}
                  onSelect={onSelect}
                  onDelete={onDelete}
                  onRename={onRename}
                />
              ))}
            </ul>
          </div>
        ) : null}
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
        {onOpenGraphModels ? (
          <button
            type="button"
            onClick={onOpenGraphModels}
            aria-label="图模型"
            title="图模型"
            className="flex h-9 items-center justify-center rounded-[8px] px-2 text-[11.5px] text-ink-2 hover:bg-surface hover:text-ink"
          >
            图模型
          </button>
        ) : null}
        <span
          className="ml-auto max-w-[110px] truncate text-[11px] text-ink-3"
          title={workspaceLabel ?? ''}
        >
          {workspaceLabel ?? '未选择工作区'}
        </span>
      </div>
    </aside>
  )
}
