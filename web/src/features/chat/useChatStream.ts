import { useCallback, useEffect, useReducer, useRef, useState } from 'react'

import { ApiError, api } from '../../api/client'
import { decodeFrame } from '../../api/sse'
import { streamChatWithResume, type StreamCursor } from '../../api/stream'
import type {
  ApprovalDecision,
  ChatRequestContent,
  ChatStreamRequest,
  StreamEvent,
} from '../../api/types'
import { scheduleFrame } from '../../lib/schedule'
import type { StreamAction, StreamState } from './streamReducer'
import {
  initialStreamStore,
  PENDING_KEY,
  streamForSession,
  streamKey,
  streamStoreReducer,
} from './streamStore'

export interface SendOptions {
  text: string
  /** 附件引用（已上传完成的）；没有就不带。 */
  attachments?: ChatRequestContent[]
  sessionId?: string | null
  model?: string | null
  /** 采样参数（如思考强度档位）；不给就不带。 */
  params?: Record<string, unknown>
  /**
   * 重新生成 / 编辑重发：先回溯这一轮，再写入本次用户消息。
   * 只指向最后一轮；网关会拒绝生成中的会话或非最后一轮。
   */
  rewindTurnId?: string | null
  /** 回溯原因（审计用）。 */
  rewindReason?: 'regenerate' | 'edit'
}

export interface UseChatStreamOptions {
  /** 一次生成结束（成功、失败或被停止）时调用。 */
  onSettled?: () => void
}

/** 提交审批决定时要带上的上下文（工具集由服务端捕获，这里不再传）。 */
export interface DecideOptions {
  sessionId?: string | null
  model?: string | null
  /** 采样参数（如思考强度档位）；不给就不带。 */
  params?: Record<string, unknown>
}

/** 一次在跑的本端流。 */
interface Run {
  /** 这一轮的桶键：会话 id，新会话落库前是 `PENDING_KEY`。 */
  key: string
  controller: AbortController
  /** 服务端在 `session.started` 里给的会话是新创建的（请求里没带 session_id）。 */
  created: boolean
  /** 丢掉还没写进状态的增量（清流时用，避免缓冲区稍后又把它写回来）。 */
  dropBuffer?: () => void
}

/**
 * 流式状态。
 *
 * 服务端数据走 TanStack Query，这里只管正在生成的那几条消息：
 * 增量按动画帧合并后再写状态，断线自动续传一次。
 *
 * 状态按会话分桶（见 `streamStore`）：每个会话只看得到自己的那一桶，
 * 因此 A 正在生成时切到 B，B 里不会长出一份 A 的正文；切回 A 还能接着看。
 * 每个会话各自一份控制器与增量缓冲区，并发跑两轮也不会互相串台。
 */
