import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

test('HTML 交付物可在工具内浏览器渲染，也能从文件树预览', async ({ page }) => {
  await login(page)
  await newChat(page)

  await send(page, 'htmlpresent demo')
  await expect(page.getByText('待确认 · write')).toBeVisible()
  await page.getByRole('button', { name: '允许一次' }).click()
  await expect(page.getByText('E2E_OK').last()).toBeVisible()

  // present 交付卡片在轮次结束后仍保留，HTML 文件可直接渲染
  const render = page.getByRole('button', { name: '浏览器渲染' })
  await expect(render).toBeVisible()
  await render.click()

  const dialog = page.getByRole('dialog', { name: 'preview.html 预览' })
  await expect(dialog).toBeVisible()
  await expect(page.frameLocator('iframe[title="preview.html 预览"]').getByText('Hello Preview')).toBeVisible()

  // 源码/预览切换
  await dialog.getByRole('button', { name: '源码' }).click()
  await expect(dialog).toContainText('<h1>Hello Preview</h1>')
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()

  // 文件树入口：选中 HTML 文件后点「预览 HTML」
  await page.getByRole('tab', { name: '文件' }).click()
  const fileRow = page.getByRole('button', { name: /^preview\.html/ })
  await expect(fileRow).toBeVisible({ timeout: 15_000 })
  await fileRow.click()
  await page.getByRole('button', { name: '预览 preview.html' }).click()

  const dialogAgain = page.getByRole('dialog', { name: 'preview.html 预览' })
  await expect(dialogAgain).toBeVisible()
  await expect(
    page.frameLocator('iframe[title="preview.html 预览"]').getByText('Hello Preview'),
  ).toBeVisible()
})
