import { expect, test } from '@playwright/test'

import { login, newChat } from './helpers'

test('重命名会话', async ({ page }) => {
  await login(page)
  await newChat(page, 'rename-me')
  await page.getByRole('button', { name: '会话 rename-me 的操作' }).click()
  await page.getByRole('menuitem', { name: '重命名' }).click()
  const input = page.getByRole('textbox', { name: '会话标题' })
  await input.fill('renamed-session')
  await input.press('Enter')
  await expect(page.getByText('renamed-session').first()).toBeVisible()
})
