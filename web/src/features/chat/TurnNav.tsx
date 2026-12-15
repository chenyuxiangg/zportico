import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ChevronDown, ChevronUp, List } from 'lucide-react'

import { formatTime } from '../../lib/format'
import { useMediaQuery } from '../../lib/useMediaQuery'
import { isTypingTarget, neighbourTurnId } from './turnScroll'
import { turnStatusLabel, type TurnEntry } from './turnIndex'

export interface TurnNavProps {
  /** 轮次索引（与消息分隔线同一份）。 */
  turns: TurnEntry[]
  /** 当前正在读的轮。 */
  activeTurnId: string | null
  /** 跳到某一轮。 */
  onJumpTurn: (turnId: string) => void
  /** 回到最新一轮。 */
  onJumpLatest: () => void
  /** 手机：用底部抽屉而不是浮层。 */
  mobile?: boolean
  /** 消息被分页截断（早期轮次不在列表里）。 */
  truncated?: boolean
}

const ROW_HEIGHT = 44

/** 轮次列表的搜索框阈值：超过这么多轮才出搜索。 */
const SEARCH_THRESHOLD = 8

/** 状态点：只有异常状态才用颜色，正常轮保持中性。 */
function statusTone(status: string): string {
  if (status === 'failed') return 'text-bad'
  if (
    status === 'stopped' ||
    status === 'cancelled' ||
    status === 'interrupted' ||
    status === 'stalled'
  ) {
    return 'text-warn'
  }
  if (status === 'streaming') return 'text-accent'
  return 'text-ink-3'
}

/**
 * 顶栏轮次导航：`第 7 / 24 轮 ▾` 计数器 + 上下轮按钮 + 轮次列表。
 *
 * 桌面出浮层；手机出底部抽屉。键盘：↑↓ 选择、Enter 跳、Esc 关；
 * `Alt+↑/↓` 上下轮，`gg` 到第一轮，`G` 到最新（输入框里不抢键）。
 */
