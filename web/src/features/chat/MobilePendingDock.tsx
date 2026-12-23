import { useEffect, useState } from 'react'
import { AlertCircle, MessageCircleQuestion } from 'lucide-react'

import type { ApprovalDecision, HumanInput, ToolApproval } from '../../api/types'

interface MobilePendingDockProps {
  approvals: ToolApproval[]
  questions: HumanInput[]
  deciding: boolean
  onDecide: (callId: string, decision: ApprovalDecision) => void
  onAnswer: (inputId: string, callId: string, answer: string) => void
}

function argSummary(args: Record<string, unknown>): string {
  for (const key of ['command', 'path', 'pattern']) {
    const value = args[key]
    if (typeof value === 'string' && value.trim()) {
      return value.length > 90 ? `${value.slice(0, 90)}…` : value
    }
  }
  return ''
}

/**
 * 手机端待处理抽屉：贴在输入条上方。
 *
 * 审批卡在消息流里可能被滚出屏幕，键盘弹起时更甚。这里不复制完整工具卡，
 * 只给「是什么 + 三个决定按钮」；细节仍可回到消息里的卡片展开看。
 */
export function MobilePendingDock({
  approvals,
  questions,
  deciding,
  onDecide,
  onAnswer,
}: MobilePendingDockProps) {
  const approval = approvals[0]
  const question = approval ? undefined : questions[0]
  const [draft, setDraft] = useState('')
  const total = approvals.length + questions.length

  useEffect(() => {
    setDraft('')
  }, [question?.input_id])

  if (!approval && !question) return null

  return (
    <div
      data-testid="mobile-pending-dock"
      className="shrink-0 border-t border-warn/30 bg-warn-soft px-3 py-2"
    >
      <div className="mb-1 flex items-center gap-1.5 text-12 text-warn">
        {approval ? (
          <AlertCircle className="h-3.5 w-3.5" aria-hidden="true" />
        ) : (
          <MessageCircleQuestion className="h-3.5 w-3.5" aria-hidden="true" />
        )}
        <span className="font-medium">
          {approval ? '工具等待确认' : '等你回答'}
        </span>
        {total > 1 ? <span className="text-11">· 共 {total} 项</span> : null}
      </div>

      {approval ? (
        <>
          <p className="mb-1.5 truncate text-12 text-ink" title={argSummary(approval.arguments)}>
            <span className="font-medium">{approval.name}</span>
            {argSummary(approval.arguments) ? (
              <span className="ml-1.5 font-mono text-ink-3">{argSummary(approval.arguments)}</span>
            ) : null}
          </p>
          <div className="flex flex-wrap items-center gap-1.5">
            <button
              type="button"
              disabled={deciding}
              onClick={() => onDecide(approval.call_id, 'approve')}
              className="h-11 rounded-[7px] bg-[#16181d] px-3 text-13 font-medium text-white disabled:opacity-60"
            >
              允许一次
            </button>
            <button
              type="button"
              disabled={deciding}
              onClick={() => onDecide(approval.call_id, 'always')}
              className="h-11 rounded-[7px] border border-line-strong bg-surface px-3 text-13 text-ink-2 disabled:opacity-60"
            >
              本会话始终允许
            </button>
            <button
              type="button"
              disabled={deciding}
              onClick={() => onDecide(approval.call_id, 'deny')}
              className="h-11 rounded-[7px] px-2 text-13 text-bad disabled:opacity-60"
            >
              拒绝
            </button>
          </div>
        </>
      ) : null}

      {question ? (
        <>
          <p className="mb-1.5 whitespace-pre-wrap break-words text-12 text-ink">
            {question.question || '（模型想问你一件事）'}
          </p>
          {question.options.length > 0 ? (
            <div className="mb-1.5 flex flex-wrap gap-1.5">
              {question.options.map((option) => (
                <button
                  key={option}
                  type="button"
                  disabled={deciding}
                  onClick={() => onAnswer(question.input_id, question.call_id, option)}
                  className="h-11 rounded-[7px] border border-line-strong bg-surface px-3 text-13 text-ink-2 disabled:opacity-60"
                >
                  {option}
                </button>
              ))}
            </div>
          ) : null}
          <div className="flex items-center gap-1.5">
            <input
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && draft.trim()) {
                  onAnswer(question.input_id, question.call_id, draft.trim())
                }
              }}
              placeholder="直接回答（可选）"
              aria-label="回答问题"
              className="h-11 min-w-0 flex-1 rounded-[7px] border border-line bg-surface px-2 text-13 text-ink outline-none"
            />
            <button
              type="button"
              disabled={deciding || !draft.trim()}
              onClick={() => onAnswer(question.input_id, question.call_id, draft.trim())}
              className="h-11 rounded-[7px] bg-[#16181d] px-3 text-13 font-medium text-white disabled:opacity-60"
            >
              回答
            </button>
          </div>
        </>
      ) : null}
    </div>
  )
}
