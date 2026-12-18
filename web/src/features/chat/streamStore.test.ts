import { describe, expect, it } from 'vitest'

import {
  initialStreamStore,
  PENDING_KEY,
  resolveKey,
  streamForSession,
  streamKey,
  streamStoreReducer,
  type StreamStore,
} from './streamStore'
import { initialStreamState, streamReducer } from './streamReducer'

/** 依次折叠一串动作。 */
function apply(
  store: StreamStore,
  actions: Parameters<typeof streamStoreReducer>[1][],
): StreamStore {
  return actions.reduce(
    (current, action) => streamStoreReducer(current, action),
    store,
  )
}

describe('streamStore', () => {
  it('A 会话生成时切到 B，B 读到的是空状态', () => {
    let store: StreamStore = initialStreamStore
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'session-a',
      action: { type: 'start', sessionId: 'session-a' },
    })
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'session-a',
      action: { type: 'delta', text: 'A 的正文' },
    })
    // A 继续吐字，界面却在看 B
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'session-a',
      action: { type: 'delta', text: '还在写' },
    })

    const b = streamForSession(store, 'session-b')
    expect(b.text).toBe('')
    expect(b.status).toBe('idle')
    // A 自己的视图仍在累积
    expect(streamForSession(store, 'session-a').text).toBe('A 的正文还在写')
  })

  it('两个会话并发生成，各写各的桶', () => {
    let store: StreamStore = initialStreamStore
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'a',
      action: { type: 'start', sessionId: 'a' },
    })
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'b',
      action: { type: 'start', sessionId: 'b' },
    })
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'a',
      action: { type: 'delta', text: '甲' },
    })
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'b',
      action: { type: 'delta', text: '乙' },
    })
    expect(streamForSession(store, 'a').text).toBe('甲')
    expect(streamForSession(store, 'b').text).toBe('乙')
  })

  it('新会话拿到 session_id 后整桶迁移，已累积的正文跟着走', () => {
    let store: StreamStore = initialStreamStore
    store = streamStoreReducer(store, {
      type: 'stream',
      key: PENDING_KEY,
      action: { type: 'start', sessionId: null },
    })
    store = streamStoreReducer(store, {
      type: 'stream',
      key: PENDING_KEY,
      action: { type: 'delta', text: '前半句' },
    })
    expect(streamForSession(store, null).text).toBe('前半句')

    store = streamStoreReducer(store, {
      type: 'stream',
      key: PENDING_KEY,
      action: {
        type: 'event',
        event: {
          type: 'session.started',
          data: { session_id: 'new-id', message_id: 'msg-1' },
        },
      },
    })
    expect(store.streams[PENDING_KEY]).toBeUndefined()
    expect(streamForSession(store, 'new-id').text).toBe('前半句')
    // 迁移后 pending 视图不再指向这条流，别的会话更读不到
    expect(streamForSession(store, null).text).toBe('')
    expect(streamForSession(store, 'other').text).toBe('')
  })

  it('reset 只清指定会话，别的会话正在生成的内容不受影响', () => {
    let store: StreamStore = initialStreamStore
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'a',
      action: { type: 'start', sessionId: 'a' },
    })
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'a',
      action: { type: 'delta', text: 'A' },
    })
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'b',
      action: { type: 'start', sessionId: 'b' },
    })
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'b',
      action: { type: 'delta', text: 'B' },
    })

    store = streamStoreReducer(store, { type: 'reset', sessionId: 'a' })
    expect(streamForSession(store, 'a').text).toBe('')
    expect(streamForSession(store, 'a').status).toBe('idle')
    expect(streamForSession(store, 'b').text).toBe('B')
  })

  it('reset(null) 清掉尚未落库的新会话', () => {
    let store: StreamStore = initialStreamStore
    store = streamStoreReducer(store, {
      type: 'stream',
      key: PENDING_KEY,
      action: { type: 'start', sessionId: null },
    })
    store = streamStoreReducer(store, {
      type: 'stream',
      key: PENDING_KEY,
      action: { type: 'delta', text: '新会话首轮' },
    })
    store = streamStoreReducer(store, { type: 'reset', sessionId: null })
    expect(streamForSession(store, null).text).toBe('')
    expect(store.streams[PENDING_KEY]).toBeUndefined()
  })

  it('reset 一个本来就没有流的会话不会新建空桶', () => {
    const store = streamStoreReducer(initialStreamStore, { type: 'reset', sessionId: 'a' })
    expect(store).toBe(initialStreamStore)
  })

  it('状态没变时返回同一个对象（避免多余渲染）', () => {
    const store = apply(initialStreamStore, [
      { type: 'stream', key: 'a', action: { type: 'start', sessionId: 'a' } },
    ])
    const same = streamStoreReducer(store, {
      type: 'stream',
      key: 'a',
      action: { type: 'unknown-action' as never },
    })
    expect(same).toBe(store)
  })

  it('桶键：没有会话 id 时落到 pending 键上', () => {
    expect(streamKey('abc')).toBe('abc')
    expect(streamKey(null)).toBe(PENDING_KEY)
  })

  it('取值优先真实桶，pending 桶只按 sessionId 兜底', () => {
    const streams = {
      // 迁移还没跑完的窗口：正文还挂在 pending 上，但 sessionId 已经指向真实会话
      [PENDING_KEY]: streamReducer(initialStreamState, {
        type: 'start',
        sessionId: 'real',
      }),
      other: streamReducer(initialStreamState, { type: 'start', sessionId: 'other' }),
    }
    expect(resolveKey(streams, 'real')).toBe(PENDING_KEY)
    expect(resolveKey(streams, 'other')).toBe('other')
    // 别人的 pending 桶不能被当成自己的
    expect(resolveKey(streams, 'third')).toBeNull()
    expect(resolveKey(streams, null)).toBe(PENDING_KEY)
  })

  it('没有流时返回空状态，不会新建桶也不会借用别的会话', () => {
    let store: StreamStore = initialStreamStore
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'a',
      action: { type: 'start', sessionId: 'a' },
    })
    store = streamStoreReducer(store, {
      type: 'stream',
      key: 'a',
      action: { type: 'delta', text: 'A' },
    })
    const b = streamForSession(store, 'b')
    expect(b).toBe(initialStreamState)
    expect(Object.keys(store.streams)).toEqual(['a'])
  })
})
