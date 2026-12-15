import type { KeyboardEvent } from 'react'

import { SlidersHorizontal } from 'lucide-react'

import { StopIcon } from '../../components/icons'
import { isSendKey } from './composerKeys'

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
  overrideActive?: boolean
  onToggleOverride?: () => void
  /** 工具审批模式（manual/auto/partition/always）；不传则不显示控制。 */
  approvalMode?: 'manual' | 'auto' | 'partition' | 'always'
  onChangeApprovalMode?: (mode: 'manual' | 'auto' | 'partition' | 'always') => void
  /** 手机端：工具条塞不下时用短标签（「审批 逐次」→「逐次」）。 */
  compact?: boolean
}

/** 审批模式文案：手机端去掉「审批」前缀，避免工具条顶出可视区。 */
const APPROVAL_LABEL: Record<'manual' | 'auto' | 'partition' | 'always', { full: string; short: string }> = {
  manual: { full: '审批 逐次', short: '逐次' },
  auto: { full: '审批 全放行', short: '全放行' },
  partition: { full: '审批 白名单', short: '白名单' },
  always: { full: '审批 全问', short: '全问' },
}

/**
 * 底部输入框（v2）：输入区 + 工具条。
 * 工具条放模型、工具开关、请求覆盖；Enter 发送，不设发送按钮。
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
  overrideActive,
  onToggleOverride,
  approvalMode,
  onChangeApprovalMode,
  compact = false,
}: ComposerProps) {
  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (!isSendKey(event.nativeEvent)) return
    event.preventDefault()
    onSend()
  }

  return (
    <div className="shrink-0 bg-surface px-4 pb-3 pt-2">
      <div className="mx-auto w-full max-w-3xl">
        <div className="rounded-[var(--radius-card)] border border-line-strong bg-surface shadow-card">
          <label className="sr-only" htmlFor="composer">
            消息内容
          </label>
          <textarea
            id="composer"
            rows={2}
            value={value}
            disabled={disabled}
            placeholder="输入需求…"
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
                aria-label="请求覆盖"
                title={overrideActive ? '请求覆盖（已启用）' : '请求覆盖'}
                className={`relative flex h-9 w-9 shrink-0 items-center justify-center rounded-[var(--radius-control)] hover:bg-surface-2 md:h-8 md:w-8 ${
                  overrideActive ? 'text-accent' : 'text-ink-3'
                }`}
              >
                <SlidersHorizontal className="h-[17px] w-[17px]" strokeWidth={1.6} aria-hidden="true" />
                {overrideActive ? (
                  <span className="absolute right-1 top-1 h-1.5 w-1.5 rounded-full bg-accent" />
                ) : null}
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
            {approvalMode && onChangeApprovalMode ? (
              <select
                value={approvalMode}
                onChange={(event) =>
                  onChangeApprovalMode(
                    event.target.value as 'manual' | 'auto' | 'partition' | 'always',
                  )
                }
                aria-label="工具审批模式"
                title={`工具审批模式（${APPROVAL_LABEL[approvalMode].full}；manual 逐次 / auto 全放行 / partition 白名单 / always 全问）`}
                className="h-9 min-w-0 max-w-[8.5rem] shrink truncate rounded-[var(--radius-control)] border border-line-strong bg-surface px-1.5 text-[11px] text-ink-2 focus:outline-none md:h-8"
              >
                {(Object.keys(APPROVAL_LABEL) as (keyof typeof APPROVAL_LABEL)[]).map((mode) => (
                  <option key={mode} value={mode}>
                    {compact ? APPROVAL_LABEL[mode].short : APPROVAL_LABEL[mode].full}
                  </option>
                ))}
              </select>
            ) : null}
            {streaming ? (
              <button
                type="button"
                onClick={onStop}
                className="flex h-11 w-11 shrink-0 items-center justify-center gap-1.5 rounded-[var(--radius-control)] border border-line-strong text-13 font-medium text-ink-2 hover:bg-surface-2 md:h-8 md:w-auto md:px-3"
              >
                <StopIcon className="h-3.5 w-3.5" />
                <span className="hidden md:inline">停止</span>
              </button>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  )

}
