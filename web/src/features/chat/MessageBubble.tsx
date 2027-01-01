import type { ApprovalDecision, Message } from '../../api/types'
import { Markdown } from '../../components/Markdown'
import { attachmentUrl, referencedAttachments } from './attachments'
import { ErrorBar } from './ErrorBar'
import { isFailedMessage, isSuspiciousEnd, messageError } from './messageFailure'
import { ReasoningBlock } from './ReasoningBlock'
import { ToolCallCard, type PendingQuestion } from './ToolCallCard'
import { readToolFailure } from './toolFailure'
import { UsageBadge } from './UsageBadge'

/** 把消息里的文本片段拼起来。 */
export function messageText(message: Message): string {
  return message.content
    .filter((part) => part.type === 'text')
    .map((part) => part.text ?? '')
    .join('')
}

/**
 * 历史消息里的附件（对齐 DSH 的 attachment）。
 *
 * 库里只存引用，所以这里按 session + id 拼地址去取；图片显示缩略图（点开原图），
 * 其它按文件名 + 大小做成可点的胶囊。取不到的（已删除）退化成一行说明。
 */
function MessageAttachments({
  message,
  sessionId,
}: {
  message: Message
  sessionId?: string | null
}) {
  const refs = referencedAttachments(message.content)
  if (refs.length === 0) return null
  const sid = sessionId ?? message.session_id
  const images = refs.filter((ref) => ref.isImage)
  const files = refs.filter((ref) => !ref.isImage)
  return (
    <div className="flex flex-col gap-1.5">
      {images.length > 0 ? (
        <div className="flex flex-wrap gap-1.5">
          {images.map((ref) => (
            <a
              key={ref.id}
              href={attachmentUrl(sid, ref.id)}
              target="_blank"
              rel="noreferrer"
              title={ref.filename}
              className="block overflow-hidden rounded-[10px] border border-line focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
            >
              <img
                src={attachmentUrl(sid, ref.id)}
                alt={ref.filename}
                loading="lazy"
                className="max-h-56 max-w-full object-contain"
              />
            </a>
          ))}
        </div>
      ) : null}
      {files.map((ref) => (
        <a
          key={ref.id}
          href={attachmentUrl(sid, ref.id)}
          target="_blank"
          rel="noreferrer"
          title={ref.filename}
          className="inline-flex max-w-[16rem] items-center gap-1.5 rounded-[var(--radius-control)] border border-line bg-surface-2 px-2 py-1 text-12 text-ink-2 hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          <span className="min-w-0 truncate">{ref.filename}</span>
        </a>
      ))}
    </div>
  )
}

interface MessageBubbleProps {
  message: Message
  onRetry?: (turnId?: string) => void
  /** 这条调用对应的结果条目（库里是另一条记录，界面上并成一张卡片）。 */
  outputItem?: Message
  /** 还在等确认的 call_id：历史里的工具卡片据此显示审批按钮（刷新后也管用）。 */
  pendingCallIds?: Set<string>
  onDecideTool?: (callId: string, decision: ApprovalDecision) => void
  /** 回答一条提问（提问通道）。 */
  onAnswerQuestion?: (inputId: string, callId: string, answer: string) => void
  /** 这条调用对应的待回答提问（服务端轮询回来的）。 */
  pendingQuestion?: PendingQuestion | null
  decidingTool?: boolean
  sessionId?: string | null
  /** 这一条属于当前会话的最后一轮（只有最后一轮可以重新生成 / 编辑重发）。 */
  isLastTurn?: boolean
  /** 正在生成时不允许再改这一轮。 */
  streaming?: boolean
  /** 重新生成这一轮（服务端会先回溯掉旧轮）。 */
  onRegenerate?: (turnId: string) => void
  /** 把这一轮的用户消息放进输入框，发送时替换旧轮。 */
  onEdit?: (turnId: string, text: string) => void
  /** 手机端：审批/提问按钮由底部抽屉接管，卡片里不重复渲染。 */
  hidePendingActions?: boolean
}

