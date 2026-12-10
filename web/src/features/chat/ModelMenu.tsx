import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Check } from 'lucide-react'

import type { CatalogModel, CatalogResponse, ModelsResponse } from '../../api/types'
import { ChevronIcon } from '../../components/icons'

interface ModelMenuProps {
  models: ModelsResponse | undefined
  catalog: CatalogResponse | undefined
  /** 当前值：别名或 provider/model。 */
  value: string | null
  onChange: (value: string) => void
}

interface Row {
  value: string
  label: string
  hint?: string
  free?: boolean | null
}

interface Group {
  key: string
  title: string
  rows: Row[]
}

function formatWindow(tokens: number | null | undefined): string {
  if (!tokens) return ''
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(tokens % 1_000_000 ? 1 : 0)}M`
  if (tokens >= 1000) return `${Math.round(tokens / 1000)}K`
  return String(tokens)
}

function modelHint(model: CatalogModel): string {
  const window = formatWindow(model.context_window)
  return window ? `上下文 ${window}` : ''
}

/** 把「默认别名 / 其他别名 / 厂商目录」折成菜单分组（DSH 的 provider 分组）。 */
function buildGroups(models: ModelsResponse | undefined, catalog: CatalogResponse | undefined): Group[] {
  const groups: Group[] = []
  const defaultAlias = models?.default ?? null
  const aliases = Object.entries(models?.aliases ?? {})
  const otherAliases = aliases.filter(([alias]) => alias !== defaultAlias)

  if (defaultAlias) {
    const deployments = models?.aliases[defaultAlias] ?? []
    groups.push({
      key: '__default__',
      title: '默认',
      rows: [
        {
          value: defaultAlias,
          label: defaultAlias,
          hint: deployments
            .slice(0, 1)
            .map((item) => `${item.provider}/${item.model}`)
            .join(''),
        },
      ],
    })
  }
  if (otherAliases.length) {
    groups.push({
      key: '__aliases__',
      title: '别名',
      rows: otherAliases.map(([alias, deployments]) => ({
        value: alias,
        label: alias,
        hint: deployments
          .slice(0, 1)
          .map((item) => `${item.provider}/${item.model}`)
          .join(''),
      })),
    })
  }
  for (const vendor of catalog?.vendors ?? []) {
    if (!vendor.models.length) continue
    groups.push({
      key: vendor.provider,
      title: vendor.name || vendor.provider,
      rows: vendor.models.map((model) => ({
        value: `${vendor.provider}/${model.id}`,
        label: model.id,
        hint: modelHint(model),
        free: model.free,
      })),
    })
  }
  return groups
}

function displayLabel(
  value: string | null,
  groups: Group[],
  aliases: ModelsResponse['aliases'] | undefined,
): string {
  if (value) {
    // 别名：显示它第一个部署的模型名（DSH 的触发器只显示模型名）
    const deployments = aliases?.[value]
    if (deployments?.length) {
      const first = deployments[0]
      return first.model || `${first.provider}/${first.model}`
    }
    for (const group of groups) {
      const row = group.rows.find((item) => item.value === value)
      if (row) return row.label
    }
    return value
  }
  return '选择模型'
}

/**
 * 模型选择器（DSH 风格）：
 * - 触发按钮在输入条上，菜单向上弹出；
 * - 按厂商分组，行只显示模型名；选中行打勾；
 * - 选项多于 6 个时出现搜索；↑/↓ 选择、Enter 确认、Esc 关闭。
 */
export function ModelMenu({ models, catalog, value, onChange }: ModelMenuProps) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [highlight, setHighlight] = useState(0)
  const rootRef = useRef<HTMLDivElement | null>(null)
  const triggerRef = useRef<HTMLButtonElement | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)
  const searchRef = useRef<HTMLInputElement | null>(null)
  const [placement, setPlacement] = useState<{ left: number; bottom?: number; top?: number; maxHeight: number } | null>(null)

  const groups = useMemo(() => buildGroups(models, catalog), [models, catalog])
  const totalRows = useMemo(() => groups.reduce((sum, group) => sum + group.rows.length, 0), [groups])
  const showSearch = totalRows > 6
  const label = displayLabel(value, groups, models?.aliases)

  const filtered = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    if (!keyword) return groups
    return groups
      .map((group) => ({
        ...group,
        rows: group.rows.filter(
          (row) =>
            row.label.toLowerCase().includes(keyword) ||
            row.value.toLowerCase().includes(keyword) ||
            (row.hint ?? '').toLowerCase().includes(keyword),
        ),
      }))
      .filter((group) => group.rows.length > 0)
  }, [groups, query])

  const flatRows = useMemo(() => filtered.flatMap((group) => group.rows), [filtered])

  // 打开时重置查询并高亮当前选中项（没有就第一行）
  useEffect(() => {
    if (!open) return
    setQuery('')
    const index = flatRows.findIndex((row) => row.value === value)
    setHighlight(index >= 0 ? index : 0)
    // 只依赖 open：打开那一瞬间定位
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])

  // 查询变化时把高亮拉回第一行
  useEffect(() => {
    if (open) setHighlight(0)
  }, [query, open])

  // 打开后聚焦搜索框（DSH：桌面设备）
  useEffect(() => {
    if (open && showSearch) searchRef.current?.focus()
  }, [open, showSearch])

  // 固定定位在触发按钮上方（空间不够时改到下方），不覆盖输入框、不被容器裁切
  useEffect(() => {
    if (!open) {
      setPlacement(null)
      return
    }
    const update = () => {
      const trigger = triggerRef.current
      if (!trigger) return
      const rect = trigger.getBoundingClientRect()
      const width = Math.min(340, window.innerWidth - 16)
      // 优先右边缘对齐；左边空间不够时改为从触发按钮左缘向右展开
      let left = rect.right - width
      if (left < 8) left = Math.min(rect.left, window.innerWidth - width - 8)
      left = Math.max(8, left)
      const above = rect.top - 16
      if (above >= 220) {
        setPlacement({ left, bottom: window.innerHeight - rect.top + 8, maxHeight: Math.min(380, above) })
      } else {
        setPlacement({
          left,
          top: rect.bottom + 8,
          maxHeight: Math.min(380, window.innerHeight - rect.bottom - 16),
        })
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

  // 点击外部关闭
  useEffect(() => {
    if (!open) return
    const onPointerDown = (event: MouseEvent) => {
      const target = event.target as Node
      if (!rootRef.current?.contains(target) && !menuRef.current?.contains(target)) setOpen(false)
    }
    document.addEventListener('mousedown', onPointerDown)
    return () => document.removeEventListener('mousedown', onPointerDown)
  }, [open])

  const choose = (row: Row | undefined) => {
    if (!row) return
    onChange(row.value)
    setOpen(false)
    triggerRef.current?.focus()
  }

  const onKeyDown = (event: React.KeyboardEvent) => {
    if (event.key === 'Escape') {
      event.preventDefault()
      setOpen(false)
      triggerRef.current?.focus()
      return
    }
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      setHighlight((index) => Math.min(index + 1, Math.max(flatRows.length - 1, 0)))
      return
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault()
      setHighlight((index) => Math.max(index - 1, 0))
      return
    }
    if (event.key === 'Enter' || event.key === 'Tab') {
      if (event.key === 'Tab') return // 让焦点自然移动
      event.preventDefault()
      choose(flatRows[highlight])
    }
  }

  let rowIndex = -1
  return (
    <div className="relative" ref={rootRef} onKeyDown={onKeyDown}>
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen((current) => !current)}
        aria-haspopup="listbox"
        aria-expanded={open}
        className="flex h-8 max-w-[220px] items-center gap-1.5 rounded-[var(--radius-control)] border border-line-strong bg-surface px-2.5 text-13 text-ink-2 hover:bg-surface-2"
        title={label}
      >
        <span className="truncate">{label}</span>
        <ChevronIcon
          className={`h-3.5 w-3.5 shrink-0 text-ink-3 transition-transform duration-150 ${
            open ? 'rotate-180' : ''
          }`}
        />
      </button>

      {open && placement
        ? createPortal(
        <div
          ref={menuRef}
          role="listbox"
          aria-label="选择模型"
          style={{
            position: 'fixed',
            left: placement.left,
            bottom: placement.bottom,
            top: placement.top,
            maxHeight: placement.maxHeight,
            width: Math.min(340, window.innerWidth - 16),
          }}
          className="z-[60] flex flex-col overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface shadow-pop"
        >
          {showSearch ? (
            <div className="border-b border-line p-2">
              <input
                ref={searchRef}
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                placeholder="搜索模型…"
                aria-label="搜索模型"
                className="h-7 w-full rounded-[6px] border border-line-strong bg-surface-2 px-2 text-13 text-ink placeholder:text-ink-3 focus:border-accent focus:outline-none"
              />
            </div>
          ) : null}
          <div className="min-h-0 flex-1 overflow-y-auto py-1">
            {filtered.length === 0 ? (
              <p className="px-3 py-3 text-13 text-ink-3">没有匹配的模型。</p>
            ) : null}
            {filtered.map((group) => (
              <div key={group.key}>
                <div className="sticky top-0 z-10 bg-surface/95 px-3 py-1 text-[10.5px] font-medium uppercase tracking-wide text-ink-3 backdrop-blur">
                  {group.title}
                </div>
                {group.rows.map((row) => {
                  rowIndex += 1
                  const index = rowIndex
                  const selected = row.value === value
                  const active = index === highlight
                  return (
                    <button
                      key={row.value}
                      type="button"
                      role="option"
                      aria-selected={selected}
                      onMouseEnter={() => setHighlight(index)}
                      onClick={() => choose(row)}
                      className={`flex w-full items-center gap-2 px-3 py-1.5 text-left text-13 ${
                        active ? 'bg-surface-2' : ''
                      } ${selected ? 'font-medium text-ink' : 'text-ink-2'}`}
                    >
                      <span className="min-w-0 flex-1 truncate">{row.label}</span>
                      {row.hint ? (
                        <span className="tnum shrink-0 text-[10.5px] text-ink-3">{row.hint}</span>
                      ) : null}
                      {row.free ? <span className="shrink-0 text-[10px] text-ok">免费</span> : null}
                      {selected ? <Check className="h-3.5 w-3.5 shrink-0 text-accent" /> : null}
                    </button>
                  )
                })}
              </div>
            ))}
          </div>
        </div>,
        document.body,
      )
        : null}
    </div>
  )
}
