import { expect, test } from '@playwright/test'

import { login } from './helpers'

test('手机设置使用顶部横向 tab', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await login(page)
  await page.getByRole('complementary').getByRole('button', { name: '设置', exact: true }).click()
  for (const tab of ['模型', '沙箱与 agent', '技能', 'MCP', '外观', '高级']) {
    await expect(page.getByRole('button', { name: tab, exact: true })).toBeVisible()
  }
})

test('侧栏里的「设置」按钮只有一个（项目行的按钮不能把它的定位器弄混）', async ({ page }) => {
  /** 侧栏项目行里新加的「设置项目 X 的沙箱权限」按钮，可访问名里也含「设置」，
   *  而 getByRole 的 name 默认是**子串**匹配 —— 用它找「设置」按钮会一次匹上三个，
   *  Playwright 直接报 strict mode violation，设置页整组用例全挂。
   *  这里钉住「精确名 '设置' 在侧栏里唯一」，以后再加同类按钮会立刻在这里红。
   */
  await login(page)
  const settings = page.getByRole('complementary').getByRole('button', { name: '设置', exact: true })
  await expect(settings).toHaveCount(1)
})
