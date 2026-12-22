import { expect, test } from '@playwright/test'

import { login } from './helpers'

test('工作令牌：新建、绑定会话、查看生效权限', async ({ page }) => {
  await login(page)
  await page.getByRole('button', { name: '设置', exact: true }).first().click()
  await page.getByRole('button', { name: '工作令牌', exact: true }).click()
  await page.getByRole('button', { name: '新建令牌' }).click()

  const dialog = page.getByRole('dialog', { name: '编辑工作令牌' })
  await dialog.getByLabel('名称').fill('E2E 只读令牌')
  await dialog.getByLabel('描述').fill('只读工作区')
  await dialog.getByLabel('启用').check()
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(page.getByText('E2E 只读令牌')).toBeVisible()

  await page.getByRole('button', { name: '返回对话' }).click()
  await page.getByRole('button', { name: '新建会话' }).click()
  await page.getByRole('button', { name: '会话授权' }).click()

  const authz = page.getByRole('dialog', { name: '会话授权' })
  await authz.getByRole('checkbox', { name: /E2E 只读令牌/ }).check()
  await authz.getByRole('button', { name: '保存' }).click()
  await expect(authz.getByText('已保存，下一轮工具调用生效')).toBeVisible()
  await expect(authz.getByText(/模式：bound/)).toBeVisible()
  await expect(authz.getByText(/工具：read/)).toBeVisible()
})
