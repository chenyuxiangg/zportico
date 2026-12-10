import type { KeyboardEvent } from 'react'

import { SendIcon, StopIcon } from '../../components/icons'

interface ComposerProps {
  value: string
  onChange: (value: string) => void
  onSend: () => void
  onStop: () => void
  streaming: boolean
  disabled?: boolean
  /** 底部工具条左侧的模型名。 */
  modelLabel?: string
  /** 工具开关（工具数 + 当前是否启用）。 */
  toolsCount?: number
  toolsOn?: boolean
  onToggleTools?: () => void
  /** 请求级覆盖入口。 */
  overrideLabel?: string
  overrideActive?: boolean
  onToggleOverride?: () => void
}

/**
 * 底部输入框（v2）：输入区 + 工具条。
 * 工具条放模型、工具开关、请求覆盖；主操作只有一个黑色发送按钮。
 */
export function Composer({
  value,
  onChange,
  onSend,
  onStop,
  streaming,
  disabled,
  modelLabel,
  toolsCount,
  toolsOn,
  onToggleTools,
  overrideLabel,
  overrideActive,
  onToggleOverride,
}: ComposerProps) {
  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== 'Enter') return
    if (event.shiftKey) return
    if (event.nativeEvent.isComposing) return // 输入法组字中
    event.preventDefault()
    onSend()
  }

  return (
    <div className="shrink-0 border-t border-line bg-surface px-4 pb-3 pt-2.5">
      <div className="mx-auto w-full max-w-3xl">
        <label className="sr-only" htmlFor="composer">
          消息内容
        </label>
        <div className="rounded-[var(--radius-card)] border border-line-strong bg-surface px-3 py-2 shadow-card focus-within:border-accent">
          <textarea
            id="composer"
            rows={2}
            value={value}
            disabled={disabled}
            placeholder="输入需求，Enter 发送 · Shift+Enter 换行"
            onChange={(event) => onChange(event.target.value)}
            onKeyDown={handleKeyDown}
            className="max-h-48 w-full resize-none border-0 bg-transparent text-[16px] leading-relaxed text-ink placeholder:text-ink-3 focus:outline-none disabled:text-ink-3 md:text-14"
          />
        </div>
        <div className="mt-2 flex items-center gap-2">
          {modelLabel ? (
            <span className="max-w-[160px] truncate rounded-[var(--radius-control)] border border-line-strong px-2 py-1 text-[11.5px] text-ink-2">
              {modelLabel}
            </span>
          ) : null}
          {toolsCount ? (
            <button
              type="button"
              onClick={onToggleTools}
              aria-pressed={toolsOn}
              className={`rounded-[var(--radius-control)] px-2 py-1 text-[11.5px] ${
                toolsOn ? 'bg-accent-soft text-accent' : 'text-ink-3 hover:bg-surface-2'
              }`}
              title={toolsOn ? '点击关闭工具' : '点击启用工具'}
            >
              工具 {toolsOn ? '开' : '关'} · {toolsCount}
            </button>
          ) : null}
          {onToggleOverride ? (
            <button
              type="button"
              onClick={onToggleOverride}
              aria-pressed={overrideActive}
              className={`rounded-[var(--radius-control)] px-2 py-1 text-[11.5px] ${
                overrideActive ? 'bg-accent-soft text-accent' : 'text-ink-3 hover:bg-surface-2'
              }`}
              title="请求级覆盖（provider / 模型 / 凭证 / 超时）"
            >
              覆盖{overrideLabel ? ` · ${overrideLabel}` : ''}
            </button>
          ) : null}
          <span className="ml-auto" />
          {streaming ? (
            <button
              type="button"
              onClick={onStop}
              className="flex h-8 items-center gap-1.5 rounded-[var(--radius-control)] border border-line-strong px-3 text-13 font-medium text-ink-2 hover:bg-surface-2"
            >
              <StopIcon className="h-3.5 w-3.5" />
              停止
            </button>
          ) : (
            <button
              type="button"
              onClick={onSend}
              disabled={disabled || !value.trim()}
              className="flex h-11 items-center gap-1.5 rounded-[var(--radius-control)] bg-[#16181d] px-3.5 text-13 font-medium text-white transition-colors duration-150 hover:bg-[#26292e] disabled:cursor-not-allowed disabled:bg-[color-mix(in_srgb,var(--ade-ink)_12%,transparent)] disabled:text-ink-3 md:h-8"
            >
              <SendIcon className="h-3.5 w-3.5" />
              发送 ⏎
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
