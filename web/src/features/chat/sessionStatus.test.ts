import { describe, expect, it } from 'vitest'

import type { HumanInput, InboxItem, ToolApproval } from '../../api/types'
import { inboxEntryView, inboxSummary, inboxViews } from './inboxSemantics'
import {
  busyKind,
  deriveSessionStatus,
  EMPTY_STATUS,
  isIdle,
  statusHint,
} from './sessionStatus'

function inboxItem(overrides: Partial<InboxItem> = {}): InboxItem {
  return {
    id: 'i1',
    session_id: 's1',
    target: 'next_turn',
    text: '你好',
    seq: 1,
    created_at: '2026-12-17T00:00:00Z',
    state: 'queued',
    claim_id: null,
    ...overrides,
  }
}

function question(status: string): HumanInput {
  return {
    input_id: 'hi_q1',
    call_id: 'q1',
    session_id: 's1',
    request_id: 'r1',
    name: 'ask_user',
    question: '用哪个方案？',
    options: ['A', 'B'],
    status,
    answer: null,
    created_at: '2026-12-17T00:00:00Z',
    decided_at: null,
  }
}

function approval(status: string): ToolApproval {
  return {
    call_id: `c-${status}`,
    session_id: 's1',
    request_id: 'r1',
    name: 'read_text_file',
    arguments: {},
    status,
    decision: null,
    created_at: '2026-12-17T00:00:00Z',
    decided_at: null,
  }
}

describe('deriveSessionStatus（状态四字段）', () => {
  it('四个字段都为空时是空闲', () => {
    const status = deriveSessionStatus({})
    expect(status).toEqual(EMPTY_STATUS)
    expect(isIdle(status)).toBe(true)
  })

  it('running 与 pendingInteraction 是正交的', () => {
    // 审批挂起：轮次还开着（running），但没在干活，在等人
    const waiting = deriveSessionStatus({ running: true, pendingApprovals: [approval('pending')] })
    expect(waiting.running).toBe(true)
    expect(waiting.pendingInteraction).toBe(true)
    // 只看 running 会把「等人确认」误显示成「正在生成」——这正是拆四字段的理由
    expect(busyKind(waiting)).toBe('awaiting-approval')
    expect(busyKind(deriveSessionStatus({ running: true }))).toBe('generating')
  })

  it('已处理的审批不算待交互', () => {
    const status = deriveSessionStatus({
      pendingApprovals: [approval('approved'), approval('denied')],
    })
    expect(status.pendingInteraction).toBe(false)
  })

  it('完成的轮次在未读时标记 completionUnread', () => {
    expect(deriveSessionStatus({ lastOutcome: 'completed' }).completionUnread).toBe(true)
    expect(
      deriveSessionStatus({ lastOutcome: 'completed', lastOutcomeSeen: true }).completionUnread,
    ).toBe(false)
  })

  it('失败的轮次归 completionFailed，不归 unread', () => {
    const failed = deriveSessionStatus({ lastOutcome: 'failed' })
    expect(failed.completionFailed).toBe(true)
    expect(failed.completionUnread).toBe(false)
  })

  it('取消既不算完成也不算失败', () => {
    const cancelled = deriveSessionStatus({ lastOutcome: 'cancelled' })
    expect(cancelled.completionUnread).toBe(false)
    expect(cancelled.completionFailed).toBe(false)
  })

  it('提示语按优先级给出', () => {
    expect(statusHint(deriveSessionStatus({ running: true }))).toBe('正在生成')
    expect(
      statusHint(deriveSessionStatus({ running: true, pendingApprovals: [approval('pending')] })),
    ).toBe('等待你确认这次工具调用')
    expect(statusHint(EMPTY_STATUS)).toBe('')
  })

  it('等人回答时提示指向问题，不指向工具确认', () => {
    const status = deriveSessionStatus({
      running: false,
      pendingQuestions: [question('pending')],
    })
    expect(status.pendingInteraction).toBe(true)
    expect(status.pendingQuestion).toBe(true)
    expect(statusHint(status)).toBe('等你回答这个问题')
  })
})

describe('inboxEntryView（插话降级）', () => {
  it('轮次在跑时插话保持插入当前轮', () => {
    const view = inboxEntryView(inboxItem({ target: 'next_step' }), true)
    expect(view.effective).toBe('next_step')
    expect(view.degraded).toBe(false)
    expect(view.label).toBe('插话')
  })

  it('轮次已结束时插话降级为下一轮', () => {
    const view = inboxEntryView(inboxItem({ target: 'next_step' }), false)
    expect(view.effective).toBe('next_turn')
    expect(view.degraded).toBe(true)
    expect(view.label).toContain('本轮已结束')
  })

  it('next_turn 不受运行态影响', () => {
    for (const running of [true, false]) {
      const view = inboxEntryView(inboxItem({ target: 'next_turn' }), running)
      expect(view.effective).toBe('next_turn')
      expect(view.degraded).toBe(false)
    }
  })

  it('已领取的条目标记 claimed', () => {
    const view = inboxEntryView(inboxItem({ state: 'claimed', claim_id: 'c1' }), true)
    expect(view.claimed).toBe(true)
  })
})

describe('inboxSummary（队列摘要文案）', () => {
  it('空队列只报 0 条', () => {
    expect(inboxSummary([], true)).toBe('收件箱 · 排队 0 条')
  })

  it('分开统计排队与派发中', () => {
    const summary = inboxSummary(
      [inboxItem({ id: 'a' }), inboxItem({ id: 'b', state: 'claimed', claim_id: 'x' })],
      true,
    )
    expect(summary).toContain('排队 1 条')
    expect(summary).toContain('派发中 1 条')
  })

  it('有降级条目时明确提示', () => {
    const summary = inboxSummary([inboxItem({ target: 'next_step' })], false)
    expect(summary).toContain('1 条插话已改为下一轮')
  })

  it('轮次在跑时插话不报降级', () => {
    const summary = inboxSummary([inboxItem({ target: 'next_step' })], true)
    expect(summary).not.toContain('已改为下一轮')
  })

  it('inboxViews 与逐条计算一致', () => {
    const items = [inboxItem({ id: 'a', target: 'next_step' }), inboxItem({ id: 'b' })]
    expect(inboxViews(items, false).map((v) => v.effective)).toEqual(['next_turn', 'next_turn'])
    expect(inboxViews(items, true).map((v) => v.effective)).toEqual(['next_step', 'next_turn'])
  })
})
