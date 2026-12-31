/**
 * 状态条在 goal 暂停时仍要出现：它是「继续目标 / 恢复续行」唯一的入口。
 *
 * 停止按钮取消 goal round 会按 cancel → pause 把目标暂停；暂停后状态条若不渲染，
 * 用户只能去翻接口或再发消息才能恢复续行（线上 sess_af504f650fd04a21 的真实反馈）。
 *
 * 用静态渲染（与 ErrorBar.test.tsx 一致），不依赖浏览器环境。
 */
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import type { GoalResponse } from '../../api/types'
import { SessionStatusStrip } from './SessionStatusStrip'
import { EMPTY_STATUS } from './sessionStatus'

const noop = () => {}

function renderStrip(goal: GoalResponse | undefined): string {
  return renderToStaticMarkup(
    <SessionStatusStrip
      status={EMPTY_STATUS}
      server={{ session_id: 's1', running: false, request_id: null }}
      goal={goal}
      inbox={[]}
      isStreaming={false}
      healthHint=""
      onStop={noop}
      onToggleGoal={noop}
      onContinueGoal={noop}
      onResolvePending={noop}
      onSteerInbox={noop}
      onRemoveInbox={noop}
    />,
  )
}

function goal(phase: 'active' | 'paused'): GoalResponse {
  return {
    goal: {
      id: 'g1',
      revision: 11,
      objective: '把开发做完',
      phase,
      rounds_started: 9,
      max_rounds: 0,
      blocked_reason: null,
    },
    // 线上 cancel → pause 只改 phase，armed 可能仍是 true：按钮必须仍显示「恢复续行」。
    armed: true,
  }
}

describe('SessionStatusStrip 的目标入口', () => {
  it('goal paused 时状态条仍渲染（展开区才有继续目标/恢复续行按钮）', () => {
    const html = renderStrip(goal('paused'))

    expect(html).toContain('目标已暂停')
    expect(html).toContain('第 9 轮（不限）')
    expect(html).toContain('aria-expanded="false"')
    expect(html).not.toContain('目标续行中')
  })

  it('goal active 时显示「目标续行中」', () => {
    const html = renderStrip(goal('active'))

    expect(html).toContain('目标续行中')
    expect(html).not.toContain('目标已暂停')
  })

  it('没有 goal 且没有其它状态时整条不渲染', () => {
    expect(renderStrip(undefined)).toBe('')
    expect(renderStrip({ goal: null, armed: false })).toBe('')
  })
})
