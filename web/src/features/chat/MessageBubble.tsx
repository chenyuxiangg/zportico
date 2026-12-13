import type { ApprovalDecision, Message } from '../../api/types'
import { Markdown } from '../../components/Markdown'
import { ErrorBar } from './ErrorBar'
import { ReasoningBlock } from './ReasoningBlock'
import { ToolCallCard } from './ToolCallCard'
import { UsageBadge } from './UsageBadge'

/** 把消息里的文本片段拼起来。 */
export function messageText(message: Message): string {
  return message.content
    .filter((part) => part.type === 'text')
    .map((part) => part.text ?? '')
    .join('')
}

/** 这条消息在界面上有没有东西可显示（工具条目要按 item_type 单独渲染）。 */
export function isRenderable(message: Message): boolean {
  if (message.item_type && message.item_type !== 'message') return true
  return message.content.some((part) => part.type === 'text' || part.type === 'reasoning')
}

interface MessageBubbleProps {
  message: Message
  onRetry?: () => void
  /** 这条调用对应的结果条目（库里是另一条记录，界面上并成一张卡片）。 */
  outputItem?: Message
  /** 还在等确认的 call_id：历史里的工具卡片据此显示审批按钮（刷新后也管用）。 */
  pendingCallIds?: Set<string>
  onDecideTool?: (callId: string, decision: ApprovalDecision) => void
  decidingTool?: boolean
  sessionId?: string | null
}

/** 历史消息：用户消息右对齐，助手消息左对齐并渲染推理、工具与计量。 */
export function MessageBubble({
  message,
  onRetry,
  outputItem,
  pendingCallIds,
  onDecideTool,
  decidingTool,
  sessionId,
}: MessageBubbleProps) {
  if (message.role === 'user') {
    const text = messageText(message)
    // 自动续行注入的 goal round 指令：历史里保留，但界面上收成一个小标记。
    if (text.startsWith('<goal_round>')) {
      const round = /Round:\s*(\d+)\/(\d+)/.exec(text)
      return (
        <div className="flex justify-center py-0.5">
          <span className="rounded-full border border-line bg-surface-2 px-2.5 py-0.5 text-[10.5px] text-ink-3">
            目标续行{round ? ` · 第 ${round[1]}/${round[2]} 轮` : ''}
          </span>
        </div>
      )
    }
    return (
      <div className="flex justify-end">
        <div className="max-w-[80%] whitespace-pre-wrap rounded-[14px] rounded-br-[4px] bg-accent px-3.5 py-2 text-14 leading-relaxed text-white">
          {text}
        </div>
      </div>
    )
  }

  // 工具调用与结果在库里是独立条目（item_type），内容区是空的
  if (message.item_type === 'function_call' || message.item_type === 'function_call_output') {
    const meta = message.meta ?? {}
    const callId = String(meta.call_id ?? message.id)
    // 结果要么是自己（单独渲染的结果条目），要么是配对的另一条记录
    const result = message.item_type === 'function_call_output' ? message : outputItem
    const resultMeta = result?.meta ?? {}
    const vendor = resultMeta.vendor as Record<string, unknown> | undefined
    const vendorMeta = (vendor?.meta ?? {}) as Record<string, unknown>
    // 已经有结果就不再给按钮：审批记录是按 5 秒轮询的，可能慢一拍才更新
    const awaiting = !result && Boolean(pendingCallIds?.has(callId))
    return (
      <div className="flex flex-col gap-1">
        <ToolCallCard
          tool={{
            call_id: callId,
            name: String(meta.name ?? resultMeta.name ?? '工具调用'),
            arguments: safeStringify(meta.arguments),
            requires_approval: awaiting,
            awaitingApproval: awaiting,
            reason: '这个工具需要你确认后才会执行。',
            output: result ? messageText(result) : undefined,
            status: result ? String(vendor?.status ?? 'ok') : awaiting ? '待确认' : undefined,
            meta: vendorMeta,
          }}
          sessionId={sessionId}
          onDecide={onDecideTool}
          deciding={decidingTool}
        />
      </div>
    )
  }

  return (
    <div className="flex flex-col gap-1">
      {message.content
        .filter((part) => part.type === 'reasoning')
        .map((part, index) => (
          <ReasoningBlock key={`reasoning-${index}`} content={part.text ?? ''} />
        ))}

      {message.content
        .filter((part) => part.type === 'tool_call')
        .map((part, index) => (
          <ToolCallCard
            key={`tool-${index}`}
            tool={{
              call_id: String(part.call_id ?? index),
              name: String(part.name ?? '工具调用'),
              arguments:
                typeof part.arguments === 'string'
                  ? part.arguments
                  : safeStringify(part.arguments),
              requires_approval: Boolean(part.requires_approval),
            }}
          />
        ))}

      {message.content.some((part) => part.type === 'text') ? (
        <div className="w-full text-14 leading-relaxed text-ink">
          <Markdown>{messageText(message)}</Markdown>
        </div>
      ) : null}

      {message.status === 'error' ? (
        <ErrorBar
          code="message_error"
          message="这条消息没有完成。"
          retryable
          onRetry={onRetry}
        />
      ) : null}

      <UsageBadge usage={message.usage} />
    </div>
  )
}

function safeStringify(value: unknown): string {
  if (value === undefined || value === null) return ''
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}
