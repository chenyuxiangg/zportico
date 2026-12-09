import { Button } from '../../components/Button'
import type { ApprovalDecision } from '../../api/types'
import type { ToolCallState } from './streamReducer'

interface ToolCallCardProps {
  tool: ToolCallState
  /** 挂起时给不给按钮（历史里的旧卡片不该再出现按钮）。 */
  onDecide?: (callId: string, decision: ApprovalDecision) => void
  /** 正在提交决定，按钮置灰。 */
  deciding?: boolean
}

const STATUS_LABEL: Record<string, string> = {
  ok: '已完成',
  error: '执行失败',
  invalid: '参数不合法',
  denied: '已拒绝',
  timeout: '超时',
  pending: '待确认',
}

function label(status: string | undefined, output: unknown): string {
  if (status && STATUS_LABEL[status]) return STATUS_LABEL[status]
  if (status) return status
  return output !== undefined ? '已完成' : '调用中'
}

/** 工具调用卡片：参数、审批按钮、结果。 */
export function ToolCallCard({ tool, onDecide, deciding }: ToolCallCardProps) {
  const status = label(tool.status, tool.output)
  const awaiting = Boolean(tool.awaitingApproval && onDecide)
  return (
    <div className="mb-2 rounded-lg border border-slate-200 bg-white">
      <div className="flex items-center gap-2 border-b border-slate-200 px-3 py-2 text-xs">
        <span className="font-semibold text-slate-700">{tool.name || '工具调用'}</span>
        <span className="text-slate-400">{status}</span>
        {tool.requires_approval ? (
          <span className="rounded bg-amber-100 px-1.5 py-0.5 text-amber-700">需确认</span>
        ) : null}
      </div>
      {tool.arguments ? (
        <pre className="overflow-x-auto px-3 py-2 text-xs text-slate-600">
          <code>{tool.arguments}</code>
        </pre>
      ) : null}
      {awaiting ? (
        <div className="border-t border-amber-200 bg-amber-50 px-3 py-2">
          <p className="mb-2 text-xs text-amber-800">
            {tool.reason || '这个工具需要你确认后才会执行。'}
          </p>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="primary"
              disabled={deciding}
              onClick={() => onDecide?.(tool.call_id, 'approve')}
            >
              批准
            </Button>
            <Button
              variant="secondary"
              disabled={deciding}
              onClick={() => onDecide?.(tool.call_id, 'always')}
            >
              本会话始终允许
            </Button>
            <Button
              variant="ghost"
              disabled={deciding}
              onClick={() => onDecide?.(tool.call_id, 'deny')}
            >
              拒绝
            </Button>
          </div>
        </div>
      ) : null}
      {tool.output !== undefined ? (
        <pre className="overflow-x-auto border-t border-slate-200 px-3 py-2 text-xs text-slate-600">
          <code>{safeStringify(tool.output)}</code>
        </pre>
      ) : null}
    </div>
  )
}

function safeStringify(value: unknown): string {
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}
