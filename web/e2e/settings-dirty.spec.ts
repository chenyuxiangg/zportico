import { expect, test } from '@playwright/test'

import { login } from './helpers'

test('设置页子组件草稿：切 tab 不丢，离开时确认', async ({ page }) => {
  await login(page)
  await page.getByRole('complementary').getByRole('button', { name: '设置', exact: true }).click()

  await page.getByRole('button', { name: 'Web 搜索', exact: true }).click()
  const provider = page.getByLabel('搜索后端')
  await expect(provider).toBeVisible()
  await provider.selectOption('tavily')

  // 切走再回来：组件保持挂载，草稿还在
  await page.getByRole('button', { name: '模型', exact: true }).click()
  await page.getByRole('button', { name: 'Web 搜索', exact: true }).click()
  await expect(page.getByLabel('搜索后端')).toHaveValue('tavily')

  let message = ''
  page.once('dialog', async (dialog) => {
    message = dialog.message()
    await dialog.dismiss()
  })
  await page.getByRole('button', { name: '返回对话' }).click()
  expect(message).toContain('未保存')
  // 取消后仍在设置页
  await expect(page.getByRole('button', { name: '返回对话' })).toBeVisible()

  page.once('dialog', async (dialog) => dialog.accept())
  await page.getByRole('button', { name: '返回对话' }).click()
  await expect(page.getByRole('button', { name: '返回对话' })).toHaveCount(0)
})
