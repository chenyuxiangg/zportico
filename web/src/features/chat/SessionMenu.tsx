import { useEffect, useRef, useState } from 'react'
import { MoreHorizontal, Pencil, Trash2 } from 'lucide-react'

interface SessionMenuProps {
  title: string
  onRename: () => void
  onDelete: () => void
}

/** 会话行的「⋯」：把重命名/删除从双击与悬停图标变成可读的菜单。 */
export function SessionMenu({ title, onRename, onDelete }: SessionMenuProps) {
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

  return (
    <div className="relative shrink-0" ref={rootRef}>
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`会话 ${title} 的操作`}
        className="flex h-11 w-11 items-center justify-center rounded text-ink-3 opacity-100 hover:bg-surface hover:text-ink md:h-8 md:w-8 [@media(hover:hover)]:opacity-0 [@media(hover:hover)]:group-hover:opacity-100"
      >
        <MoreHorizontal className="h-3.5 w-3.5" aria-hidden="true" />
      </button>
      {open ? (
        <div
          role="menu"
          aria-label={`会话 ${title} 的操作`}
          className="absolute right-0 top-full z-40 mt-1 w-36 overflow-hidden rounded-[10px] border border-line bg-surface py-1 shadow-pop"
        >
          <button
            type="button"
            role="menuitem"
            onClick={() => {
              setOpen(false)
              onRename()
            }}
            className="flex w-full items-center gap-2 px-3 py-2 text-left text-13 text-ink-2 hover:bg-surface-2"
          >
            <Pencil className="h-3.5 w-3.5" aria-hidden="true" />
            重命名
          </button>
          <button
            type="button"
            role="menuitem"
            onClick={() => {
              setOpen(false)
              onDelete()
            }}
            className="flex w-full items-center gap-2 px-3 py-2 text-left text-13 text-bad hover:bg-surface-2"
          >
            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
            删除
          </button>
        </div>
      ) : null}
    </div>
  )
}
