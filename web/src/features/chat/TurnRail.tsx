import { useMemo, useState } from 'react'

import { formatTime } from '../../lib/format'
import { turnStatusLabel, type TurnEntry } from './turnIndex'

interface TurnRailProps {
  turns: TurnEntry[]
  /** 当前正在读的轮。 */
  activeTurnId: string | null
  onJumpTurn: (turnId: string) => void
}

/** 轨道最多画这么多刻度；更多时按比例抽样（浮层/列表里仍有全部轮次）。 */
const MAX_TICKS = 40

/** 抽样：始终保留首轮、末轮与当前轮，其余等距取。 */
function sampleTurns(turns: TurnEntry[], activeTurnId: string | null): TurnEntry[] {
  if (turns.length <= MAX_TICKS) return turns
  const keep = new Set<string>()
  keep.add(turns[0].turnId)
  keep.add(turns[turns.length - 1].turnId)
  if (activeTurnId) keep.add(activeTurnId)
  const step = (turns.length - 1) / (MAX_TICKS - keep.size)
  for (let i = 0; i < MAX_TICKS - keep.size; i += 1) {
    keep.add(turns[Math.round(i * step)].turnId)
  }
  return turns.filter((turn) => keep.has(turn.turnId))
}

/** 刻度颜色：当前轮实心强调色，失败轮警示，其余中性。 */
function tickTone(turn: TurnEntry, active: boolean): string {
  if (active) return 'bg-accent'
  if (turn.status === 'failed') return 'bg-bad'
  if (
    turn.status === 'stopped' ||
    turn.status === 'cancelled' ||
    turn.status === 'interrupted' ||
    turn.status === 'stalled'
  ) {
    return 'bg-warn'
  }
  if (turn.live) return 'bg-accent-strong'
  return 'bg-line-strong'
}

/**
 * 桌面右缘轮次轨：每轮一个刻度，hover / 键盘 focus 出摘要卡片，点击跳转。
 *
 * 只做视觉索引与跳转，不承担全量列表（那是顶栏 popover 的事）；
 * 超过 40 轮按比例抽样，避免刻度挤成一条实线。手机不显示（触屏易误触）。
 */
export function TurnRail({ turns, activeTurnId, onJumpTurn }: TurnRailProps) {
  const [hoveredId, setHoveredId] = useState<string | null>(null)
  const ticks = useMemo(() => sampleTurns(turns, activeTurnId), [turns, activeTurnId])
  if (turns.length < 3) return null

  const hovered = hoveredId ? turns.find((turn) => turn.turnId === hoveredId) : null

  return (
    <nav
      aria-label="轮次轨"
      // 只在这块容器够宽（正文两侧有余量）时才出现，否则会压到气泡上
      className="pointer-events-none absolute top-1/2 right-1 hidden -translate-y-1/2 flex-col items-center gap-0.5 @[820px]:flex"
    >
      {ticks.map((turn) => {
        const active = turn.turnId === activeTurnId
        return (
          <button
            key={turn.turnId}
            type="button"
            onClick={() => onJumpTurn(turn.turnId)}
            onMouseEnter={() => setHoveredId(turn.turnId)}
            onMouseLeave={() => setHoveredId(null)}
            onFocus={() => setHoveredId(turn.turnId)}
            onBlur={() => setHoveredId(null)}
            aria-label={`跳到第 ${turn.index} 轮：${turn.firstUserText || '（无文本）'}`}
            aria-current={active ? 'true' : undefined}
            className="group pointer-events-auto flex h-3 w-5 items-center justify-end"
          >
            <span
              className={`block rounded-full transition-[width,background-color] duration-150 ${
                active ? 'h-[3px] w-4' : 'h-[3px] w-2 group-hover:w-3.5'
              } ${tickTone(turn, active)}`}
            />
          </button>
        )
      })}

      {hovered ? (
        <div
          role="tooltip"
          className="pointer-events-none absolute top-1/2 right-6 w-[220px] -translate-y-1/2 rounded-[12px] border border-line bg-surface px-3 py-2 shadow-[var(--shadow-pop)]"
        >
          <div className="flex items-baseline justify-between gap-2">
            <span className="tnum text-13 font-medium text-ink">第 {hovered.index} 轮</span>
            <span className="tnum text-[11px] text-ink-3">{formatTime(hovered.createdAt)}</span>
          </div>
          <p className="mt-0.5 line-clamp-2 text-13 leading-relaxed text-ink-2">
            {hovered.firstUserText || '（无文本）'}
          </p>
          <p className="mt-0.5 text-[11px] text-ink-3">
            {hovered.live ? '正在生成' : turnStatusLabel(hovered.status)}
          </p>
        </div>
      ) : null}
    </nav>
  )
}
