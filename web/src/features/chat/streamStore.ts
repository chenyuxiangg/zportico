/**
 * 流式状态按会话分桶。
 *
 * 为什么需要这一层：`useChatStream` 里的 reducer 是全局单例，一条流只有一份状态。
 * 旧实现里 A 会话正在生成时切到 B，A 的 `delta` 仍然往这份状态里追加，而
 * `MessageList` 是拿「当前会话的消息 + 这份状态」渲染的，于是 A 的正文直接
 * 长在 B 的会话里；等 B 的库里出现 A 那条 messageId 更是不可能（`streamRetention`
 * 只查当前会话的消息），流式块永远不会被撤掉。
 *
 * 现在的模型：
 * - `streams` 按会话 id 存各自的流状态，互不可见；
 * - 视图一律通过 `streamForSession` 取，取不到就是空状态，绝不借用别的会话；
 * - 尚未落库的新会话挂在 `PENDING_KEY` 上，`session.started` 之后迁移到真实 id。
 */

import {
  initialStreamState,
  streamReducer,
  type StreamAction,
  type StreamState,
} from './streamReducer'

/** 还没有 session_id 的新会话（首轮由服务端创建时短暂存在）。 */
export const PENDING_KEY = '__pending__'

export interface StreamStore {
  streams: Record<string, StreamState>
}

export const initialStreamStore: StreamStore = { streams: {} }

export type StreamStoreAction =
  /** 把某个会话的流动作折叠进它自己那一桶。 */
  | { type: 'stream'; key: string; action: StreamAction }
  /** 清空某个会话的流状态（`null` = 清掉尚未落库的新会话）。 */
  | { type: 'reset'; sessionId: string | null }
  /** 清空全部（页面挂起、卸载等场景）。 */
  | { type: 'resetAll' }

/** 会话 id → 桶的键；还没有 id 的新会话落在 `PENDING_KEY` 上。 */
export function streamKey(sessionId: string | null): string {
  return sessionId ?? PENDING_KEY
}

/**
 * 会话 id → 桶的键。
 *
 * 新会话刚发出、还没拿到 `session.started` 时，内容挂在 `PENDING_KEY` 上；
 * 迁移之后同一会话既有真实桶又有残留的 pending 桶，优先真实桶。
 */
export function resolveKey(
  streams: Record<string, StreamState>,
  sessionId: string | null,
): string | null {
  if (!sessionId) return streams[PENDING_KEY] ? PENDING_KEY : null
  if (streams[sessionId]) return sessionId
  const pending = streams[PENDING_KEY]
  if (pending && pending.sessionId === sessionId) return PENDING_KEY
  return null
}

/** 某个会话的流状态视图：没有就是空状态（别的会话正在生成也不会串过来）。 */
export function streamForSession(store: StreamStore, sessionId: string | null): StreamState {
  const key = resolveKey(store.streams, sessionId)
  if (!key) return initialStreamState
  return store.streams[key] ?? initialStreamState
}

/** 按会话分桶的 reducer。 */
export function streamStoreReducer(
  store: StreamStore,
  action: StreamStoreAction,
): StreamStore {
  switch (action.type) {
    case 'stream': {
      const prev = store.streams[action.key] ?? initialStreamState
      const next = streamReducer(prev, action.action)
      if (next === prev) return store
      const streams = { ...store.streams }
      // 新会话拿到 session_id：把整桶搬到真实 id 下，已经累积的正文一并带过去。
      const assigned = action.key === PENDING_KEY ? next.sessionId : null
      if (assigned && assigned !== PENDING_KEY) {
        delete streams[PENDING_KEY]
        streams[assigned] = next
      } else {
        streams[action.key] = next
      }
      return { streams }
    }

    case 'reset': {
      const key = resolveKey(store.streams, action.sessionId)
      if (!key) return store
      const streams = { ...store.streams }
      delete streams[key]
      // 指向同一会话的残留 pending 桶也要一起清，否则它会被当成「当前会话的状态」
      if (streams[PENDING_KEY]?.sessionId === action.sessionId) delete streams[PENDING_KEY]
      return { streams }
    }

    case 'resetAll':
      return initialStreamStore

    default:
      return store
  }
}