export function TurnNav({
  turns,
  activeTurnId,
  onJumpTurn,
  onJumpLatest,
  mobile = false,
  truncated = false,
}: TurnNavProps) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const triggerRef = useRef<HTMLButtonElement | null>(null)
  const panelRef = useRef<HTMLDivElement | null>(null)
  const rowRefs = useRef<(HTMLButtonElement | null)[]>([])
  const searchRef = useRef<HTMLInputElement | null>(null)
  // 顶栏可用宽度的三档（hook 必须无条件调用，mobile 只影响取值）
  const narrow = useMediaQuery('(max-width: 1023px)')
  const tighter = useMediaQuery('(max-width: 899px)')
  const tightest = useMediaQuery('(max-width: 819px)')
  /** <1024px：只留胶囊，上/下一轮让给键盘与列表，避免顶栏挤爆。 */
  const showStepButtons = !mobile && !narrow
  /** 820–899px：一行放不下带数字的胶囊，退成图标按钮（数字仍在 title 与播报里）。 */
  const iconOnly = !mobile && tighter
  /** 768–819px：顶栏一行连图标都放不下（tab 与设置已占满），只留 Alt+↑/↓ 与读屏播报。 */
  const hidden = !mobile && tightest

  const total = turns.length
  const currentIndex = useMemo(
    () => turns.findIndex((turn) => turn.turnId === activeTurnId),
    [turns, activeTurnId],
  )
  const current = currentIndex >= 0 ? turns[currentIndex] : turns[total - 1]
  const displayIndex = current ? current.index : 0

  const filtered = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return turns
    return turns.filter(
      (turn) =>
        turn.firstUserText.toLowerCase().includes(keyword) ||
        String(turn.index) === keyword ||
        `第${turn.index}轮`.includes(keyword),
    )
  }, [turns, query])

  const [highlight, setHighlight] = useState(0)
  const showSearch = total > SEARCH_THRESHOLD

  const close = useCallback((restoreFocus = true) => {
    setOpen(false)
    setQuery('')
    if (restoreFocus) triggerRef.current?.focus()
  }, [])

  const jump = useCallback(
    (turnId: string | null) => {
      if (!turnId) return
      onJumpTurn(turnId)
      close()
    },
    [onJumpTurn, close],
  )

  // 打开时定位到当前轮并聚焦（桌面聚焦搜索框，手机聚焦列表）
  useEffect(() => {
    if (!open) return
    setQuery('')
    const index = Math.max(0, filtered.findIndex((turn) => turn.turnId === activeTurnId))
    setHighlight(index)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])

  // 打开后把焦点放进面板：有搜索框就进搜索框，否则进列表容器
  // （容器可聚焦，方向键和 Esc 才有人接）
  useEffect(() => {
    if (!open) return
    if (showSearch && !mobile) searchRef.current?.focus()
    else panelRef.current?.focus()
  }, [open, showSearch, mobile])

  // 高亮行滚进可视区
  useEffect(() => {
    if (!open) return
    rowRefs.current[highlight]?.scrollIntoView({ block: 'nearest' })
  }, [open, highlight])

  // 点外部 / Esc 关闭；Esc 与外部点击都不抢焦点（手机抽屉关闭时还焦点给胶囊）
  useEffect(() => {
    if (!open) return
    const onPointerDown = (event: MouseEvent) => {
      const target = event.target as Node
      if (panelRef.current?.contains(target) || triggerRef.current?.contains(target)) return
      setOpen(false)
      setQuery('')
    }
    document.addEventListener('mousedown', onPointerDown)
    return () => document.removeEventListener('mousedown', onPointerDown)
  }, [open])

  // 全局快捷键：Alt+↑/↓ 上下轮、gg 到第一轮、G 到最新
  const lastGRef = useRef(0)
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return
      if (event.key === 'Escape' && open) {
        event.preventDefault()
        close()
        return
      }
      if (open) return
      if (isTypingTarget(event.target)) return
      if (event.altKey && (event.key === 'ArrowUp' || event.key === 'ArrowDown')) {
        const direction = event.key === 'ArrowUp' ? -1 : 1
        const target = neighbourTurnId(turns, activeTurnId, direction)
        if (!target) return
        event.preventDefault()
        onJumpTurn(target)
        return
      }
      if (event.ctrlKey || event.metaKey || event.altKey) return
      if (event.key === 'G' && event.shiftKey) {
        event.preventDefault()
        onJumpLatest()
        return
      }
      if (event.key === 'g' && !event.shiftKey) {
        const now = Date.now()
        if (now - lastGRef.current < 800) {
          lastGRef.current = 0
          if (turns[0]) {
            event.preventDefault()
            onJumpTurn(turns[0].turnId)
          }
        } else {
          lastGRef.current = now
        }
      }
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [activeTurnId, close, onJumpLatest, onJumpTurn, open, turns])

  if (total === 0) return null

  const announce = current
    ? `第 ${current.index} 轮，共 ${total} 轮${current.live ? '，正在生成' : ''}`
    : ''

  const prevId = neighbourTurnId(turns, current?.turnId ?? null, -1)
  const nextId = neighbourTurnId(turns, current?.turnId ?? null, 1)

  const onPanelKeyDown = (event: React.KeyboardEvent) => {
    if (event.key === 'Escape') {
      event.preventDefault()
      close()
      return
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault()
      const delta = event.key === 'ArrowDown' ? 1 : -1
      setHighlight((index) => Math.min(Math.max(index + delta, 0), Math.max(filtered.length - 1, 0)))
      return
    }
    if (event.key === 'Enter') {
      event.preventDefault()
      jump(filtered[highlight]?.turnId ?? null)
    }
  }

  const rows = filtered.map((turn, index) => {
    const selected = turn.turnId === current?.turnId
    return (
      <button
        key={turn.turnId}
        ref={(node) => {
          rowRefs.current[index] = node
        }}
        type="button"
        role="menuitem"
        tabIndex={-1}
        onClick={() => jump(turn.turnId)}
        onMouseEnter={() => setHighlight(index)}
        style={{ minHeight: ROW_HEIGHT }}
        className={`flex w-full items-center gap-2 px-3 py-1.5 text-left text-13 ${
          index === highlight ? 'bg-surface-2' : ''
        } ${selected ? 'font-medium text-ink' : 'text-ink-2'}`}
      >
        <span className="tnum w-12 shrink-0 text-ink-3">第 {turn.index} 轮</span>
        <span className="min-w-0 flex-1 truncate">
          {turn.firstUserText || (turn.live ? '正在生成…' : '（无文本）')}
        </span>
        <span className={`shrink-0 text-[11px] ${statusTone(turn.status)}`}>
          {turn.live ? '生成中' : turnStatusLabel(turn.status)}
        </span>
        <span
          className="tnum w-14 shrink-0 truncate text-right text-[11px] text-ink-3"
          title={turn.createdAt}
        >
          {formatTime(turn.createdAt)}
        </span>
      </button>
    )
  })

  const panel = (
    <div
      ref={panelRef}
      role="menu"
      aria-label="轮次列表"
      tabIndex={-1}
      onKeyDown={onPanelKeyDown}
      className={
        mobile
          ? 'pointer-events-auto flex max-h-[70vh] w-full flex-col overflow-hidden rounded-t-[14px] border-t border-line bg-surface shadow-[var(--shadow-pop)]'
          : 'pointer-events-auto flex max-h-[380px] w-[340px] max-w-[calc(100vw-16px)] flex-col overflow-hidden rounded-[12px] border border-line bg-surface shadow-[var(--shadow-pop)]'
      }
    >
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-line px-3 py-2">
        <span className="text-13 font-medium text-ink">共 {total} 轮</span>
        <button
          type="button"
          role="menuitem"
          onClick={() => {
            onJumpLatest()
            close()
          }}
          className="rounded-[7px] px-2 py-1 text-13 text-accent hover:bg-surface-2"
        >
          跳到最新
        </button>
      </div>

      {showSearch ? (
        <div className="shrink-0 border-b border-line px-3 py-2">
          <input
            ref={searchRef}
            value={query}
            onChange={(event) => {
              setQuery(event.target.value)
              setHighlight(0)
            }}
            placeholder="搜索轮次内容…"
            aria-label="搜索轮次"
            className={`w-full rounded-[7px] border border-line bg-surface-2 px-2 py-1.5 text-ink outline-none focus:border-accent ${
              mobile ? 'text-16' : 'text-13'
            }`}
          />
        </div>
      ) : null}

      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        {rows.length > 0 ? (
          rows
        ) : (
          <p className="px-3 py-6 text-center text-13 text-ink-3">没有匹配的轮次</p>
        )}
      </div>

      {truncated ? (
        <p className="shrink-0 border-t border-line bg-surface-2 px-3 py-2 text-[11px] text-ink-3">
          只列出最近加载的轮次，更早的轮次还没取回。
        </p>
      ) : null}

      {mobile ? <div className="shrink-0 pb-[env(safe-area-inset-bottom)]" /> : null}
    </div>
  )

  return (
    <div className="relative flex shrink-0 items-center gap-1">
      {/* 跳转后播报当前位置（读屏用户看不到滚动） */}
      <span role="status" aria-live="polite" className="sr-only">
        {announce}
      </span>

      {showStepButtons ? (
        <button
          type="button"
          onClick={() => prevId && onJumpTurn(prevId)}
          disabled={!prevId}
          aria-label="上一轮"
          title="上一轮（Alt+↑）"
          className="flex h-9 w-9 items-center justify-center rounded-[8px] text-ink-3 hover:bg-surface-2 hover:text-ink disabled:opacity-40 disabled:hover:bg-transparent"
        >
          <ChevronUp className="h-[18px] w-[18px]" strokeWidth={1.6} aria-hidden="true" />
        </button>
      ) : null}

      {hidden ? null : (
        <button
          ref={triggerRef}
          type="button"
          onClick={() => setOpen((value) => !value)}
          aria-haspopup="menu"
          aria-expanded={open}
          aria-label={`当前第 ${displayIndex} 轮，共 ${total} 轮，打开轮次列表`}
          aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown"
          title={`第 ${displayIndex} / ${total} 轮`}
          className={`tnum flex shrink-0 items-center gap-1 rounded-[8px] border border-line text-13 text-ink-2 hover:bg-surface-2 hover:text-ink ${
            mobile ? 'h-11 px-2' : iconOnly ? 'h-9 w-8 justify-center' : 'h-9 px-2'
          }`}
        >
          {iconOnly ? null : (
            <span className="whitespace-nowrap">
              {mobile ? `${displayIndex}/${total} 轮` : `第 ${displayIndex} / ${total} 轮`}
            </span>
          )}
          {iconOnly ? (
            <List className="h-[18px] w-[18px]" strokeWidth={1.6} aria-hidden="true" />
          ) : (
            <ChevronDown
              className={`h-3.5 w-3.5 shrink-0 transition-transform duration-150 ${open ? 'rotate-180' : ''}`}
              strokeWidth={1.6}
              aria-hidden="true"
            />
          )}
        </button>
      )}

      {showStepButtons ? (
        <button
          type="button"
          onClick={() => nextId && onJumpTurn(nextId)}
          disabled={!nextId}
          aria-label="下一轮"
          title="下一轮（Alt+↓）"
          className="flex h-9 w-9 items-center justify-center rounded-[8px] text-ink-3 hover:bg-surface-2 hover:text-ink disabled:opacity-40 disabled:hover:bg-transparent"
        >
          <ChevronDown className="h-[18px] w-[18px]" strokeWidth={1.6} aria-hidden="true" />
        </button>
      ) : null}

      {open && !mobile ? (
        <div className="absolute top-[calc(100%+6px)] right-0 z-50">{panel}</div>
      ) : null}

      {open && mobile
        ? createPortal(
            <div className="fixed inset-0 z-50 flex flex-col justify-end">
              <button
                type="button"
                aria-label="关闭轮次列表"
                onClick={() => close()}
                className="absolute inset-0 bg-black/30"
              />
              <div className="relative">{panel}</div>
            </div>,
            document.body,
          )
        : null}
    </div>
  )
}
