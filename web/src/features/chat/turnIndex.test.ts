import { describe, expect, it } from 'vitest'

import type { Message } from '../../api/types'
import {
  SUMMARY_LIMIT,
  buildTurnIndex,
  messagePlainText,
  summarize,
  turnIndexById,
  turnStatusLabel,
} from './turnIndex'

function msg(overrides: Partial<Message> & Pick<Message, 'id'>): Message {
  return {
    session_id: 'sess',
    parent_id: null,
    role: 'assistant',
    content: [],
    usage: null,
    status: 'completed',
    created_at: '2026-12-13T10:00:00Z',
    item_type: 'message',
    meta: {},
    turn_id: null,
    ...overrides,
  }
}

const user = (id: string, turn: string, text: string) =>
  msg({ id, turn_id: turn, role: 'user', content: [{ type: 'text', text }] })

const assistant = (id: string, turn: string, text: string, status = 'completed') =>
  msg({ id, turn_id: turn, role: 'assistant', content: [{ type: 'text', text }], status })

describe('messagePlainText', () => {
  it('拼起所有 text 片段并压平空白', () => {
    const message = msg({
      id: 'm',
      content: [
        { type: 'reasoning', text: '想一下' },
        { type: 'text', text: '你好\n  世界' },
        { type: 'text', text: '！' },
      ],
    })
    expect(messagePlainText(message)).toBe('你好 世界！')
  })

  it('没有 text 片段时是空串', () => {
    expect(messagePlainText(msg({ id: 'm', content: [{ type: 'image' }] }))).toBe('')
  })
})

describe('summarize', () => {
  it('短文本原样返回', () => {
    expect(summarize('修一下分页')).toBe('修一下分页')
  })

  it('超过上限截断并补省略号', () => {
    const text = '一'.repeat(SUMMARY_LIMIT + 5)
    const out = summarize(text)
    expect(out.endsWith('…')).toBe(true)
    expect(Array.from(out)).toHaveLength(SUMMARY_LIMIT + 1)
  })

  it('按码点计数，不把 emoji 切成半个', () => {
    const out = summarize('🙂'.repeat(SUMMARY_LIMIT + 2))
    expect(Array.from(out)).toHaveLength(SUMMARY_LIMIT + 1)
    expect(out.includes('\uFFFD')).toBe(false)
  })
})

describe('buildTurnIndex', () => {
  it('按出现顺序编号，锚点是该轮第一条消息', () => {
    const turns = buildTurnIndex([
      user('u1', 't1', '第一个问题'),
      assistant('a1', 't1', '第一个回答'),
      user('u2', 't2', '第二个问题'),
      assistant('a2', 't2', '第二个回答'),
    ])
    expect(turns.map((turn) => turn.index)).toEqual([1, 2])
    expect(turns.map((turn) => turn.turnId)).toEqual(['t1', 't2'])
    expect(turns[0].anchorMessageId).toBe('u1')
    expect(turns[1].anchorMessageId).toBe('u2')
    expect(turns[0].firstUserText).toBe('第一个问题')
    expect(turns[1].firstUserText).toBe('第二个问题')
  })

  it('工具条目也在轮里，但不抢锚点与摘要', () => {
    const turns = buildTurnIndex([
      user('u1', 't1', '改一下分页'),
      msg({ id: 'c1', turn_id: 't1', item_type: 'function_call', meta: { call_id: 'call_1' } }),
      msg({ id: 'o1', turn_id: 't1', role: 'tool', item_type: 'function_call_output' }),
      assistant('a1', 't1', '改好了'),
    ])
    expect(turns).toHaveLength(1)
    expect(turns[0].anchorMessageId).toBe('u1')
    expect(turns[0].firstUserText).toBe('改一下分页')
  })

  it('turn_id 为空的旧数据不参与编号', () => {
    const turns = buildTurnIndex([
      msg({ id: 'old1', role: 'user', content: [{ type: 'text', text: '远古消息' }] }),
      user('u1', 't1', '新问题'),
    ])
    expect(turns).toHaveLength(1)
    expect(turns[0].turnId).toBe('t1')
    expect(turns[0].index).toBe(1)
  })

  it('轮状态取最后一条助手消息的 status', () => {
    const turns = buildTurnIndex([
      user('u1', 't1', '问题'),
      assistant('a1', 't1', '一半就断了', 'failed'),
    ])
    expect(turns[0].status).toBe('failed')
  })

  it('没有用户消息的轮摘要为空串', () => {
    const turns = buildTurnIndex([assistant('a1', 't1', '主动生成')])
    expect(turns[0].firstUserText).toBe('')
    expect(turns[0].anchorMessageId).toBe('a1')
  })

  it('直播轮不在消息里时补一条 live 条目', () => {
    const turns = buildTurnIndex([user('u1', 't1', '老问题'), assistant('a1', 't1', '老回答')], {
      liveTurnId: 't2',
      liveStatus: 'streaming',
    })
    expect(turns).toHaveLength(2)
    expect(turns[1]).toMatchObject({
      turnId: 't2',
      index: 2,
      anchorMessageId: null,
      live: true,
      status: 'streaming',
    })
  })

  it('直播轮已在消息里时不重复添加，只标 live', () => {
    const turns = buildTurnIndex([user('u1', 't1', '问题'), assistant('a1', 't1', '答完了')], {
      liveTurnId: 't1',
      liveStatus: 'streaming',
    })
    expect(turns).toHaveLength(1)
    expect(turns[0].live).toBe(true)
    expect(turns[0].status).toBe('streaming')
  })

  it('done/error/stopped 之后 generationId 不再标 live（不再一直显示生成中）', () => {
    for (const liveStatus of ['done', 'error', 'stopped']) {
      const turns = buildTurnIndex([user('u1', 't1', '问题'), assistant('a1', 't1', '答完了')], {
        liveTurnId: 't1',
        liveStatus,
      })
      expect(turns).toHaveLength(1)
      expect(turns[0].live).toBe(false)
      // 状态来自已落库的助手消息（fixture 是 completed），不再被 liveStatus 覆盖
      expect(turns[0].status).toBe('completed')
    }
  })

  it('非法直播状态回退 streaming', () => {
    const turns = buildTurnIndex([], { liveTurnId: 't1', liveStatus: 'weird' })
    expect(turns[0].status).toBe('streaming')
  })

  it('空会话返回空列表', () => {
    expect(buildTurnIndex([])).toEqual([])
  })
})

describe('turnIndexById', () => {
  it('按 turnId 取回条目（分隔线据此显示第 N 轮）', () => {
    const turns = buildTurnIndex([
      user('u1', 't1', '一'),
      user('u2', 't2', '二'),
    ])
    const byId = turnIndexById(turns)
    expect(byId.get('t2')?.index).toBe(2)
    expect(byId.get('nope')).toBeUndefined()
  })
})

describe('turnStatusLabel', () => {
  it('覆盖常见状态', () => {
    expect(turnStatusLabel('completed')).toBe('完成')
    expect(turnStatusLabel('failed')).toBe('失败')
    expect(turnStatusLabel('stopped')).toBe('已停止')
    expect(turnStatusLabel('cancelled')).toBe('已停止')
    expect(turnStatusLabel('streaming')).toBe('生成中')
  })

  it('未知状态原样返回，空值回退完成', () => {
    expect(turnStatusLabel('weird')).toBe('weird')
    expect(turnStatusLabel('')).toBe('完成')
  })
})
