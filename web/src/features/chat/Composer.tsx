import type { KeyboardEvent } from 'react'

import { SendIcon, StopIcon } from '../../components/icons'

interface ComposerProps {
  value: string
  onChange: (value: string) => void
  onSend: () => void
  onStop: () => void
  streaming: boolean
  disabled?: boolean
  /** 底部工具条左侧的模型选择器（DSH 的模型 seat）。 */
  modelControl?: React.ReactNode
  /** 工具开关（工具数 + 当前是否启用）。 */
  toolsCount?: number
  toolsOn?: boolean
  onToggleTools?: () => void
  /** 上下文占用（0–1），有窗口信息时显示 DSH 式环。 */
  contextRatio?: number | null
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
  modelControl,
  toolsCount,
  toolsOn,
  onToggleTools,
  contextRatio,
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
    <div className="shrink-0 bg-surface px-4 pb-3 pt-2">
      <div className="mx-auto w-full max-w-3xl">
        <div className="rounded-[var(--radius-card)] border border-line-strong bg-surface shadow-card focus-within:border-accent">
          <label className="sr-only" htmlFor="composer">
            消息内容
          </label>
          <textarea
            id="composer"
            rows={2}
            value={value}
            disabled={disabled}
            placeholder="输入需求，Enter 发送 · Shift+Enter 换行"
            onChange={(event) => onChange(event.target.value)}
            onKeyDown={handleKeyDown}
            className="max-h-48 w-full resize-none border-0 bg-transparent px-3 pt-2.5 text-[16px] leading-relaxed text-ink placeholder:text-ink-3 focus:outline-none disabled:text-ink-3 md:text-14"
          />
          <div className="flex items-center gap-1.5 px-2 pb-2 pt-1 md:gap-2 md:px-2.5">
            {modelControl}
            {toolsCount ? (
              <button
                type="button"
                onClick={onToggleTools}
                aria-pressed={toolsOn}
                className={`h-9 shrink-0 whitespace-nowrap rounded-[var(--radius-control)] px-2 text-[11.5px] md:h-8 ${
                  toolsOn ? 'bg-accent-soft text-accent' : 'text-ink-3 hover:bg-surface-2'
                }`}
                title={toolsOn ? '点击关闭工具' : '点击启用工具'}
              >
                工具 {toolsOn ? '开' : '关'}
                <span className="hidden md:inline"> · {toolsCount}</span>
              </button>
            ) : null}
            {onToggleOverride ? (
              <button
                type="button"
                onClick={onToggleOverride}
                aria-pressed={overrideActive}
                className={`hidden h-9 shrink-0 whitespace-nowrap rounded-[var(--radius-control)] px-2 text-[11.5px] md:inline-flex md:h-8 ${
                  overrideActive ? 'bg-accent-soft text-accent' : 'text-ink-3 hover:bg-surface-2'
                }`}
                title="请求级覆盖（provider / 模型 / 凭证 / 超时）"
              >
                覆盖{overrideLabel ? ` · ${overrideLabel}` : ''}
              </button>
            ) : null}
            {contextRatio !== null && contextRatio !== undefined ? (
              <span
                className="ml-auto hidden items-center gap-1.5 text-[11px] text-ink-3 md:flex"
                title={`上下文 ${Math.round(contextRatio * 100)}%`}
              >
                <span
                  className="relative h-4 w-4 rounded-full"
                  style={{
                    background: `conic-gradient(var(--ade-accent) ${
                      Math.max(0, Math.min(1, contextRatio)) * 360
                    }deg, var(--ade-line) 0deg)`,
                  }}
                  aria-hidden="true"
                >
                  <span className="absolute inset-[2.5px] rounded-full bg-surface" />
                </span>
                <span className="tnum">{Math.round(contextRatio * 100)}%</span>
              </span>
            ) : (
              <span className="ml-auto" />
            )}
            {streaming ? (
              <button
                type="button"
                onClick={onStop}
                className="flex h-11 w-11 shrink-0 items-center justify-center gap-1.5 rounded-[var(--radius-control)] border border-line-strong text-13 font-medium text-ink-2 hover:bg-surface-2 md:h-8 md:w-auto md:px-3"
              >
                <StopIcon className="h-3.5 w-3.5" />
                <span className="hidden md:inline">停止</span>
              </button>
            ) : (
              <button
                type="button"
                onClick={onSend}
                disabled={disabled || !value.trim()}
                className="flex h-11 w-11 shrink-0 items-center justify-center gap-1.5 rounded-[var(--radius-control)] bg-[#16181d] text-13 font-medium text-white transition-colors duration-150 hover:bg-[#26292e] disabled:cursor-not-allowed disabled:bg-[color-mix(in_srgb,var(--ade-ink)_12%,transparent)] disabled:text-ink-3 md:h-8 md:w-auto md:px-3.5"
              >
                <SendIcon className="h-3.5 w-3.5" />
                <span className="hidden md:inline">发送 ⏎</span>
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  )

}
