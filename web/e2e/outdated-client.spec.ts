import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

/**
 * 旧页面：网关回 `client_outdated` 时，界面要说「刷新页面」而不是「重试」。
 *
 * 线上真实案例（2026-12-23 `sess_c54b91c2b82a4bad`）：12 月 17 日之前打开、一直没
 * 刷新的标签页仍在请求体里带 `tools`，网关回 400「请求体不再接受 tools」；前端又把
 * 同一份请求自动续传了一次，同秒两条失败。现在网关回 409 `client_outdated` + 能照做
 * 的文案，前端不再对 4xx 续传，界面只给「刷新页面」。
 */
test('旧页面：client_outdated 时不重试，只提示刷新', async ({ page }) => {
  await login(page)
  await newChat(page)

  let attempts = 0
  await page.route('**/api/v1/chat/stream', async (route) => {
    attempts += 1
    await route.fulfill({
      status: 409,
      contentType: 'application/json',
      body: JSON.stringify({
        error: {
          code: 'client_outdated',
          message:
            '这个页面还在发送已废弃的 tools 字段（0.1.92 及更早的前端）。请强制刷新页面后重新发送；这条消息没有发出去，刷新后重发即可。',
          request_id: 'req_outdated',
        },
      }),
    })
  })

  await send(page, '你好')

  const alert = page.getByTestId('error-bar')
  await expect(alert).toBeVisible()
  await expect(alert).toContainText('页面版本过旧')
  await expect(alert.getByRole('button', { name: '刷新页面' })).toBeVisible()
  await expect(alert.getByRole('button', { name: '重试' })).toHaveCount(0)

  // 4xx 不自动续传：给续传留一点时间，确认没有第二条请求。
  await page.waitForTimeout(600)
  expect(attempts, 'client_outdated 不该被自动重发').toBe(1)
})