/** 历史消息：用户消息右对齐，助手消息左对齐并渲染推理、工具与计量。 */
export function MessageBubble({
  message,
  onRetry,
  outputItem,
  pendingCallIds,
  onDecideTool,
  onAnswerQuestion,
  pendingQuestion,
  decidingTool,
  sessionId,
  isLastTurn = false,
  streaming = false,
  onRegenerate,
  onEdit,
  hidePendingActions = false,
}: MessageBubbleProps) {
  if (message.role === 'user') {
    const text = messageText(message)
    // 自动续行注入的 goal round 指令：历史里保留，但界面上收成一个小标记。
    if (text.startsWith('<goal_round>')) {
      const round = /Round:\s*(\d+)\/(\d+)/.exec(text)
      return (
        <div className="flex justify-center py-0.5">
          <span className="rounded-full border border-line bg-surface-2 px-2.5 py-0.5 text-11 text-ink-3">
            目标续行{round ? ` · 第 ${round[1]}/${round[2]} 轮` : ''}
          </span>
        </div>
      )
    }
    const refs = referencedAttachments(message.content)
    return (
      <div className="flex flex-col items-end gap-1">
        {refs.length > 0 ? <MessageAttachments message={message} sessionId={sessionId} /> : null}
        {text ? (
          <div className="ade-wrap-text max-w-[80%] rounded-[14px] rounded-br-[4px] bg-accent px-3.5 py-2 text-14 leading-relaxed text-white">
            {text}
          </div>
        ) : null}
        {isLastTurn && onEdit && text && !streaming ? (
          <div className="flex items-center gap-2 pr-1 text-12 text-ink-3">
            <button
              type="button"
              onClick={() => onEdit(message.turn_id ?? '', text)}
              className="rounded px-1 py-0.5 hover:bg-surface-2 hover:text-ink"
            >
              编辑并重发
            </button>
          </div>
        ) : null}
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
    // 结构化错误：服务端给 `{ name, code, reason? }`，界面按 code 判别（判据 11）。
    const failure = readToolFailure(vendor)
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
            error: failure ?? undefined,
          }}
          sessionId={sessionId}
          onDecide={onDecideTool}
          onAnswer={onAnswerQuestion}
          pendingQuestion={pendingQuestion}
          deciding={decidingTool}
          hideActions={hidePendingActions}
        />
      </div>
    )
  }

  const failure = messageError(message)

  const collapsed =
    (((message.meta ?? {}).vendor as Record<string, unknown> | undefined)?.[
      'portico.kind'
    ] ?? '') === 'filler_collapsed'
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

      <MessageAttachments message={message} sessionId={sessionId} />

      {collapsed ? (
        <div className="w-full text-14 italic leading-relaxed text-ink-3">
          （模型在复述动作，这段正文已折叠）
        </div>
      ) : message.content.some((part) => part.type === 'text') ? (
        <div className="w-full text-14 leading-relaxed text-ink">
          <Markdown>{messageText(message)}</Markdown>
        </div>
      ) : null}

      {isSuspiciousEnd(message) ? (
        <p className="flex items-start gap-1.5 text-12 text-warn">
          <span aria-hidden="true">⚠</span>
          <span>
            这一轮停在「：」后面，没有继续调用工具（模型只回了计划）。
            回一句「继续」它就会接着做。
          </span>
        </p>
      ) : null}

      {isFailedMessage(message) ? (
        <ErrorBar
          code={failure?.code ?? 'message_error'}
          message={failure?.message ?? '这条消息没有完成。'}
          retryable={(failure?.retryable ?? true) && isLastTurn}
          onRetry={isLastTurn ? () => onRetry?.(message.turn_id ?? undefined) : undefined}
        />
      ) : null}

      <UsageBadge usage={message.usage} />

      {isLastTurn &&
      onRegenerate &&
      message.turn_id &&
      !streaming &&
      (!isFailedMessage(message) || message.status === 'cancelled') ? (
        <div className="flex items-center gap-2 text-12 text-ink-3">
          <button
            type="button"
            onClick={() => onRegenerate(message.turn_id ?? '')}
            className="rounded px-1 py-0.5 hover:bg-surface-2 hover:text-ink"
            title="删掉这一轮的回答，用同一个问题重新生成"
          >
            重新生成
          </button>
        </div>
      ) : null}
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
