import type { CatalogResponse, ModelsResponse } from '../../api/types'
import { MenuIcon } from '../../components/icons'
import { ModelPicker } from './ModelPicker'

export type MainView = 'chat' | 'events' | 'usage'

interface TopBarProps {
  title: string
  branch?: string | null
  worktreeStatus?: string
  models: ModelsResponse | undefined
  catalog: CatalogResponse | undefined
  model: string | null
  onModelChange: (model: string) => void
  view: MainView
  onViewChange: (view: MainView) => void
  sidebarOpen: boolean
  onToggleSidebar: () => void
  onOpenSettings: () => void
}

const VIEWS: { key: MainView; label: string }[] = [
  { key: 'chat', label: '对话' },
  { key: 'events', label: '轨迹' },
  { key: 'usage', label: '用量' },
]

/** 顶栏（v2）：标题 + 分支 + 模型 + 三个视图 tab + 设置，其余次要项收进视图内。 */
export function TopBar({
  title,
  branch,
  worktreeStatus,
  models,
  catalog,
  model,
  onModelChange,
  view,
  onViewChange,
  sidebarOpen,
  onToggleSidebar,
  onOpenSettings,
}: TopBarProps) {
  return (
    <header className="flex h-12 shrink-0 items-center gap-2 border-b border-line bg-surface px-3">
      <button
        type="button"
        onClick={onToggleSidebar}
        aria-label={sidebarOpen ? '收起会话列表' : '展开会话列表'}
        aria-expanded={sidebarOpen}
        className="rounded p-1.5 text-ink-3 hover:bg-surface-2 hover:text-ink"
      >
        <MenuIcon />
      </button>
      <h1 className="max-w-[34%] truncate text-15 font-semibold text-ink">{title}</h1>
      {branch ? (
        <span
          className="shrink-0 rounded-md border border-[color-mix(in_srgb,var(--ade-accent)_22%,transparent)] bg-accent-soft px-1.5 py-0.5 font-mono text-[11px] text-accent"
          title={`worktree 分支 ${branch}`}
        >
          {branch}
        </span>
      ) : null}
      {worktreeStatus === 'degraded' ? (
        <span className="shrink-0 text-[11px] text-warn" title="worktree 创建失败，已降级为目录工作区">
          目录工作区
        </span>
      ) : null}

      <div className="ml-auto flex items-center gap-2">
        <ModelPicker models={models} catalog={catalog} value={model} onChange={onModelChange} />
        <nav className="flex items-center gap-0.5" aria-label="主视图">
          {VIEWS.map((item) => (
            <button
              key={item.key}
              type="button"
              onClick={() => onViewChange(item.key)}
              aria-pressed={view === item.key}
              className={`h-7 rounded-[7px] px-2.5 text-13 transition-colors duration-150 ${
                view === item.key
                  ? 'bg-[color-mix(in_srgb,var(--ade-ink)_7%,transparent)] font-medium text-ink'
                  : 'text-ink-2 hover:bg-surface-2'
              }`}
            >
              {item.label}
            </button>
          ))}
        </nav>
        <button
          type="button"
          onClick={onOpenSettings}
          aria-label="设置"
          title="设置"
          className="rounded p-1.5 text-ink-3 hover:bg-surface-2 hover:text-ink"
        >
          ⚙
        </button>
      </div>
    </header>
  )
}
