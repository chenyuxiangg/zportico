/**
 * 错误条的两种「下一步动作」：页面太旧只给刷新，可重试才给重试。
 *
 * 用静态渲染（与 WorkTokenForm.test.tsx 一致），不依赖浏览器环境。
 */
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import { ErrorBar } from './ErrorBar'

describe('ErrorBar', () => {
  it('client_outdated：说清是页面版本过旧，只给「刷新页面」', () => {
    const html = renderToStaticMarkup(
      <ErrorBar
        code="client_outdated"
        message="这个页面还在发送已废弃的 tools 字段。请强制刷新页面后重新发送。"
        retryable={false}
      />,
    )

    expect(html).toContain('页面版本过旧')
    expect(html).toContain('刷新页面')
    // 重试对旧页面没有意义：同一份旧请求会被再拒一次。
    expect(html).not.toContain('>重试<')
  })

  it('可重试的普通错误：给「重试」，不给「刷新页面」', () => {
    const html = renderToStaticMarkup(
      <ErrorBar
        code="stream_interrupted"
        message="连接中断，请重新生成。"
        retryable={true}
        onRetry={() => undefined}
      />,
    )

    expect(html).toContain('出错了')
    expect(html).toContain('重试')
    expect(html).not.toContain('刷新页面')
  })
})
