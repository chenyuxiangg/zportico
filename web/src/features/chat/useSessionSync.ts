/**
 * 会话同步：打开会话即订阅 `GET /sessions/{id}/stream`。
 *
 * 作用
 * - 其他设备（或后台 runner）正在生成时，本端也能实时看到正文与工具进度；
 * - 状态型事件触发刷新，用它替代大部分定时轮询；
 * - 游标存 localStorage，刷新/切后台回来按游标补齐，不漏不重。
 *
 * 回到前台的重放分两段（`resync` 给定时）：
 * - 先从最近一段接流（`RECENT_WINDOW_FRAMES` 帧），界面几秒内就有内容；
 * - 这一轮较早的部分另起一条连接在后台补齐（`fetchSessionBacklog`），补完再按
 *   顺序并到实时状态前面（`mergeHead`）。
 *
 * 早先是一上来就整轮重放：长任务积压上千帧、数 MB（线上实测 2291 帧 6.9 MB，
 * 服务端单拉一次 40 秒），界面要空等那么久才出第一张工具卡。
 */

import { useEffect, useRef } from 'react'

import { decodeFrame } from '../../api/sse'
import { fetchSessionBacklog, subscribeSession } from '../../api/sessionStream'
import type { SSEFrame } from '../../api/sse'
import type { StreamEvent } from '../../api/types'
import { decideSyncFrame } from './syncFold'
import { applyEvent, initialStreamState, type StreamState } from './streamReducer'

const CURSOR_PREFIX = 'portico:sync:'

/** 回到前台时先接最近这么多帧（大约几十轮工具循环），其余在后台补齐。 */
const RECENT_WINDOW_FRAMES = 400
/**
 * 后台补齐最多回溯这么多帧。
 *
 * 服务端对落后超过 2 万行的 `after` 直接返回 409 stream_lagging，再往前拿不到；
 * 更早的部分本来就在消息接口与轨迹接口里，不靠这条流。
 */
const MAX_BACKFILL_LAG = 18_000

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

/** 把一帧折叠进一份状态：只折叠，不触发刷新/收尾这些副作用（后台补齐用）。 */
function foldFrame(
  state: StreamState,
  frame: SSEFrame,
  options: { localRequestId?: string | null },
): StreamState {
  const decision = decideSyncFrame(frame, options)
  if (!decision.fold) return state
  const event = decodeFrame(frame)
  if (!event || event.type === 'unknown') return state
  return applyEvent(state, event)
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
  /**
   * 把后台补齐回来的「这一轮较早的那一段」并到实时状态前面。
   *
   * 第二个参数是这次订阅所属的会话 id（同 `dispatchEvent` 的理由）。
   */
  mergeHead?: (head: StreamState, sessionId: string) => void
  /** 需要刷新消息/会话/审批等查询时调用。 */
  onRefresh: () => void
  /** 本端当前这一轮的 request_id：相同则跳过折叠（避免重复渲染）。 */
  localRequestId?: string | null
  /** 服务端给出的最新游标：首次订阅时用它跳过历史（消息接口已经给过）。 */
  latestStreamSeq?: number
  /** 是否暂停订阅（例如本端正在流式生成，帧已由 POST 通道提供）。 */
  enabled?: boolean
  /**
   * 强制重订阅的序号。页面从后台回来、需要从这一轮开头重放时 +1：
   * 订阅会按 `resync` 给的范围重新连。
   */
  resyncKey?: number
  /**
   * 本次重放的范围：`from` 是这一轮起点的前一条，`latest` 是重订阅那一刻的最新游标。
   *
   * 给定时先接最近一段、其余后台补齐；不给就按 localStorage 游标普通接流。
   * `sessionId` 是这份范围属于哪个会话：切到别的会话时不能用上一轮留下的范围。
   */
  resync?: { sessionId: string; from: number; latest: number } | null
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
    mergeHead,
    onRefresh,
    localRequestId,
    latestStreamSeq,
    enabled = true,
    resyncKey = 0,
    resync = null,
    onFinished,
    ignoreLocalRequestId = false,
    remoteRunning = false,
  } = options
  const onRefreshRef = useRef(onRefresh)
  onRefreshRef.current = onRefresh
  const dispatchRef = useRef(dispatchEvent)
  dispatchRef.current = dispatchEvent
  const mergeHeadRef = useRef(mergeHead)
  mergeHeadRef.current = mergeHead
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
    const stored = loadCursor(sessionId)
    let cursor = stored ?? latestStreamSeq ?? 0
    /** 后台补齐的起点；null 表示这次不用补。 */
    let backfillFrom: number | null = null
    /** 这次重放的范围；属于别的会话（切过会话）就作废，按普通接流走。 */
    const range = resync && resync.sessionId === sessionId ? resync : null
    if (range) {
      // 回到前台：先接最近一段，界面马上有内容；这一轮较早的部分后台补齐。
      cursor = Math.max(range.from, range.latest - RECENT_WINDOW_FRAMES)
      saveCursor(sessionId, cursor)
      if (cursor > range.from) backfillFrom = range.from
    }
    const foldOptions = () => ({
      localRequestId: ignoreLocalRef.current ? null : localRequestIdRef.current,
    })
    /** 实时流里这一轮已经收尾：之后并进来的前半段只会把已清掉的旧内容复活。 */
    let liveFinished = false
    const handle = (frame: SSEFrame) => {
      const id = Number(frame.id)
      if (Number.isFinite(id)) saveCursor(sessionId, id)
      const decision = decideSyncFrame(frame, foldOptions())
      if (decision.refresh) onRefreshRef.current()
      if (decision.finished && remoteRunningRef.current) {
        liveFinished = true
        onFinishedRef.current?.()
      }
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

    let backfill: AbortController | null = null
    if (backfillFrom !== null && remoteRunningRef.current) {
      // 实时订阅从 cursor 之后开始，补齐要把 (from, cursor] 这一段补回来。
      const from = Math.max(backfillFrom, range ? range.latest - MAX_BACKFILL_LAG : cursor)
      if (from < cursor) {
        backfill = new AbortController()
        let head = initialStreamState
        void fetchSessionBacklog({
          sessionId,
          after: from,
          until: cursor,
          signal: backfill.signal,
          onFrame: (frame) => {
            head = foldFrame(head, frame, foldOptions())
          },
        })
          .then(() => {
            if (controller.signal.aborted || backfill?.signal.aborted) return
            if (liveFinished || !remoteRunningRef.current) return
            mergeHeadRef.current?.(head, sessionId)
          })
          .catch(() => {
            /* 补齐失败就只留最近一段：实时流不受影响，历史在消息与轨迹接口里 */
          })
      }
    }
    return () => {
      controller.abort()
      backfill?.abort()
    }
    // latestStreamSeq 只用于「第一次订阅」的起点，变化不重连
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, enabled, resyncKey, resync])
}
