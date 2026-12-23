import { useMemo, useState } from 'react'

import type { ApprovalDecision } from '../../api/types'
import { ChevronIcon } from '../../components/icons'
import { DiffView } from './DiffView'
import type { ToolCallState } from './streamReducer'
import { toolFailureLabel } from './toolFailure'

interface ToolCallCardProps {
  tool: ToolCallState
  sessionId?: string | null
  /** 挂起时给不给按钮（历史里的旧卡片不该再出现按钮）。 */
  onDecide?: (callId: string, decision: ApprovalDecision) => void
  /** 回答一条提问（提问通道）：回答案文本，选项与自由文本都走这里。 */
  onAnswer?: (inputId: string, callId: string, answer: string) => void
  /** 服务端待回答的提问记录（刷新后靠轮询补回来）。 */
  pendingQuestion?: PendingQuestion | null
  /** 正在提交决定，按钮置灰。 */
  deciding?: boolean
  /**
   * 手机端由底部待处理抽屉接管按钮：消息流里的卡片只保留详情，
   * 避免同一决定出现两套按钮（也避免两个同名 accessible name 撞车）。
   */
  hideActions?: boolean
}

/** 一条待回答的问题：渲染成「问题 + 候选项 + 自由输入」。 */
export interface PendingQuestion {
  input_id: string
  call_id: string
  question: string
  options: string[]
}

const STATUS_LABEL: Record<string, string> = {
  ok: '已完成',
  error: '执行失败',
  invalid: '参数不合法',
  denied: '已拒绝',
  timeout: '超时',
  pending: '待确认',
}

function statusText(tool: ToolCallState): string {
  // 有结构化错误码就用它：比笼统的 status 更能说明「到底为什么失败」（判据 11）。
  const labeled = toolFailureLabel(tool.error?.code)
  if (labeled) return labeled
  const raw = tool.status
  if (raw && STATUS_LABEL[raw]) return STATUS_LABEL[raw]
  if (raw) return raw
  return tool.output !== undefined ? '已完成' : '调用中'
}

function statusTone(tool: ToolCallState): string {
  if (tool.awaitingApproval) return 'text-warn'
  if (tool.status === 'error' || tool.status === 'invalid' || tool.status === 'denied' || tool.status === 'timeout')
    return 'text-bad'
  if (tool.output !== undefined) return 'text-ok'
  return 'text-ink-3'
}

/** 从参数里抽一个能一眼看懂的摘要（路径 / 命令 / pattern）。 */
function argSummary(tool: ToolCallState): string {
  let parsed: Record<string, unknown> = {}
  try {
    parsed = tool.arguments ? (JSON.parse(tool.arguments) as Record<string, unknown>) : {}
  } catch {
    return ''
  }
  const pick = (key: string) => (typeof parsed[key] === 'string' ? (parsed[key] as string) : '')
  const summary = pick('path') || pick('command') || pick('pattern') || ''
  return summary.length > 60 ? `${summary.slice(0, 60)}…` : summary
}

/** 把统一 diff 切成 add / del / hunk 行。 */
function diffLines(diff: string): { kind: 'add' | 'del' | 'hunk' | 'ctx'; text: string }[] {
  return diff.split('\n').map((line) => {
    if (line.startsWith('+++') || line.startsWith('---')) return { kind: 'hunk' as const, text: line }
    if (line.startsWith('@@')) return { kind: 'hunk' as const, text: line }
    if (line.startsWith('+')) return { kind: 'add' as const, text: line }
    if (line.startsWith('-')) return { kind: 'del' as const, text: line }
    return { kind: 'ctx' as const, text: line }
  })
}

