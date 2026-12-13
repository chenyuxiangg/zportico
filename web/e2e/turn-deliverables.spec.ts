import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

test('写文件后最后一轮自动给出可预览的本轮产出', async ({ page }) => {
  await login(page)
  await newChat(page)

  await send(page, 'diffwrite demo')
  await expect(page.getByText('待确认 · write')).toBeVisible()
  await page.getByRole('button', { name: '允许一次' }).click()
  await expect(page.getByText('E2E_OK').last()).toBeVisible()

  const deliverables = page.getByTestId('turn-deliverables')
  await expect(deliverables).toBeVisible()
  await expect(deliverables).toContainText('本轮产出')
  await expect(deliverables).toContainText('demo.txt')

  // Diff 入口：write 结果自带 meta.diff，直接打开 Diff 视图
  await deliverables.getByRole('button', { name: '查看 demo.txt 的 diff' }).click()
  const diffDialog = page.getByRole('dialog', { name: 'demo.txt diff' })
  await expect(diffDialog).toBeVisible()
  await expect(diffDialog.locator('.ade-diff-row.add')).toHaveCount(2)
  await expect(diffDialog).toContainText('hello')
  await expect(diffDialog).toContainText('diff')
  await page.keyboard.press('Escape')
  await expect(diffDialog).toBeHidden()

  // 文本预览入口
  await deliverables.getByRole('button', { name: '预览 demo.txt' }).click()
  const textDialog = page.getByRole('dialog', { name: 'demo.txt 预览' })
  await expect(textDialog).toBeVisible()
  await expect(textDialog).toContainText('hello')
  await expect(textDialog).toContainText('diff')
  await page.keyboard.press('Escape')
  await expect(textDialog).toBeHidden()

  // 下载入口存在
  await expect(deliverables.getByRole('link', { name: '下载 demo.txt' })).toBeVisible()
})
