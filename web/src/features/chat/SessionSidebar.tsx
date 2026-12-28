import { useMemo, useState } from 'react'
import { Settings } from 'lucide-react'

import type { GraphModelSummary, Project, Session } from '../../api/types'
import { ChevronIcon, PlusIcon } from '../../components/icons'
import { formatTime } from '../../lib/format'
import { APP_VERSION } from '../../lib/version'
import { ProjectMenu } from './ProjectMenu'
import { SessionMenu } from './SessionMenu'
import { archiveSummary, type ArchiveWeekGroup } from './archiveGroups'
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
  onEditProjectEnv: (project: Project) => void
  onEditProjectTokens: (project: Project) => void
  onDelete: (id: string) => void
  onRename: (id: string, title: string) => void
  onOpenSettings: () => void
  workspaceLabel?: string | null
  graphModels?: GraphModelSummary[]
  graphModelId?: string
  onGraphModelChange?: (id: string) => void
  onOpenGraphModels?: () => void
  /** 搜索关键词（由 ChatPage 持有：q 直接传给服务端，能搜消息内容）。 */
  query?: string
  onQueryChange?: (value: string) => void
  /** 还有更早的会话可以加载。 */
  hasMore?: boolean
  loadingMore?: boolean
  onLoadMore?: () => void
  /**
   * 归档：**周（第一层）→ 项目（第二层）→ 会话（第三层）**，都是系统按周建的目录。
   * 归档会话不在 `sessions` 里，由 ChatPage 单独拉取后按目录分好组传进来。
   */
  archiveGroups?: ArchiveWeekGroup[]
  archiveLoading?: boolean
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
              className="shrink-0 rounded bg-accent-soft px-1 py-px text-11 text-accent"
              aria-label={`分支 ${session.branch}`}
            >
              ⑂
            </span>
          ) : null}
          <span className="tnum shrink-0 text-11 text-ink-3">
            {formatTime(session.updated_at)}
          </span>
        </button>
        )}
        {editing ? null : (
          <SessionMenu
            title={session.title || '未命名会话'}
            onRename={() => {
              setDraft(session.title || '')
              setEditing(true)
            }}
            onDelete={() => onDelete(session.id)}
          />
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
  onEditProjectEnv,
  onEditProjectTokens,
  onDelete,
  onRename,
  onOpenSettings,
  workspaceLabel,
  graphModels = [],
  graphModelId = '',
  onGraphModelChange,
  onOpenGraphModels,
  query = '',
  onQueryChange,
  hasMore = false,
  loadingMore = false,
  onLoadMore,
  archiveGroups = [],
  archiveLoading = false,
}: SessionSidebarProps) {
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
  // 会话已经在服务端按 q 过滤（标题 + 消息内容）；这里只按项目名过滤项目行。

  const plain = useMemo(
    () => sessions.filter((session) => !session.project_id),
    [sessions],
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
          const items = byProject[project.id] ?? []
          return { project, items, nameMatches }
        })
        .filter((entry) => !keyword || entry.nameMatches || entry.items.length > 0),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [projects, byProject, keyword],
  )

  const toggle = (projectId: string) =>
    setCollapsed((current) => ({ ...current, [projectId]: !current[projectId] }))
  // 归档默认收起：活跃会话是主视图，归档只是「翻旧账」的入口。
  const [archiveOpen, setArchiveOpen] = useState(false)
  // 归档里的周/项目默认展开：多数时候是来找某一条旧对话，不该多点两下才看得见会话。
  // 折叠状态按目录 id 记（周目录与项目目录的 id 不会撞）。
  const [archiveCollapsed, setArchiveCollapsed] = useState<Record<string, boolean>>({})
  const toggleArchiveFolder = (folderId: string) =>
    setArchiveCollapsed((current) => ({ ...current, [folderId]: !current[folderId] }))

  const empty =
    !loading &&
    plain.length === 0 &&
    visibleProjects.length === 0 &&
    archiveGroups.length === 0

  return (
    <aside
      data-testid="session-sidebar"
      style={width ? { width } : undefined}
      className="flex h-full w-[236px] shrink-0 flex-col border-r border-line bg-surface-2"
    >
      <div className="flex items-center gap-2.5 px-3.5 pb-2.5 pt-3.5">
        <span
          className="flex h-7 w-7 items-center justify-center rounded-[7px] bg-accent font-brand text-12 font-semibold text-white"
          aria-hidden="true"
        >
          Z
        </span>
        <span className="font-brand text-15 font-semibold tracking-tight text-ink">ZPortico</span>
        <span className="ml-auto text-11 text-ink-3">v{APP_VERSION}</span>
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
          <label className="mb-1 block text-11 text-ink-3" htmlFor="graph-model-select">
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
          onChange={(event) => onQueryChange?.(event.target.value)}
          placeholder="搜索会话、项目或消息…"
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
            <p className="px-2 pb-1 pt-1 text-11 font-medium uppercase tracking-wide text-ink-3">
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
                      <span className="tnum shrink-0 text-11 text-ink-3">
                        {project.session_count}
                      </span>
                    </button>
                    <ProjectMenu
                      project={project}
                      onEditAgents={() => onEditProjectAgents(project)}
                      onEditSandbox={() => onEditProjectSandbox(project)}
                      onEditEnv={() => onEditProjectEnv(project)}
                      onEditTokens={() => onEditProjectTokens(project)}
                      onSync={() => void syncProject(project.id)}
                      syncing={syncingProject !== null}
                      onCreateInProject={() => onCreateInProject(project.id)}
                    />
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
                        <li className="px-2 py-1 text-12 text-ink-3">暂无对话</li>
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
              <p className="px-2 pb-1 pt-1 text-11 font-medium uppercase tracking-wide text-ink-3">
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
        {archiveGroups.length > 0 || archiveLoading ? (
          <div className="mt-2 border-t border-line pt-1">
            <button
              type="button"
              onClick={() => setArchiveOpen((open) => !open)}
              aria-expanded={archiveOpen}
              title={archiveSummary(archiveGroups)}
              className="group flex h-8 w-full items-center gap-1 rounded-[7px] px-2 text-left hover:bg-surface"
            >
              <ChevronIcon
                className={`h-3 w-3 shrink-0 text-ink-3 transition-transform duration-150 ${
                  archiveOpen ? 'rotate-90' : ''
                }`}
              />
              <span className="min-w-0 flex-1 truncate text-13 font-medium text-ink-2">
                归档
              </span>
              <span className="tnum shrink-0 text-11 text-ink-3">
                {archiveLoading
                  ? '…'
                  : archiveGroups.reduce((total, group) => total + group.sessionCount, 0)}
              </span>
            </button>
            {archiveOpen ? (
              <div className="mt-0.5 space-y-0.5">
                {archiveGroups.map(({ folder: week, projects: weekProjects, sessionCount }) => {
                  const weekOpen = !archiveCollapsed[week.id]
                  return (
                    <div key={week.id}>
                      {/* 第一层：周 */}
                      <button
                        type="button"
                        onClick={() => toggleArchiveFolder(week.id)}
                        aria-expanded={weekOpen}
                        title="每周日 23:00（北京时间）自动归档；重新对话后回到活跃列表"
                        className="flex h-7 w-full items-center gap-1 rounded-[7px] px-2 text-left hover:bg-surface"
                      >
                        <ChevronIcon
                          className={`h-3 w-3 shrink-0 text-ink-3 transition-transform duration-150 ${
                            weekOpen ? 'rotate-90' : ''
                          }`}
                        />
                        <span className="min-w-0 flex-1 truncate text-12 font-medium text-ink-2">
                          {week.label}
                        </span>
                        <span className="tnum shrink-0 text-11 text-ink-3">{sessionCount}</span>
                      </button>
                      {weekOpen ? (
                        <div className="space-y-0.5 border-l border-line pl-1.5">
                          {weekProjects.map(({ folder: projectFolder, sessions: items }) => {
                            const projectOpen = !archiveCollapsed[projectFolder.id]
                            return (
                              <div key={projectFolder.id}>
                                {/* 第二层：项目（普通对话也算一个桶） */}
                                <button
                                  type="button"
                                  onClick={() => toggleArchiveFolder(projectFolder.id)}
                                  aria-expanded={projectOpen}
                                  className="flex h-7 w-full items-center gap-1 rounded-[7px] px-1.5 text-left hover:bg-surface"
                                >
                                  <ChevronIcon
                                    className={`h-2.5 w-2.5 shrink-0 text-ink-3 transition-transform duration-150 ${
                                      projectOpen ? 'rotate-90' : ''
                                    }`}
                                  />
                                  <span
                                    className={`min-w-0 flex-1 truncate text-12 ${
                                      projectFolder.scope ? 'text-ink-2' : 'text-ink-3'
                                    }`}
                                  >
                                    {projectFolder.label}
                                  </span>
                                  <span className="tnum shrink-0 text-11 text-ink-3">
                                    {items.length}
                                  </span>
                                </button>
                                {projectOpen ? (
                                  // 第三层：会话
                                  <ul className="space-y-0.5 border-l border-line pl-1.5">
                                    {items.map((session) => (
                                      <SessionRow
                                        key={session.id}
                                        session={session}
                                        indented
                                        active={session.id === activeId}
                                        onSelect={onSelect}
                                        onDelete={onDelete}
                                        onRename={onRename}
                                      />
                                    ))}
                                  </ul>
                                ) : null}
                              </div>
                            )
                          })}
                        </div>
                      ) : null}
                    </div>
                  )
                })}
                {archiveGroups.length === 0 && !archiveLoading ? (
                  <p className="px-2 py-1 text-12 text-ink-3">暂无归档会话</p>
                ) : null}
              </div>
            ) : null}
          </div>
        ) : null}
        {hasMore ? (
          <button
            type="button"
            disabled={loadingMore}
            onClick={() => onLoadMore?.()}
            className="mt-1 flex h-8 w-full items-center justify-center rounded-[7px] text-12 text-ink-3 hover:bg-surface hover:text-ink disabled:opacity-50"
          >
            {loadingMore ? '正在加载…' : '加载更多会话'}
          </button>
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
            className="flex h-9 items-center justify-center rounded-[8px] px-2 text-12 text-ink-2 hover:bg-surface hover:text-ink"
          >
            图模型
          </button>
        ) : null}
        <span
          className="ml-auto max-w-[110px] truncate text-12 text-ink-3"
          title={workspaceLabel ?? ''}
        >
          {workspaceLabel ?? '未选择工作区'}
        </span>
      </div>
    </aside>
  )
}
