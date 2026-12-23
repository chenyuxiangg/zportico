import { useState } from 'react'
import { ChevronDown, Wrench } from 'lucide-react'

import type { ApprovalDecision } from '../../api/types'
import { ToolCallCard } from './ToolCallCard'
import { isFailedRun, totalDurationMs, type ToolRun } from './toolRuns'

interface TurnToolSummaryProps {
  runs: ToolRun[]
  /** 这一轮还在生成：标题显示「执行中」。 */
  live?: boolean
  sessionId?: string | null
  onDecide?: (callId: string, decision: ApprovalDecision) => void
  deciding?: boolean
}

function durationText(ms: number | null): string {
  if (ms === null) return ''
  if (ms < 1000) return `${Math.round(ms)}ms`
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`
  return `${Math.floor(ms / 60_000)}m ${String(Math.round((ms % 60_000) / 1000)).padStart(2, '0')}s`
}

/**
 * 一轮的工具执行清单（默认折叠）。
 *
 * 以前工具调用除了「等审批」之外完全不显示，长任务里用户只能看到一个转圈；
 * 现在每轮末尾给一行「执行了 N 个工具 · 耗时 · 失败数」，点开是完整的工具卡
 * （参数、diff、输出都在里面），既保留过程可查，又不把正文挤满。
 */
export function TurnToolSummary({
  runs,
  live = false,
  sessionId,
  onDecide,
  deciding,
}: TurnToolSummaryProps) {
  const [open, setOpen] = useState(false)
  if (runs.length === 0) return null
  const failed = runs.filter(isFailedRun).length
  const duration = durationText(totalDurationMs(runs))

  return (
    <div className="overflow-hidden rounded-[var(--radius-control)] border border-line bg-surface-2">
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        className="flex min-h-8 w-full items-center gap-2 px-2.5 py-1.5 text-left text-12 text-ink-3 hover:bg-surface"
      >
        <Wrench className="h-3.5 w-3.5 shrink-0" strokeWidth={1.6} aria-hidden="true" />
        <span className="shrink-0 text-ink-2">
          {live ? '正在执行' : '本轮'} {runs.length} 个工具
        </span>
        {duration ? <span className="tnum shrink-0">{duration}</span> : null}
        {failed > 0 ? (
          <span className="shrink-0 rounded bg-bad/10 px-1.5 text-11 text-bad">
            失败 {failed}
          </span>
        ) : null}
        <span className="min-w-0 flex-1" />
        <span className="shrink-0">{open ? '收起' : '查看过程'}</span>
        <ChevronDown
          className={`h-3.5 w-3.5 shrink-0 transition-transform ${open ? 'rotate-180' : ''}`}
          aria-hidden="true"
        />
      </button>
      {open ? (
        <div className="flex flex-col gap-1.5 border-t border-line p-1.5">
          {runs.map((run) => (
            <ToolCallCard
              key={run.callId}
              tool={{
                call_id: run.callId,
                name: run.name,
                arguments: run.arguments,
                requires_approval: false,
                output: run.output,
                status: run.status,
                meta: run.meta,
                error: run.error,
              }}
              sessionId={sessionId}
              onDecide={onDecide}
              deciding={deciding}
            />
          ))}
        </div>
      ) : null}
    </div>
  )
}
