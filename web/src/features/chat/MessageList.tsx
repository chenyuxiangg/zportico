import type { ApprovalDecision, Message } from '../../api/types'
import { Markdown } from '../../components/Markdown'
import { ErrorBar } from './ErrorBar'
import { MessageBubble, isRenderable } from './MessageBubble'
import { ReasoningBlock } from './ReasoningBlock'
import { ToolCallCard } from './ToolCallCard'
import { callIdOf, pairToolResults } from './toolItems'
import { UsageBadge } from './UsageBadge'
import type { StreamState } from './streamReducer'

interface MessageListProps {
  messages: Message[]
  /** 刚发出去、还没落库的用户消息。 */
  pendingUser: string | null
  /** 正在生成的那条助手消息。 */
  stream: StreamState
  onRetry?: () => void
  /** 对挂起的工具调用做决定。 */
  onDecideTool?: (callId: string, decision: ApprovalDecision) => void
  /** 正在提交决定。 */
  decidingTool?: boolean
  /** 还在等确认的 call_id（刷新后历史里的卡片也要能批准）。 */
  pendingCallIds?: Set<string>
}

/** 中间的消息流。 */
export function MessageList({
  messages,
  pendingUser,
  stream,
  onRetry,
  onDecideTool,
  decidingTool,
  pendingCallIds,
}: MessageListProps) {
  const empty = messages.length === 0 && !pendingUser && stream.status === 'idle'
  // 调用与结果在库里是两条记录：结果并进调用卡片，单独的结果条目不再重复渲染
  const { outputs, merged } = pairToolResults(messages)
  const visible = messages.filter((message) => isRenderable(message) && !merged.has(message.id))

  return (
    <div className="mx-auto flex w-full max-w-3xl flex-1 flex-col gap-5 overflow-y-auto px-5 py-6">
      {empty ? (
        <div className="mx-auto mt-16 max-w-md text-center text-sm text-slate-400">
          <p className="mb-1 text-base font-medium text-slate-600">开始一段对话</p>
          <p>左侧选择或新建会话，顶栏挑一个模型，然后在下面提问。</p>
        </div>
      ) : null}

      {visible.map((message) => (
        <MessageBubble
          key={message.id}
          message={message}
          onRetry={onRetry}
          outputItem={
            message.item_type === 'function_call' ? outputs.get(callIdOf(message)) : undefined
          }
          pendingCallIds={pendingCallIds}
          onDecideTool={onDecideTool}
          decidingTool={decidingTool}
        />
      ))}

      {pendingUser ? (
        <div className="flex justify-end">
          <div className="max-w-[85%] whitespace-pre-wrap rounded-2xl rounded-br-sm bg-portico-600 px-4 py-2.5 text-sm leading-relaxed text-white">
            {pendingUser}
          </div>
        </div>
      ) : null}

      {stream.status !== 'idle' ? (
        <div className="flex flex-col gap-1" aria-live="polite" aria-busy={stream.status === 'streaming'}>
          {stream.reasoning ? <ReasoningBlock content={stream.reasoning} /> : null}

          {stream.tools.map((tool) => (
            <ToolCallCard
              key={tool.call_id}
              tool={tool}
              onDecide={onDecideTool}
              deciding={decidingTool}
            />
          ))}

          {stream.text ? (
            <div className="max-w-[85%] text-sm leading-relaxed text-slate-800">
              <Markdown>{stream.text}</Markdown>
            </div>
          ) : stream.status === 'streaming' ? (
            <p className="text-sm text-slate-400">正在思考…</p>
          ) : null}

          {stream.citations.length > 0 ? (
            <ul className="flex flex-wrap gap-2">
              {stream.citations.map((citation, index) => (
                <li
                  key={`${citation.doc_id}-${index}`}
                  className="rounded-md bg-slate-100 px-2 py-1 text-xs text-slate-600"
                >
                  {citation.heading ? `${citation.title} · ${citation.heading}` : citation.title}
                </li>
              ))}
            </ul>
          ) : null}

          {stream.error ? (
            <ErrorBar
              code={stream.error.code}
              message={stream.error.message}
              retryable={stream.error.retryable}
              onRetry={onRetry}
            />
          ) : null}

          {stream.stopped ? <p className="text-xs text-slate-400">已停止</p> : null}

          <UsageBadge usage={stream.usage} />
        </div>
      ) : null}
    </div>
  )
}