export function useChatStream(options: UseChatStreamOptions = {}) {
  const [store, dispatch] = useReducer(streamStoreReducer, initialStreamStore)
  /** 正在跑本端流的会话键（含 `PENDING_KEY`），用来判断某个会话是否本端在生成。 */
  const [runningKeys, setRunningKeys] = useState<string[]>([])
  /** 本端新建出来的会话 id（请求里没带 session_id）：界面据此切到新会话。 */
  const [createdSessionId, setCreatedSessionId] = useState<string | null>(null)

  const runsRef = useRef(new Map<number, Run>())
  const runSeqRef = useRef(0)
  /** 页面当前是否被挂起：挂起期间被掐断的流不算错误。 */
  const hiddenRef = useRef(false)
  const onSettledRef = useRef(options.onSettled)

  useEffect(() => {
    onSettledRef.current = options.onSettled
  }, [options.onSettled])

  /** 把控制器集合的变化同步成渲染状态（判断「这个会话本端在生成」）。 */
  const syncRunning = useCallback(() => {
    const keys = new Set<string>()
    for (const run of runsRef.current.values()) keys.add(run.key)
    setRunningKeys([...keys])
  }, [])

  const apply = useCallback((run: Run, action: StreamAction) => {
    dispatch({ type: 'stream', key: run.key, action })
    if (action.type !== 'event' || action.event.type !== 'session.started') return
    const assigned = action.event.data.session_id
    if (!assigned || assigned === run.key) return
    // 新会话落库：reducer 已经把整桶搬到真实 id 下，后续动作改指新键。
    run.key = assigned
    if (run.created) setCreatedSessionId(assigned)
    syncRunning()
  }, [syncRunning])

  /** 跑一次流式请求（普通提问与审批恢复共用）。 */
  const run = useCallback(
    async (request: ChatStreamRequest, created: boolean) => {
      runSeqRef.current += 1
      const runId = runSeqRef.current
      const current: Run = {
        key: request.session_id ?? PENDING_KEY,
        controller: new AbortController(),
        created,
      }
      runsRef.current.set(runId, current)
      // 续传游标属于这一次请求，两个会话并发生成时各记各的。
      const cursor: StreamCursor = {}
      // 判「断流算不算错误」的基准跟着这一次请求重取，别带上一次的残留。
      hiddenRef.current = document.visibilityState === 'hidden'
      syncRunning()

      // 增量缓冲属于这一次请求：两个会话同时生成也不会串到一份缓冲里。
      const buffer = { text: '', reasoning: '' }
      let cancelFrame: (() => void) | null = null
      const flush = () => {
        if (cancelFrame) {
          cancelFrame()
          cancelFrame = null
        }
        if (!buffer.text && !buffer.reasoning) return
        const { text, reasoning } = buffer
        buffer.text = ''
        buffer.reasoning = ''
        apply(current, { type: 'delta', text, reasoning })
      }
      const schedule = () => {
        if (cancelFrame) return
        cancelFrame = scheduleFrame(() => {
          cancelFrame = null
          flush()
        })
      }
      const dropBuffer = () => {
        if (cancelFrame) {
          cancelFrame()
          cancelFrame = null
        }
        buffer.text = ''
        buffer.reasoning = ''
      }
      current.dropBuffer = dropBuffer

      apply(current, { type: 'start', sessionId: request.session_id ?? null })
      try {
        const result = await streamChatWithResume({
          body: request,
          signal: current.controller.signal,
          cursor,
          onFrame: (frame) => {
            const event = decodeFrame(frame)
            if (!event) return
            if (event.type === 'text.delta') {
              buffer.text += event.data.text ?? ''
              schedule()
              return
            }
            if (event.type === 'reasoning.delta') {
              buffer.reasoning += event.data.text ?? ''
              schedule()
              return
            }
            // 其余事件不涉及增量，先把待写增量落盘，保证顺序
            flush()
            apply(current, { type: 'event', event })
          },
        })
        flush()
        if (!result.completed) {
          // 页面在后台被冻结/掐 TCP 是常态：这一轮已交给服务端继续跑，
          // 回前台由 ChatPage 按同步流重放，不在这里报“连接中断”。
          if (hiddenRef.current || document.visibilityState === 'hidden') {
            apply(current, { type: 'reset' })
          } else {
            apply(current, {
              type: 'fail',
              code: 'stream_interrupted',
              message: '连接中断，请重新生成。',
              retryable: true,
            })
          }
        }
      } catch (err) {
        const detached = hiddenRef.current || document.visibilityState === 'hidden'
        if (detached) {
          // 页面被挂起导致的断流：本地半成品直接丢掉，回前台按同步流整轮重放。
          dropBuffer()
          apply(current, { type: 'reset' })
        } else if (current.controller.signal.aborted) {
          flush()
          apply(current, { type: 'abort' })
        } else {
          flush()
          const apiError = err instanceof ApiError ? err : null
          apply(current, {
            type: 'fail',
            code: apiError?.code ?? 'stream_error',
            message: apiError?.message ?? '连接中断，请重新生成。',
            retryable: apiError?.retryable ?? true,
          })
        }
      } finally {
        runsRef.current.delete(runId)
        syncRunning()
        onSettledRef.current?.()
      }
    },
    [apply, syncRunning],
  )

  const send = useCallback(
    async ({
      text,
      attachments,
      sessionId,
      model,
      params,
      rewindTurnId,
      rewindReason = 'regenerate',
    }: SendOptions) => {
      // 附件引用排在内联正文之后：`type: text` 只有一段时网关仍按纯文本处理。
      const content: ChatRequestContent[] = [
        ...(text ? [{ type: 'text' as const, text }] : []),
        ...(attachments ?? []),
      ]
      const request: ChatStreamRequest = {
        ...(sessionId ? { session_id: sessionId } : {}),
        ...(model ? { model } : {}),
        ...(params && Object.keys(params).length > 0 ? { params } : {}),
        ...(rewindTurnId ? { rewind_turn_id: rewindTurnId } : {}),
        ...(rewindTurnId ? { rewind_reason: rewindReason } : {}),
        items: [{ type: 'message', role: 'user', content }],
      }
      await run(request, !sessionId)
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
      const { sessionId, model, params } = options
      if (!sessionId) return
      // 同一个会话已经在跑就不再重复启动，但别的会话在跑不影响这里。
      for (const item of runsRef.current.values()) {
        if (item.key === sessionId) return
      }
      dispatch({ type: 'stream', key: sessionId, action: { type: 'toolDecided', callId, decision } })
      try {
        await api.decideToolApproval(sessionId, callId, decision)
      } catch (err) {
        dispatch({
          type: 'stream',
          key: sessionId,
          action: {
            type: 'fail',
            code: err instanceof ApiError ? err.code : 'approval_failed',
            message: err instanceof Error ? err.message : '提交审批失败',
            retryable: false,
          },
        })
        return
      }
      await run(
        {
          session_id: sessionId,
          ...(model ? { model } : {}),
          ...(params && Object.keys(params).length > 0 ? { params } : {}),
          tool_decisions: { [callId]: decision },
        },
        false,
      )
    },
    [run],
  )

  /**
   * 回答一条提问，然后接着把这一轮跑完。
   *
   * 与 `decideTool` 是两条通道：这里先走回答端点把答案落库（幂等），再发一次带
   * `tool_decisions` 的请求——网关跳过首轮模型调用，直接把答案回填给那次提问。
   * 决定值用 `answered`：它是「这条已经有答案了，可以继续」的意思，
   * 不是审批里的「批准执行」。
   */
  const answerQuestion = useCallback(
    async (
      inputId: string,
      callId: string,
      answer: string,
      options: DecideOptions = {},
    ) => {
      const { sessionId, model, params } = options
      if (!sessionId) return
      for (const item of runsRef.current.values()) {
        if (item.key === sessionId) return
      }
      try {
        await api.answerHumanInput(sessionId, inputId, answer)
      } catch (err) {
        dispatch({
          type: 'stream',
          key: sessionId,
          action: {
            type: 'fail',
            code: err instanceof ApiError ? err.code : 'answer_failed',
            message: err instanceof Error ? err.message : '提交回答失败',
            retryable: false,
          },
        })
        return
      }
      await run(
        {
          session_id: sessionId,
          ...(model ? { model } : {}),
          ...(params && Object.keys(params).length > 0 ? { params } : {}),
          tool_decisions: { [callId]: 'answered' },
        },
        false,
      )
    },
    [run],
  )

  /**
   * 停止：先让服务端真正取消这一轮，再断开本地 fetch。
   *
   * 只 abort 本地请求是不够的：网关仍在跑模型与工具，刷新过页面后本地连
   * controller 都没有。服务端 `/chat/stop` 才是真正的取消入口。
   *
   * 只断开这个会话的读者：别的会话在跑的那一轮不受影响。
   *
   * 返回服务端丢掉的排队条数与「是否因此暂停了 goal」（省略 keep_inbox 时
   * 默认丢弃排队；取消任意一轮都会按 cancel → pause 暂停 active 的 goal），供界面提示。
   */
  const stop = useCallback(
    async (sessionId?: string | null): Promise<{ discarded: number; goalPaused: boolean }> => {
      let discarded = 0
      let goalPaused = false
      if (sessionId) {
        try {
          const result = await api.stopChat(sessionId)
          discarded = result.discarded ?? 0
          goalPaused = result.goal_paused === true
        } catch {
          /* 服务端没在跑（或已结束）时不用打扰用户，继续本地 abort */
        }
      }
      for (const item of runsRef.current.values()) {
        if (sessionId && item.key !== sessionId) continue
        item.controller.abort()
      }
      return { discarded, goalPaused }
    },
    [],
  )

  /**
   * 清掉某个会话的流状态（收尾落库、页面挂起后用）；`null` 指尚未落库的新会话。
   *
   * 同时把这一会话还在跑的流里尚未写出的增量丢掉：否则缓冲里剩下的半句会在
   * 下一帧又被写回已经清空的桶，界面闪一下才消失。
   */
  const reset = useCallback((sessionId: string | null) => {
    const key = streamKey(sessionId)
    for (const run of runsRef.current.values()) {
      if (run.key === key) run.dropBuffer?.()
    }
    dispatch({ type: 'reset', sessionId })
  }, [])

  /**
   * 外部事件入口：同步通道把「另一台设备/后台轮次」的帧喂进它自己的会话桶。
   *
   * 必须按会话落桶（而不是「当前会话」）：切会话的瞬间在途的帧属于旧会话。
   */
  const dispatchEvent = useCallback((event: StreamEvent, sessionId: string) => {
    dispatch({ type: 'stream', key: sessionId, action: { type: 'event', event } })
  }, [])

  /**
   * 把后台补齐回来的「这一轮较早的那一段」并到实时状态前面。
   *
   * 回到前台时先接最近一段、其余在后台补（见 `useSessionSync`）：补齐完成后
   * 前半段按顺序接在前面，工具卡按 call_id 合并，不重放、不清空已有内容。
   */
  const mergeHead = useCallback((head: StreamState, sessionId: string) => {
    dispatch({ type: 'stream', key: sessionId, action: { type: 'mergeHead', head } })
  }, [])

  /** 某个会话的流式视图：没有就是空状态，绝不借用别的会话正在跑的内容。 */
  const streamFor = useCallback(
    (sessionId: string | null): StreamState => streamForSession(store, sessionId),
    [store],
  )

  /** 这个会话是不是本端 POST 通道在生成（同步流折叠出来的不算）。 */
  const isLocalStreaming = useCallback(
    (sessionId: string | null) => runningKeys.includes(sessionId ?? PENDING_KEY),
    [runningKeys],
  )

  /** 新会话已经切过去了，把一次性信号清掉。 */
  const clearCreatedSession = useCallback(() => setCreatedSessionId(null), [])

  useEffect(() => () => {
    for (const item of runsRef.current.values()) item.controller.abort()
  }, [])

  // iOS 切后台/锁屏会冻结页面并掐断连接。这里主动 detach：本地不再假装
  // “正在生成”，服务端把这一轮跑完；回前台由 ChatPage 按轮重放。
  useEffect(() => {
    const onVisibilityChange = () => {
      if (document.visibilityState !== 'hidden') {
        hiddenRef.current = false
        return
      }
      hiddenRef.current = true
      const active = [...runsRef.current.values()]
      if (active.length === 0) return
      for (const item of active) {
        item.controller.abort()
        // 缓冲里还没写出的半句也丢掉：回前台按同步流整轮重放，别让旧半句闪回来。
        item.dropBuffer?.()
        dispatch({ type: 'reset', sessionId: item.key === PENDING_KEY ? null : item.key })
      }
    }
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => document.removeEventListener('visibilitychange', onVisibilityChange)
  }, [])

  return {
    store,
    /** 本端新建的会话（界面据此切过去；没有新会话时为 null）。 */
    createdSessionId,
    streamFor,
    clearCreatedSession,
    send,
    decideTool,
    answerQuestion,
    stop,
    reset,
    dispatchEvent,
    mergeHead,
    isLocalStreaming,
  }
}
