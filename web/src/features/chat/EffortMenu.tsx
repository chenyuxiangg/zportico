import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Check, Gauge } from 'lucide-react'

import { ChevronIcon } from '../../components/icons'

import { EFFORT_DEFAULT, effortLabel, type EffortOption } from './modelEfforts'

interface EffortMenuProps {
  /** 这个型号可用的档位；空数组 = 不显示选择器。 */
  options: EffortOption[]
  /** 当前档位；null = 用厂商默认。 */
  value: string | null
  onChange: (value: string | null) => void
}

/**
 * 思考强度选择器（DSH 风格）：模型按钮旁边的一枚小按钮。
 *
 * 只列当前型号支持的档位——别的型号的档位发过去会被网关明确拒绝，
 * 界面不给这种选项。
 */
export function EffortMenu({ options, value, onChange }: EffortMenuProps) {
  const [open, setOpen] = useState(false)
  const [placement, setPlacement] = useState<{ left: number; bottom?: number; top: number } | null>(
    null,
  )
  const rootRef = useRef<HTMLDivElement | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)
  const triggerRef = useRef<HTMLButtonElement | null>(null)

  const current = useMemo(
    () => options.find((option) => option.value === (value ?? EFFORT_DEFAULT)),
    [options, value],
  )
  const label = current?.label ?? effortLabel(EFFORT_DEFAULT)

  useEffect(() => {
    if (!open) {
      setPlacement(null)
      return
    }
    const update = () => {
      const trigger = triggerRef.current
      if (!trigger) return
      const rect = trigger.getBoundingClientRect()
      const width = 160
      const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))
      const above = rect.top - 8
      if (above >= 160) {
        setPlacement({ left, bottom: window.innerHeight - rect.top + 8, top: 0 })
      } else {
        setPlacement({ left, top: rect.bottom + 8, bottom: 0 })
      }
    }
    update()
    window.addEventListener('resize', update)
    window.addEventListener('scroll', update, true)
    return () => {
      window.removeEventListener('resize', update)
      window.removeEventListener('scroll', update, true)
    }
  }, [open])

  useEffect(() => {
    if (!open) return
    const onPointerDown = (event: PointerEvent) => {
      const target = event.target as Node
      if (!rootRef.current?.contains(target) && !menuRef.current?.contains(target)) setOpen(false)
    }
    document.addEventListener('pointerdown', onPointerDown)
    return () => document.removeEventListener('pointerdown', onPointerDown)
  }, [open])

  if (!options.length) return null

  const choose = (option: EffortOption) => {
    onChange(option.value === EFFORT_DEFAULT ? null : option.value)
    setOpen(false)
    triggerRef.current?.focus()
  }

  return (
    <div className="relative" ref={rootRef}>
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen((current) => !current)}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label="思考强度"
        title={`思考强度：${label}`}
        className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full border border-transparent text-13 text-ink-2 transition-colors hover:bg-surface-2 hover:text-ink md:h-8 md:w-auto md:gap-1 md:px-2"
      >
        <Gauge className="h-4 w-4 md:h-3.5 md:w-3.5" strokeWidth={1.6} aria-hidden="true" />
        <span className="hidden truncate md:inline">{label}</span>
        <ChevronIcon
          className={`hidden h-3.5 w-3.5 shrink-0 text-ink-3 transition-transform duration-150 md:block ${
            open ? 'rotate-180' : ''
          }`}
        />
      </button>

      {open && placement
        ? createPortal(
            <div
              ref={menuRef}
              role="listbox"
              aria-label="思考强度"
              style={{
                position: 'fixed',
                left: placement.left,
                bottom: placement.bottom,
                top: placement.top,
                width: 160,
              }}
              className="z-[60] flex flex-col overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface shadow-pop"
            >
              {options.map((option) => {
                const selected = option.value === (value ?? EFFORT_DEFAULT)
                return (
                  <button
                    key={option.value}
                    type="button"
                    role="option"
                    aria-selected={selected}
                    onClick={() => choose(option)}
                    className={`flex w-full items-center gap-2 px-3 py-1.5 text-left text-13 ${
                      selected ? 'font-medium text-ink' : 'text-ink-2'
                    } hover:bg-surface-2`}
                  >
                    <span className="min-w-0 flex-1 truncate">{option.label}</span>
                    {option.hint ? (
                      <span className="shrink-0 text-11 text-ink-3">{option.hint}</span>
                    ) : null}
                    {selected ? <Check className="h-3.5 w-3.5 shrink-0 text-accent" /> : null}
                  </button>
                )
              })}
            </div>,
            document.body,
          )
        : null}
    </div>
  )
}
