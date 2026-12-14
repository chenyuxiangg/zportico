import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

test('多端同步：一端发消息，另一端不用刷新就能看到', async ({ context, page }) => {
  await login(page)
  const session = await newChat(page, `sync-${Date.now().toString(36)}`)

  // 第二台设备（同源另一个标签页）：只打开同一会话，不做任何操作
  const other = await context.newPage()
  await login(other)
  await other.goto(`/?session=${session.id}`)
  await expect(other.locator('#composer')).toBeEnabled()

  await send(page, 'hello from desktop')
  await expect(page.getByText('E2E_OK').last()).toBeVisible()

  // 另一端的刷新来源是会话同步流（不是手动 reload，也不是本地 POST 通道）
  await expect(other.getByText('E2E_OK').last()).toBeVisible({ timeout: 15_000 })
  await expect(other.getByText('hello from desktop').first()).toBeVisible()
  await other.close()
})
