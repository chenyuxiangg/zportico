import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

test('工具调用必须展示审批卡', async ({ page }) => {
  await login(page)
  await newChat(page)
  await send(page, 'please approval')
  await expect(page.getByRole('button', { name: '允许一次' })).toBeVisible()
  await expect(page.getByRole('button', { name: '允许一次' })).toHaveCount(1)
})

// TODO(self-dev): 批准后的恢复请求与首轮流式落库在 E2E 单进程下会竞争 SQLite；
// 需要把 E2E 改成独立 app 进程或修复并发写锁后再启用。
test.fixme('批准后继续并收到最终回复', async ({ page }) => {
  await login(page)
  await newChat(page)
  await send(page, 'please approval')
  await page.getByRole('button', { name: '允许一次' }).click()
  await expect(page.getByText('E2E_OK')).toBeVisible()
})
