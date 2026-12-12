import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

test('工具审批可见，批准后继续收到最终回复', async ({ page }) => {
  await login(page)
  await newChat(page)
  await send(page, 'please approval')
  const allow = page.getByRole('button', { name: '允许一次' })
  await expect(allow).toBeVisible()
  await allow.click()
  await expect(page.getByText('E2E_OK')).toBeVisible()
  await expect(page.getByText('待确认')).toHaveCount(0)
})
