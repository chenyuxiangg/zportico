/**
 * 会话同步：打开会话即订阅 `GET /sessions/{id}/stream`。
 *
 * 作用
 * - 其他设备（或后台 runner）正在生成时，本端也能实时看到正文与工具进度；
 * - 状态型事件触发刷新，用它替代大部分定时轮询；
 * - 游标存 localStorage，刷新/切后台回来按游标补齐，不漏不重。
 */

import { useEffect, useRef } from 'react'

import { decodeFrame } from '../../api/sse'
import { subscribeSession } from '../../api/sessionStream'
import type { SSEFrame } from '../../api/sse'
import type { StreamEvent } from '../../api/types'
import { decideSyncFrame } from './syncFold'

const CURSOR_PREFIX = 'portico:sync:'

export function loadCursor(sessionId: string): number | null {
  try {
    const raw = window.localStorage.getItem(CURSOR_PREFIX + sessionId)
    if (raw === null) return null
    const value = Number(raw)
    return Number.isFinite(value) && value >= 0 ? value : null
  } catch {
    return null
  }
}

export function saveCursor(sessionId: string, cursor: number): void {
  try {
    window.localStorage.setItem(CURSOR_PREFIX + sessionId, String(cursor))
  } catch {
    /* 隐私模式写不进去就算了，游标丢了最多多重放一段 */
  }
}

export interface UseSessionSyncOptions {
  sessionId: string | null
  /**
   * 把事件折叠进流状态（另一台设备正在生成时用来渲染实时正文）。
   *
   * 第二个参数是这次订阅所属的会话 id：帧必须落到订阅建立时的那个会话上，
   * 否则刚切完会话、上一路订阅的最后几帧会写进新会话（跨会话串台）。
   */
  dispatchEvent?: (event: StreamEvent, sessionId: string) => void
  /** 需要刷新消息/会话/审批等查询时调用。 */
  onRefresh: () => void
  /** 本端当前这一轮的 request_id：相同则跳过折叠（避免重复渲染）。 */
  localRequestId?: string | null
  /** 服务端给出的最新游标：首次订阅时用它跳过历史（消息接口已经给过）。 */
  latestStreamSeq?: number
  /** 是否暂停订阅（例如本端正在流式生成，帧已由 POST 通道提供）。 */
  enabled?: boolean
  /**
   * 强制重订阅的序号。页面从后台回来、需要从某一轮开头重放时 +1：
   * 订阅会按 localStorage 游标重新连（调用方先把游标改成该轮起点）。
   */
  resyncKey?: number
  /** 这一轮在同步流里结束（done / turn.cancelled）时调用。 */
  onFinished?: () => void
  /**
   * 忽略 localRequestId 的去重。页面从后台回来时，这一轮本来就是「自己的」，
   * 但正文必须靠同步流整轮重放，不能因为 request_id 相同就跳过。
   */
  ignoreLocalRequestId?: boolean
  /**
   * 服务端是否真的在生成。只有为真时才把帧折叠成界面状态：
   * 否则接入时的历史回放会把旧轮次重放成「正在生成」。
   */
  remoteRunning?: boolean
}

export function useSessionSync(options: UseSessionSyncOptions): void {
  const {
    sessionId,
    dispatchEvent,
    onRefresh,
    localRequestId,
    latestStreamSeq,
    enabled = true,
    resyncKey = 0,
    onFinished,
    ignoreLocalRequestId = false,
    remoteRunning = false,
  } = options
  const onRefreshRef = useRef(onRefresh)
  onRefreshRef.current = onRefresh
  const dispatchRef = useRef(dispatchEvent)
  dispatchRef.current = dispatchEvent
  const localRequestIdRef = useRef(localRequestId)
  localRequestIdRef.current = localRequestId
  const remoteRunningRef = useRef(remoteRunning)
  remoteRunningRef.current = remoteRunning
  const onFinishedRef = useRef(onFinished)
  onFinishedRef.current = onFinished
  const ignoreLocalRef = useRef(ignoreLocalRequestId)
  ignoreLocalRef.current = ignoreLocalRequestId

  useEffect(() => {
    if (!sessionId || !enabled) return undefined
    const controller = new AbortController()
    let cursor = loadCursor(sessionId)
    if (cursor === null) cursor = latestStreamSeq ?? 0
    const handle = (frame: SSEFrame) => {
      const id = Number(frame.id)
      if (Number.isFinite(id)) saveCursor(sessionId, id)
      const decision = decideSyncFrame(frame, {
        localRequestId: ignoreLocalRef.current ? null : localRequestIdRef.current,
      })
      if (decision.refresh) onRefreshRef.current()
      if (decision.finished && remoteRunningRef.current) onFinishedRef.current?.()
      // 只有服务端确实在生成时才折叠；历史回放（补游标）只刷新，不重放成实时状态
      if (!decision.fold || !remoteRunningRef.current) return
      const event = decodeFrame(frame)
      if (event && event.type !== 'unknown' && dispatchRef.current) {
        dispatchRef.current(event, sessionId)
      }
    }
    void subscribeSession({
      sessionId,
      after: cursor,
      signal: controller.signal,
      onFrame: handle,
    })
    return () => controller.abort()
    // latestStreamSeq 只用于「第一次订阅」的起点，变化不重连
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, enabled, resyncKey])
}
