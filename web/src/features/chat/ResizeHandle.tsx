import { useEffect, useRef, useState } from 'react'
import type {
  KeyboardEvent as ReactKeyboardEvent,
  PointerEvent as ReactPointerEvent,
} from 'react'

import { RESIZE_STEP, clamp } from '../../lib/layout'

interface ResizeHandleProps {
  /** 给读屏的侧栏名称。 */
  label: string
  side: 'left' | 'right'
  value: number
  min: number
  max: number
  onChange: (next: number) => void
  onReset: () => void
  testId?: string
}

/**
 * 三栏之间的竖向拖拽条。
 *
 * - 指针拖拽：左栏向右变宽，右栏向左变宽；
 * - 键盘：方向键 ±16px、Shift ±64px、Home/End 到边界；
 * - 双击复位默认宽度。
 */
export function ResizeHandle({
  label,
  side,
  value,
  min,
  max,
  onChange,
  onReset,
  testId,
}: ResizeHandleProps) {
  const [dragging, setDragging] = useState(false)
  const drag = useRef({ startX: 0, startValue: 0 })
  const change = useRef(onChange)
  change.current = onChange
  const bounds = useRef({ min, max })
  bounds.current = { min, max }

  useEffect(() => {
    if (!dragging) return
    const onMove = (event: PointerEvent) => {
      const delta = event.clientX - drag.current.startX
      const next =
        side === 'left' ? drag.current.startValue + delta : drag.current.startValue - delta
      change.current(clamp(next, bounds.current.min, bounds.current.max))
    }
    const onUp = () => setDragging(false)
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', onUp)
    window.addEventListener('pointercancel', onUp)
    const previousCursor = document.body.style.cursor
    const previousSelect = document.body.style.userSelect
    document.body.style.cursor = 'col-resize'
    document.body.style.userSelect = 'none'
    return () => {
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', onUp)
      window.removeEventListener('pointercancel', onUp)
      document.body.style.cursor = previousCursor
      document.body.style.userSelect = previousSelect
    }
  }, [dragging, side])

  const onPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return
    event.preventDefault()
    drag.current = { startX: event.clientX, startValue: value }
    setDragging(true)
  }

  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const direction = side === 'left' ? 1 : -1
    const step = event.shiftKey ? RESIZE_STEP * 4 : RESIZE_STEP
    let next: number | null = null
    if (event.key === 'ArrowLeft') next = value - direction * step
    else if (event.key === 'ArrowRight') next = value + direction * step
    else if (event.key === 'Home') next = min
    else if (event.key === 'End') next = max
    if (next === null) return
    event.preventDefault()
    onChange(clamp(next, min, max))
  }

  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={`调整${label}宽度`}
      aria-valuenow={value}
      aria-valuemin={min}
      aria-valuemax={max}
      aria-valuetext={`${value} 像素`}
      tabIndex={0}
      data-testid={testId}
      onPointerDown={onPointerDown}
      onKeyDown={onKeyDown}
      onDoubleClick={onReset}
      title="拖拽调整宽度，双击复位"
      className="group relative z-10 -mx-px w-1.5 shrink-0 touch-none cursor-col-resize outline-none"
    >
      <span
        aria-hidden="true"
        className={`absolute inset-y-0 left-1/2 w-px -translate-x-1/2 transition-colors duration-150 ${
          dragging
            ? 'bg-accent'
            : 'bg-transparent group-hover:bg-accent/70 group-focus-visible:bg-accent'
        }`}
      />
    </div>
  )
}
