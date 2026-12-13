import { expect, test } from '@playwright/test'

import { login, send } from './helpers'

test('文件查看器可读文件内容，Worktree 不再提示发布约定', async ({ page }) => {
  await login(page)
  const info = (await (await page.request.get('/api/v1/e2e/info')).json()) as {
    repo_url: string
  }
  const created = await page.request.post('/api/v1/sessions', {
    data: { workspace: info.repo_url },
  })
  expect(created.ok()).toBeTruthy()
  const session = (await created.json()) as { id: string }
  await page.goto(`/?session=${session.id}`)
  await expect(page.locator('#composer')).toBeEnabled()

  await send(page, 'diffwrite demo')
  await expect(page.getByText('待确认 · write')).toBeVisible()
  await page.getByRole('button', { name: '允许一次' }).click()
  await expect(page.getByText('E2E_OK').last()).toBeVisible()

  // Worktree tab：变更文件按目录分层，且不再出现发布约定文案
  await page.getByRole('tab', { name: 'Worktree' }).click()
  const panel = page.getByTestId('right-panel')
  await expect(panel.getByRole('button', { name: '查看 demo.txt 的 diff' })).toBeVisible({
    timeout: 15_000,
  })
  await expect(panel.getByText('根目录')).toBeVisible()
  await expect(panel).not.toContainText('ship 工具')
  await expect(panel).not.toContainText('AGENTS.md')

  // 文件 tab：选中文件后从这里打开查看器
  await page.getByRole('tab', { name: '文件' }).click()
  const fileRow = panel.getByRole('button', { name: /^demo\.txt/ })
  await expect(fileRow).toBeVisible({ timeout: 15_000 })
  await fileRow.click()
  await panel.getByRole('button', { name: '预览 demo.txt' }).click()

  const dialog = page.getByRole('dialog', { name: 'demo.txt 预览' })
  await expect(dialog).toBeVisible()
  await expect(dialog).toContainText('hello')
  await expect(dialog).toContainText('diff')
  await expect(dialog).toContainText('2 行')
  await expect(dialog.getByRole('link', { name: '下载 demo.txt' })).toBeVisible()

  // 折行开关与 Esc 关闭
  const wrapToggle = dialog.getByRole('button', { name: '关闭自动折行' })
  await expect(wrapToggle).toBeVisible()
  await wrapToggle.click()
  await expect(dialog.getByRole('button', { name: '开启自动折行' })).toBeVisible()

  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
})
