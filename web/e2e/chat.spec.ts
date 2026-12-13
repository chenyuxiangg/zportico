import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

test('发送消息并收到流式回复', async ({ page }) => {
  await login(page)
  await newChat(page)
  await send(page, 'hello')
  // 流式文本与落库后的消息会短暂各存在一份，取最后一条避免严格模式撞车
  await expect(page.getByText('E2E_OK').last()).toBeVisible()
})
