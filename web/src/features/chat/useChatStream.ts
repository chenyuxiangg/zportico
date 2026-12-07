import { useCallback, useEffect, useReducer, useRef } from 'react'

import { ApiError } from '../../api/client'
import { decodeFrame } from '../../api/sse'
import { streamChatWithResume, type StreamCursor } from '../../api/stream'
import type { ChatStreamRequest } from '../../api/types'
import { scheduleFrame } from '../../lib/schedule'
import { initialStreamState, streamReducer } from './streamReducer'

export interface SendOptions {
  text: string
  sessionId?: string | null
  model?: string | null
}

export interface UseChatStreamOptions {
  /** 一次生成结束（成功、失败或被停止）时调用。 */
  onSettled?: () => void
}

/**
 * 当前会话的流式状态。
 *
 * 服务端数据走 TanStack Query，这里只管正在生成的那一条消息：
 * 增量按动画帧合并后再写状态，断线自动续传一次。
 */
export function useChatStream(options: UseChatStreamOptions = {}) {
  const [state, dispatch] = useReducer(streamReducer, initialStreamState)

  const controllerRef = useRef<AbortController | null>(null)
  const pendingRef = useRef({ text: '', reasoning: '' })
  const cancelRef = useRef<(() => void) | null>(null)
  const cursorRef = useRef<StreamCursor>({})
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

  const send = useCallback(
    async ({ text, sessionId, model }: SendOptions) => {
      const controller = new AbortController()
      controllerRef.current = controller
      cursorRef.current = {}
      dispatch({ type: 'start' })

      const request: ChatStreamRequest = {
        ...(sessionId ? { session_id: sessionId } : {}),
        ...(model ? { model } : {}),
        items: [{ type: 'message', role: 'user', content: [{ type: 'text', text }] }],
      }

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
          dispatch({
            type: 'fail',
            code: 'stream_interrupted',
            message: '连接中断，请重新生成。',
            retryable: true,
          })
        }
      } catch (err) {
        flush()
        if (controller.signal.aborted) {
          dispatch({ type: 'abort' })
        } else {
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
        onSettledRef.current?.()
      }
    },
    [flush, schedule],
  )

  /** 停止：断开 fetch，网关会取消上游请求。 */
  const stop = useCallback(() => {
    controllerRef.current?.abort()
  }, [])

  const reset = useCallback(() => {
    flush()
    dispatch({ type: 'reset' })
  }, [flush])

  useEffect(() => () => {
    controllerRef.current?.abort()
  }, [])

  return {
    state,
    send,
    stop,
    reset,
    isStreaming: state.status === 'streaming',
  }
}
