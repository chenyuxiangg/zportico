import { useEffect, useRef, useState } from 'react'
import { FileText, KeyRound, MoreHorizontal, Package, Plus, RefreshCw, ShieldCheck } from 'lucide-react'

import type { Project } from '../../api/types'

interface ProjectMenuProps {
  project: Project
  onEditAgents: () => void
  onEditSandbox: () => void
  onEditEnv: () => void
  onEditTokens: () => void
  onSync: () => void
  syncing: boolean
  onCreateInProject: () => void
}

/**
 * 项目行右侧的「⋯」菜单。
 *
 * 之前五个纯图标按钮常驻在项目名右侧（手机上尤其挤），既占宽度又靠 title
 * 猜功能。收进带文字的菜单后，项目名有完整宽度，动作也可以一眼读懂。
 */
export function ProjectMenu({
  project,
  onEditAgents,
  onEditSandbox,
  onEditEnv,
  onEditTokens,
  onSync,
  syncing,
  onCreateInProject,
}: ProjectMenuProps) {
  const [open, setOpen] = useState(false)
  const rootRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    if (!open) return
    const onPointerDown = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false)
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('mousedown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [open])

  const items = [
    {
      key: 'new',
      label: '在项目中新建对话',
      icon: Plus,
      run: onCreateInProject,
    },
    {
      key: 'agents',
      label: 'Agent 配置（AGENTS.md）',
      icon: FileText,
      run: onEditAgents,
    },
    {
      key: 'sandbox',
      label: '沙箱权限',
      icon: ShieldCheck,
      run: onEditSandbox,
    },
    {
      key: 'env',
      label: '共享环境',
      icon: Package,
      run: onEditEnv,
    },
    {
      key: 'tokens',
      label: '工作令牌',
      icon: KeyRound,
      run: onEditTokens,
    },
    {
      key: 'sync',
      label: syncing ? '正在同步代码…' : '同步项目代码',
      icon: RefreshCw,
      run: onSync,
      disabled: syncing,
    },
  ]

  return (
    <div className="relative shrink-0" ref={rootRef}>
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`项目 ${project.name} 的操作`}
        title="项目操作"
        className="flex h-11 w-11 items-center justify-center rounded text-ink-3 hover:bg-surface hover:text-ink md:h-8 md:w-8"
      >
        <MoreHorizontal className="h-4 w-4" aria-hidden="true" />
      </button>
      {open ? (
        <div
          role="menu"
          aria-label={`项目 ${project.name} 的操作`}
          className="absolute right-0 top-full z-40 mt-1 w-52 overflow-hidden rounded-[10px] border border-line bg-surface py-1 shadow-pop"
        >
          {items.map((item) => {
            const Icon = item.icon
            return (
              <button
                key={item.key}
                type="button"
                role="menuitem"
                disabled={item.disabled}
                onClick={() => {
                  setOpen(false)
                  item.run()
                }}
                className="flex w-full items-center gap-2 px-3 py-2 text-left text-13 text-ink-2 hover:bg-surface-2 disabled:opacity-50"
              >
                <Icon
                  className={`h-3.5 w-3.5 shrink-0 ${item.key === 'sync' && syncing ? 'animate-spin' : ''}`}
                  aria-hidden="true"
                />
                {item.label}
              </button>
            )
          })}
        </div>
      ) : null}
    </div>
  )
}
