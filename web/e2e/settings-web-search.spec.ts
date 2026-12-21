import { expect, test } from '@playwright/test'

import { login } from './helpers'

test('设置 → Web 搜索：能看到当前生效后端，切换后端并保存', async ({ page }) => {
  await login(page)
  await page.getByRole('button', { name: '设置', exact: true }).first().click()
  await page.getByRole('button', { name: 'Web 搜索' }).click()

  await expect(page.getByText('当前生效：')).toBeVisible()
  const select = page.getByLabel('搜索后端')
  await select.selectOption('tavily')
  await page.getByRole('button', { name: '保存并重载 tools.web' }).click()
  await expect(page.getByRole('status')).toContainText('已写入')

  // 落库校验：接口回读就是刚保存的后端
  const state = (await (await page.request.get('/api/v1/settings/web')).json()) as {
    config: { search_provider: string }
  }
  expect(state.config.search_provider).toBe('tavily')

  // 复位成 auto，避免影响其它用例
  await select.selectOption('auto')
  await page.getByRole('button', { name: '保存并重载 tools.web' }).click()
  await expect
    .poll(async () => {
      const again = await (await page.request.get('/api/v1/settings/web')).json()
      return again.config.search_provider
    })
    .toBe('auto')
})
