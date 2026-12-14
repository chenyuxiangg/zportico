import { expect, test } from '@playwright/test'

import { login, newChat } from './helpers'

test('收件箱：空闲时排队的消息被自动派出', async ({ page }) => {
  await login(page)
  const session = await newChat(page, `inbox-${Date.now().toString(36)}`)

  // 直接写进服务端收件箱（模拟「生成中排队」的那条）
  const queued = await page.request.post(`/api/v1/sessions/${session.id}/inbox`, {
    data: { text: '排队的问题' },
  })
  expect(queued.status()).toBe(201)

  // 前端轮询发现空闲 + 队列非空 → 领取并发出 → 收到模型回复
  await expect(page.getByText('E2E_OK').last()).toBeVisible({ timeout: 25_000 })

  await expect
    .poll(async () => {
      const body = await (await page.request.get(`/api/v1/sessions/${session.id}/inbox`)).json()
      return body.items.length
    })
    .toBe(0)
})
