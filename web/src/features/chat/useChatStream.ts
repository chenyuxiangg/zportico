import { useCallback, useEffect, useReducer, useRef, useState } from 'react'

import { ApiError, api } from '../../api/client'
import { decodeFrame } from '../../api/sse'
import { streamChatWithResume, type StreamCursor } from '../../api/stream'
import type {
  ApprovalDecision,
  ChatRequestContent,
  ChatStreamRequest,
  RequestOverrides,
  StreamEvent,
  ToolSpec,
} from '../../api/types'
import { scheduleFrame } from '../../lib/schedule'
import { initialStreamState, streamReducer } from './streamReducer'

export interface SendOptions {
  text: string
  /** 附件引用（已上传完成的）；没有就不带。 */
  attachments?: ChatRequestContent[]
  sessionId?: string | null
  model?: string | null
  /** 本次请求带上哪些工具（网关已注册的）。 */
  tools?: ToolSpec[]
  /** 本会话的请求级配置与凭证；null 表示不带。 */
  overrides?: RequestOverrides | null
  /** 采样参数（如思考强度档位）；不给就不带。 */
  params?: Record<string, unknown>
}

export interface UseChatStreamOptions {
  /** 一次生成结束（成功、失败或被停止）时调用。 */
  onSettled?: () => void
}

/** 提交审批决定时要带上的上下文：恢复请求第二轮仍然要用同一个模型与工具表。 */
export interface DecideOptions {
  sessionId?: string | null
  model?: string | null
  tools?: ToolSpec[]
  overrides?: RequestOverrides | null
  /** 采样参数（如思考强度档位）；不给就不带。 */
  params?: Record<string, unknown>
}

/**
 * 当前会话的流式状态。
 *
 * 服务端数据走 TanStack Query，这里只管正在生成的那一条消息：
 * 增量按动画帧合并后再写状态，断线自动续传一次。
 */
