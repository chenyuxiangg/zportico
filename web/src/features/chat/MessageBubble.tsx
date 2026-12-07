import type { Message } from '../../api/types'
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

interface MessageBubbleProps {
  message: Message
  onRetry?: () => void
}

/** 历史消息：用户消息右对齐，助手消息左对齐并渲染推理、工具与计量。 */
export function MessageBubble({ message, onRetry }: MessageBubbleProps) {
  if (message.role === 'user') {
    return (
      <div className="flex justify-end">
        <div className="max-w-[85%] whitespace-pre-wrap rounded-2xl rounded-br-sm bg-portico-600 px-4 py-2.5 text-sm leading-relaxed text-white">
          {messageText(message)}
        </div>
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
        <div className="max-w-[85%] text-sm leading-relaxed text-slate-800">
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
