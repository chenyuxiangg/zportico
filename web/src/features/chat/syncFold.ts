/**
 * 同步事件折叠：把会话日志里的帧变成界面动作。
 *
 * 纯函数，方便单测。规则：
 * - 自己这一轮的帧（request_id 相同）跳过，避免正文被折叠两次；
 * - 其余帧照常进 reducer，于是另一台设备的生成在本端也实时显示；
 * - 状态类事件（message.appended / turn.cancelled / approval.decided …）不做文本折叠，
 *   只告诉调用方「该刷新了」。
 */

import type { SSEFrame } from '../../api/sse'

/** 这些事件名不需要折叠成流状态，只触发刷新。 */
const REFRESH_ONLY = new Set([
  'message.appended',
  'session.updated',
  'goal.updated',
  'compaction.applied',
  'approval.decided',
  'resume.claimed',
  'turn.cancelled',
  'session.deleted',
  // 收件箱（阶段 2 起事件化）：队列/领取状态变了就刷新，不折叠成流状态。
  'agent/inbox/spliced',
  'agent/inbox/claimed',
  'agent/inbox/settled',
  'agent/inbox/released',
  'agent/inbox/discarded',
  'agent/inbox/promoted',
])

export interface SyncDecision {
  /** 是否把这一帧折叠进流状态（渲染实时正文/工具）。 */
  fold: boolean
  /** 是否需要刷新消息/会话/审批（状态型事件，或一轮结束）。 */
  refresh: boolean
  /** 服务端说这一轮结束了。 */
  finished: boolean
}

export function decideSyncFrame(
  frame: SSEFrame,
  options: { localRequestId?: string | null } = {},
): SyncDecision {
  if (frame.event === 'stream.ready') return { fold: false, refresh: false, finished: false }
  let payload: Record<string, unknown> = {}
  try {
    payload = (JSON.parse(frame.data || '{}') ?? {}) as Record<string, unknown>
  } catch {
    return { fold: false, refresh: false, finished: false }
  }
  const requestId = typeof payload.request_id === 'string' ? payload.request_id : null
  const mine = Boolean(options.localRequestId && requestId === options.localRequestId)
  const refreshOnly = REFRESH_ONLY.has(frame.event)
  const finished = frame.event === 'done' || frame.event === 'end' || frame.event === 'turn.cancelled'
  return {
    fold: !mine && !refreshOnly && !finished && frame.event !== 'error' ? true : false,
    // 自己那一轮结束也要刷新（消息已落库）；别人的轮次同理
    refresh: refreshOnly || finished || mine,
    finished,
  }
}