/** 工具卡（v2）：默认单行，点开看参数、diff 与输出；待确认时内嵌审批行。 */
export function ToolCallCard({
  tool,
  sessionId,
  onDecide,
  onAnswer,
  pendingQuestion,
  deciding,
  hideActions = false,
}: ToolCallCardProps) {
  const [open, setOpen] = useState(false)
  const [diffOpen, setDiffOpen] = useState(false)
  const [draft, setDraft] = useState('')
  const awaiting = Boolean(tool.awaitingApproval && onDecide)
  // 提问通道：等答案，不给审批按钮——两件事的语义不同，卡片也不该长得一样。
  // 优先用服务端轮询回来的记录（刷新后靠它补回来），没有才用流里的那份。
  const question: PendingQuestion | null = pendingQuestion
    ? pendingQuestion
    : tool.awaitingAnswer
      ? {
          input_id: tool.inputId ?? '',
          call_id: tool.call_id,
          question: tool.question ?? '',
          options: tool.options ?? [],
        }
      : null
  const asking = Boolean(question && onAnswer)
  const options = question?.options ?? []
  const summary = useMemo(() => argSummary(tool), [tool.arguments])
  const meta = tool.meta ?? {}
  const diff = typeof meta.diff === 'string' ? meta.diff : ''
  const present =
    meta.present && typeof meta.present === 'object'
      ? (meta.present as { path?: string; title?: string; description?: string; size?: number })
      : null
  const filePath = typeof meta.path === 'string' ? meta.path : (present?.path ?? '')
  const added = typeof meta.added === 'number' ? meta.added : null
  const removed = typeof meta.removed === 'number' ? meta.removed : null
  const durationMs = typeof meta.duration_ms === 'number' ? meta.duration_ms : null
  const exitCode = typeof meta.exit_code === 'number' ? meta.exit_code : null
  const outputText = tool.output === undefined ? '' : safeStringify(tool.output)

  return (
    <div
      className="overflow-hidden rounded-[var(--radius-card)] border border-line bg-surface shadow-card"
      // 待确认/待回答的卡片会被 MessageList 找出来滚进可视区（手机键盘弹起时尤其需要）
      data-approval-pending={awaiting || asking ? '' : undefined}
    >
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        className="ade-tool-line w-full text-left hover:bg-surface-2"
      >
        <span
          className="flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-[5px] bg-accent-soft text-11 text-accent"
          aria-hidden="true"
        >
          {tool.name === 'bash' ? '$_' : tool.name === 'write' || tool.name === 'edit' ? '✎' : '▤'}
        </span>
        <span className="shrink-0 font-medium text-ink">{tool.name || '工具调用'}</span>
        {summary ? <span className="min-w-0 flex-1 truncate font-mono text-12 text-ink-3">{summary}</span> : <span className="flex-1" />}
        {added !== null ? (
          <span className="tnum shrink-0 text-12 text-ok">+{added}</span>
        ) : null}
        {removed !== null ? (
          <span className="tnum shrink-0 text-12 text-bad">−{removed}</span>
        ) : null}
        {exitCode !== null ? (
          <span className={`tnum shrink-0 text-12 ${exitCode === 0 ? 'text-ok' : 'text-bad'}`}>
            exit {exitCode}
          </span>
        ) : null}
        {durationMs !== null ? (
          <span className="tnum shrink-0 text-12 text-ink-3">{(durationMs / 1000).toFixed(1)}s</span>
        ) : null}
        <span
          className={`shrink-0 text-12 ${statusTone(tool)}`}
          title={tool.error?.code ?? undefined}
        >
          {statusText(tool)}
        </span>
        <ChevronIcon className={`h-3.5 w-3.5 shrink-0 text-ink-3 transition-transform duration-150 ${open ? 'rotate-180' : ''}`} />
      </button>

      {present?.path ? (
        <div className="flex items-start gap-2 border-t border-line bg-surface-2 px-3 py-2">
          <span className="mt-0.5 shrink-0 rounded-[5px] bg-accent-soft px-1.5 py-0.5 text-11 text-accent">
            交付
          </span>
          <div className="min-w-0 flex-1">
            <p className="truncate text-13 font-medium text-ink">{present.title || present.path}</p>
            <p className="truncate font-mono text-12 text-ink-3">{present.path}</p>
            {present.description ? <p className="text-12 text-ink-2">{present.description}</p> : null}
          </div>
          {sessionId ? (
            <a
              href={`/api/v1/sessions/${encodeURIComponent(sessionId)}/download?path=${encodeURIComponent(present.path)}`}
              className="shrink-0 rounded-[6px] border border-line-strong px-2 py-1 text-12 text-ink-2 hover:bg-surface"
            >
              打开/下载
            </a>
          ) : null}
        </div>
      ) : null}

      {open ? (
        <div className="border-t border-line">
          {tool.arguments ? (
            <div className="border-b border-line px-3 py-2">
              <p className="mb-1 text-12 text-ink-3">参数</p>
              <pre className="ade-diff text-ink-2">{prettyArguments(tool.arguments)}</pre>
            </div>
          ) : null}
          {diff ? (
            <div className="border-b border-line px-3 py-2">
              <div className="mb-1 flex items-center gap-2">
                <p className="text-12 text-ink-3">改动</p>
                {filePath ? (
                  <span className="min-w-0 flex-1 truncate font-mono text-12 text-ink-3">
                    {filePath}
                  </span>
                ) : (
                  <span className="flex-1" />
                )}
                <button
                  type="button"
                  onClick={() => setDiffOpen(true)}
                  className="shrink-0 rounded-[6px] border border-line-strong px-2 py-0.5 text-12 text-ink-2 hover:bg-surface-2"
                >
                  Diff 视图
                </button>
              </div>
              <div className="ade-diff rounded-[7px] bg-surface-2 p-2">
                {diffLines(diff).map((line, index) =>
                  line.kind === 'add' ? (
                    <span key={index} className="add">
                      {line.text}
                    </span>
                  ) : line.kind === 'del' ? (
                    <span key={index} className="del">
                      {line.text}
                    </span>
                  ) : line.kind === 'hunk' ? (
                    <span key={index} className="hunk block">
                      {line.text}
                    </span>
                  ) : (
                    <span key={index} className="block">
                      {line.text}
                    </span>
                  ),
                )}
              </div>
            </div>
          ) : null}
          {outputText ? (
            <div className="px-3 py-2">
              <p className="mb-1 text-12 text-ink-3">输出</p>
              <pre className="ade-diff max-h-72 overflow-auto text-ink-2">{outputText}</pre>
            </div>
          ) : null}
        </div>
      ) : null}

      {asking && !hideActions ? (
        <div className="border-t border-line bg-surface-2 px-3 py-2.5">
          <p className="mb-1 flex min-w-0 items-center gap-1.5 text-13 font-medium text-ink">
            <span className="shrink-0 text-warn" aria-hidden="true">
              ⓘ
            </span>
            <span className="min-w-0 truncate">等你回答</span>
          </p>
          <p className="mb-2 min-w-0 whitespace-pre-wrap break-words text-13 leading-relaxed text-ink [overflow-wrap:anywhere]">
            {question?.question || '（模型想问你一件事）'}
          </p>
          {options.length > 0 ? (
            <div className="mb-2 flex min-w-0 flex-wrap items-center gap-2">
              {options.map((option) => (
                <button
                  key={option}
                  type="button"
                  disabled={deciding}
                  onClick={() => onAnswer?.(question?.input_id ?? '', tool.call_id, option)}
                  className="min-h-7 max-w-full whitespace-normal break-words rounded-[var(--radius-control)] border border-line-strong bg-surface px-3 py-1 text-left text-13 text-ink-2 [overflow-wrap:anywhere] hover:bg-surface-2 disabled:opacity-60"
                >
                  {option}
                </button>
              ))}
            </div>
          ) : null}
          <div className="flex min-w-0 items-center gap-2">
            <input
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && draft.trim()) onAnswer?.(question?.input_id ?? '', tool.call_id, draft.trim())
              }}
              placeholder="直接回答（可选）"
              className="min-w-0 flex-1 rounded-[var(--radius-control)] border border-line bg-surface px-2 py-1 text-13 text-ink outline-none"
            />
            <button
              type="button"
              disabled={deciding || !draft.trim()}
              onClick={() => onAnswer?.(question?.input_id ?? '', tool.call_id, draft.trim())}
              className="h-7 shrink-0 rounded-[var(--radius-control)] bg-[#16181d] px-3 text-13 font-medium text-white hover:bg-[#26292e] disabled:opacity-60"
            >
              回答
            </button>
          </div>
        </div>
      ) : null}

      {awaiting && !hideActions ? (
        <div className="border-t border-line bg-surface-2 px-3 py-2.5">
          <p className="mb-1 flex min-w-0 items-center gap-1.5 text-13 font-medium text-ink">
            <span className="shrink-0 text-warn" aria-hidden="true">
              ⓘ
            </span>
            <span className="min-w-0 truncate">待确认 · {tool.name}</span>
          </p>
          {summary ? (
            <pre className="mb-2 whitespace-pre-wrap break-all rounded-[7px] border border-line bg-surface px-2 py-1.5 font-mono text-12 text-ink-2">
              {tool.name === 'bash' ? summary : `修改 ${summary}`}
            </pre>
          ) : null}
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={deciding}
              onClick={() => onDecide?.(tool.call_id, 'approve')}
              className="h-7 rounded-[var(--radius-control)] bg-[#16181d] px-3 text-13 font-medium text-white hover:bg-[#26292e] disabled:opacity-60"
            >
              允许一次
            </button>
            <button
              type="button"
              disabled={deciding}
              onClick={() => onDecide?.(tool.call_id, 'always')}
              className="h-7 rounded-[var(--radius-control)] border border-line-strong bg-surface px-3 text-13 text-ink-2 hover:bg-surface-2 disabled:opacity-60"
            >
              本会话始终允许
            </button>
            <button
              type="button"
              disabled={deciding}
              onClick={() => onDecide?.(tool.call_id, 'deny')}
              className="min-w-[44px] shrink-0 rounded-[var(--radius-control)] px-2 text-13 text-bad hover:bg-[color-mix(in_srgb,var(--ade-bad)_8%,transparent)] disabled:opacity-60 md:min-w-0 md:px-0 md:hover:bg-transparent md:hover:underline"
            >
              拒绝
            </button>
          </div>
        </div>
      ) : null}

      <DiffView
        open={diffOpen}
        title={filePath || `${tool.name || '工具'} 改动`}
        path={filePath || undefined}
        diff={diff}
        added={added ?? undefined}
        removed={removed ?? undefined}
        onClose={() => setDiffOpen(false)}
      />
    </div>
  )
}

function prettyArguments(raw: string): string {
  try {
    return JSON.stringify(JSON.parse(raw), null, 2)
  } catch {
    return raw
  }
}

function safeStringify(value: unknown): string {
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}
