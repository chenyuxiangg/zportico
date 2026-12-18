import { expect, test } from '@playwright/test'

import { login } from './helpers'

test('手机设置使用顶部横向 tab', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await login(page)
  await page.getByRole('complementary').getByRole('button', { name: '设置' }).click()
  for (const tab of ['模型', '沙箱与 agent', '技能', 'MCP', '外观', '高级']) {
    await expect(page.getByRole('button', { name: tab, exact: true })).toBeVisible()
  }
})