export function useChatStream(options: UseChatStreamOptions = {}) {
  const [state, dispatch] = useReducer(streamReducer, initialStreamState)
  /** 只表示「本端 POST 通道」在跑；同步流折叠出来的 streaming 不算。 */
  const [localStreaming, setLocalStreaming] = useState(false)

  const controllerRef = useRef<AbortController | null>(null)
  const pendingRef = useRef({ text: '', reasoning: '' })
  const cancelRef = useRef<(() => void) | null>(null)
  const cursorRef = useRef<StreamCursor>({})
  /** 这一轮期间页面是否被挂起过：挂起导致的断流不算错误。 */
  const wasHiddenRef = useRef(false)
  const onSettledRef = useRef(options.onSettled)

  useEffect(() => {
    onSettledRef.current = options.onSettled
  }, [options.onSettled])

  /** 把攒着的增量写进状态。 */
  const flush = useCallback(() => {
    if (cancelRef.current) {
      cancelRef.current()
      cancelRef.current = null
    }
    const pending = pendingRef.current
    if (!pending.text && !pending.reasoning) return
    pendingRef.current = { text: '', reasoning: '' }
    dispatch({ type: 'delta', text: pending.text, reasoning: pending.reasoning })
  }, [])

  /** 攒增量，等下一帧再写状态。 */
  const schedule = useCallback(() => {
    if (cancelRef.current) return
    cancelRef.current = scheduleFrame(() => {
      cancelRef.current = null
      flush()
    })
  }, [flush])

  /** 跑一次流式请求（普通提问与审批恢复共用）。 */
  const run = useCallback(
    async (request: ChatStreamRequest, controller: AbortController) => {
      cursorRef.current = {}
      wasHiddenRef.current = false
      setLocalStreaming(true)
      dispatch({ type: 'start' })
      try {
        const result = await streamChatWithResume({
          body: request,
          signal: controller.signal,
          cursor: cursorRef.current,
          onFrame: (frame) => {
            const event = decodeFrame(frame)
            if (!event) return
            if (event.type === 'text.delta') {
              pendingRef.current.text += event.data.text ?? ''
              schedule()
              return
            }
            if (event.type === 'reasoning.delta') {
              pendingRef.current.reasoning += event.data.text ?? ''
              schedule()
              return
            }
            // 其余事件不涉及增量，先把待写增量落盘，保证顺序
            flush()
            dispatch({ type: 'event', event })
          },
        })
        flush()
        if (!result.completed) {
          // 页面在后台被冻结/掐 TCP 是常态：这一轮已交给服务端继续跑，
          // 回前台由 ChatPage 按同步流重放，不在这里报“连接中断”。
          if (wasHiddenRef.current || document.visibilityState === 'hidden') {
            dispatch({ type: 'reset' })
          } else {
            dispatch({
              type: 'fail',
              code: 'stream_interrupted',
              message: '连接中断，请重新生成。',
              retryable: true,
            })
          }
        }
      } catch (err) {
        const detached = wasHiddenRef.current || document.visibilityState === 'hidden'
        if (detached) {
          // 页面被挂起导致的断流：本地半成品直接丢掉，回前台按同步流整轮重放。
          pendingRef.current = { text: '', reasoning: '' }
          dispatch({ type: 'reset' })
        } else if (controller.signal.aborted) {
          flush()
          dispatch({ type: 'abort' })
        } else {
          flush()
          const apiError = err instanceof ApiError ? err : null
          dispatch({
            type: 'fail',
            code: apiError?.code ?? 'stream_error',
            message: apiError?.message ?? '连接中断，请重新生成。',
            retryable: apiError?.retryable ?? true,
          })
        }
      } finally {
        controllerRef.current = null
        setLocalStreaming(false)
        onSettledRef.current?.()
      }
    },
    [flush, schedule],
  )

  const send = useCallback(
    async ({ text, attachments, sessionId, model, tools, overrides, params }: SendOptions) => {
      const controller = new AbortController()
      controllerRef.current = controller
      // 附件引用排在内联正文之后：`type: text` 只有一段时网关仍按纯文本处理。
      const content: ChatRequestContent[] = [
        ...(text ? [{ type: 'text' as const, text }] : []),
        ...(attachments ?? []),
      ]
      const request: ChatStreamRequest = {
        ...(sessionId ? { session_id: sessionId } : {}),
        ...(model ? { model } : {}),
        ...(tools && tools.length > 0 ? { tools } : {}),
        ...(overrides ? { overrides } : {}),
        ...(params && Object.keys(params).length > 0 ? { params } : {}),
        items: [{ type: 'message', role: 'user', content }],
      }
      await run(request, controller)
    },
    [run],
  )

  /**
   * 对挂起的工具调用做决定，然后接着把这一轮跑完。
   *
   * 先走审批端点落库（同一个决定重复提交是幂等的），再发一次带 `tool_decisions`
   * 的请求——网关会跳过首轮模型调用，直接处理历史末尾那条没结果的调用。
   */
  const decideTool = useCallback(
    async (callId: string, decision: ApprovalDecision, options: DecideOptions = {}) => {
      const { sessionId, model, tools, overrides, params } = options
      if (!sessionId || controllerRef.current) return
      const controller = new AbortController()
      controllerRef.current = controller
      dispatch({ type: 'toolDecided', callId, decision })
      try {
        await api.decideToolApproval(sessionId, callId, decision)
      } catch (err) {
        controllerRef.current = null
        dispatch({
          type: 'fail',
          code: err instanceof ApiError ? err.code : 'approval_failed',
          message: err instanceof Error ? err.message : '提交审批失败',
          retryable: false,
        })
        return
      }
      await run(
        {
          session_id: sessionId,
          ...(model ? { model } : {}),
          ...(tools && tools.length > 0 ? { tools } : {}),
          ...(overrides ? { overrides } : {}),
          ...(params && Object.keys(params).length > 0 ? { params } : {}),
          tool_decisions: { [callId]: decision },
        },
        controller,
      )
    },
    [run],
  )

  /**
   * 停止：先让服务端真正取消这一轮，再断开本地 fetch。
   *
   * 只 abort 本地请求是不够的：网关仍在跑模型与工具，刷新过页面后本地连
   * controller 都没有。服务端 `/chat/stop` 才是真正的取消入口。
   */
  const stop = useCallback(async (sessionId?: string | null) => {
    if (sessionId) {
      try {
        await api.stopChat(sessionId)
      } catch {
        /* 服务端没在跑（或已结束）时不用打扰用户，继续本地 abort */
      }
    }
    controllerRef.current?.abort()
  }, [])

  const reset = useCallback(() => {
    flush()
    dispatch({ type: 'reset' })
  }, [flush])

  useEffect(() => () => {
    controllerRef.current?.abort()
  }, [])

  // iOS 切后台/锁屏会冻结页面并掐断连接。这里主动 detach：本地不再假装
  // “正在生成”，服务端把这一轮跑完；回前台由 ChatPage 按轮重放。
  useEffect(() => {
    const onVisibilityChange = () => {
      if (document.visibilityState !== 'hidden') return
      wasHiddenRef.current = true
      if (!controllerRef.current) return
      if (cancelRef.current) {
        cancelRef.current()
        cancelRef.current = null
      }
      pendingRef.current = { text: '', reasoning: '' }
      controllerRef.current.abort()
      controllerRef.current = null
      dispatch({ type: 'reset' })
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => document.removeEventListener('visibilitychange', onVisibilityChange)
  }, [])

  /** 外部事件入口：同步通道把「另一台设备/后台轮次」的帧喂进同一个 reducer。 */
  const dispatchEvent = useCallback((event: StreamEvent) => {
    dispatch({ type: 'event', event })
  }, [])

  return {
    state,
    send,
    decideTool,
    stop,
    reset,
    dispatchEvent,
    isStreaming: state.status === 'streaming',
    isLocalStreaming: localStreaming,
  }
}
