import { PanelRightClose, PanelRightOpen, Settings, ShieldCheck } from 'lucide-react'

import type { ReactNode } from 'react'

import { MenuIcon } from '../../components/icons'

export type MainView = 'chat' | 'events' | 'usage'

interface TopBarProps {
  title: string
  branch?: string | null
  worktreeStatus?: string
  view: MainView
  onViewChange: (view: MainView) => void
  sidebarOpen: boolean
  onToggleSidebar: () => void
  /** 右栏（文件/Worktree）是否展开；只在桌面端渲染对应按钮。 */
  panelOpen: boolean
  onTogglePanel: () => void
  onOpenSettings: () => void
  /** 打开会话授权面板（工作令牌）。 */
  onOpenAuthz?: () => void
  /** 手机端：打开右栏（文件/Worktree）抽屉。 */
  mobile?: boolean
  onOpenPanel?: () => void
  /** 轮次导航（只在对话视图显示；由 ChatPage 组装，避免把轮次状态塞进顶栏）。 */
  turnNav?: ReactNode
  /** 跨会话待办入口（PendingCenter）。 */
  pendingCenter?: ReactNode
  /** 没有工作区时不显示文件栏开关（否则点了也只看到空面板）。 */
  panelAvailable?: boolean
}

const VIEWS: { key: MainView; label: string }[] = [
  { key: 'chat', label: '对话' },
  { key: 'events', label: '轨迹' },
  { key: 'usage', label: '用量' },
]

function Tabs({
  view,
  onViewChange,
  className = '',
}: {
  view: MainView
  onViewChange: (view: MainView) => void
  className?: string
}) {
  return (
    <nav className={`flex items-center gap-0.5 ${className}`} aria-label="主视图">
      {VIEWS.map((item) => (
        <button
          key={item.key}
          type="button"
          onClick={() => onViewChange(item.key)}
          aria-pressed={view === item.key}
          className={`h-7 shrink-0 rounded-[7px] px-2.5 text-13 whitespace-nowrap transition-colors duration-150 ${
            view === item.key
              ? 'bg-[color-mix(in_srgb,var(--ade-ink)_7%,transparent)] font-medium text-ink'
              : 'text-ink-2 hover:bg-surface-2'
          }`}
        >
          {item.label}
        </button>
      ))}
    </nav>
  )
}

/** 顶栏（v2）：桌面一行；手机两行（标题行 + 分支与视图 tab 行），避免横向溢出。 */
export function TopBar({
  title,
  branch,
  worktreeStatus,
  view,
  onViewChange,
  sidebarOpen,
  onToggleSidebar,
  panelOpen,
  onTogglePanel,
  onOpenSettings,
  onOpenAuthz,
  mobile = false,
  onOpenPanel,
  turnNav,
  pendingCenter,
  panelAvailable = true,
}: TopBarProps) {
  const branchChip = branch ? (
    <span
      className="max-w-[42%] shrink-0 truncate rounded-md border border-[color-mix(in_srgb,var(--ade-accent)_22%,transparent)] bg-accent-soft px-1.5 py-0.5 font-mono text-12 text-accent"
      title={`worktree 分支 ${branch}`}
    >
      {branch}
    </span>
  ) : null

  return (
    <header className="shrink-0 border-b border-line bg-surface">
      <div className="flex h-12 items-center gap-2 px-3">
        <button
          type="button"
          onClick={onToggleSidebar}
          aria-label={sidebarOpen ? '收起会话列表' : '展开会话列表'}
          aria-expanded={sidebarOpen}
          className="flex h-11 w-11 shrink-0 items-center justify-center rounded-[8px] text-ink-3 hover:bg-surface-2 hover:text-ink md:h-9 md:w-9"
        >
          <MenuIcon />
        </button>
        <h1 className="min-w-0 flex-1 truncate text-15 font-semibold text-ink">{title}</h1>
        {mobile ? null : branchChip}
        {worktreeStatus === 'degraded' ? (
          <span className="shrink-0 text-12 text-warn" title="worktree 创建失败，已降级为目录工作区">
            目录工作区
          </span>
        ) : null}
        <div className="ml-auto flex shrink-0 items-center gap-2">
          {turnNav}
          {pendingCenter}
          {mobile ? null : <Tabs view={view} onViewChange={onViewChange} />}
          {mobile && panelAvailable ? (
            onOpenPanel ? (
              <button
                type="button"
                onClick={onOpenPanel}
                aria-label="打开文件与 Worktree"
                title="文件与 Worktree"
                className="flex h-11 w-11 items-center justify-center rounded-[8px] text-ink-3 hover:bg-surface-2 hover:text-ink"
              >
                <PanelRightOpen className="h-[20px] w-[20px]" strokeWidth={1.5} aria-hidden="true" />
              </button>
            ) : null
          ) : !mobile && panelAvailable ? (
            <button
              type="button"
              onClick={onTogglePanel}
              aria-label={panelOpen ? '收起文件栏' : '展开文件栏'}
              aria-expanded={panelOpen}
              title={panelOpen ? '收起文件栏' : '展开文件栏'}
              className="flex h-9 w-9 items-center justify-center rounded-[8px] text-ink-3 hover:bg-surface-2 hover:text-ink"
            >
              {panelOpen ? (
                <PanelRightClose className="h-[20px] w-[20px]" strokeWidth={1.5} aria-hidden="true" />
              ) : (
                <PanelRightOpen className="h-[20px] w-[20px]" strokeWidth={1.5} aria-hidden="true" />
              )}
            </button>
          ) : null}
          {onOpenAuthz ? (
            <button
              type="button"
              onClick={onOpenAuthz}
              aria-label="会话授权"
              title="会话授权（工作令牌）"
              className="flex h-11 w-11 items-center justify-center rounded-[8px] text-ink-3 hover:bg-surface-2 hover:text-ink md:h-9 md:w-9"
            >
              <ShieldCheck className="h-[20px] w-[20px]" strokeWidth={1.5} aria-hidden="true" />
            </button>
          ) : null}
          <button
            type="button"
            onClick={onOpenSettings}
            aria-label="设置"
            title="设置"
            className="flex h-11 w-11 items-center justify-center rounded-[8px] text-ink-3 hover:bg-surface-2 hover:text-ink md:h-9 md:w-9"
          >
            <Settings className="h-[20px] w-[20px]" strokeWidth={1.6} aria-hidden="true" />
          </button>
        </div>
      </div>
      {mobile ? (
        <div className="flex items-center gap-2 px-3 pb-1.5">
          {branchChip}
          <Tabs view={view} onViewChange={onViewChange} className="ml-auto" />
        </div>
      ) : null}
    </header>
  )
}
