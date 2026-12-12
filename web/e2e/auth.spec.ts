import { expect, test } from '@playwright/test'

import { login } from './helpers'

test('登录后刷新仍保持会话', async ({ page }) => {
  await login(page)
  await page.reload()
  await expect(page.getByRole('button', { name: '新建会话' })).toBeVisible()
})
