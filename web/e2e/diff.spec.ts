import { expect, test } from '@playwright/test'

import { login, send } from './helpers'

test('文件修改后可在 Worktree 的 Diff 视图查看', async ({ page }) => {
  await login(page)
  const info = (await (await page.request.get('/api/v1/e2e/info')).json()) as {
    repo_url: string
  }
  // 用 demo-repo 建会话，自动开 worktree，写出的文件会出现在 Worktree 变更列表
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

  await page.getByRole('tab', { name: 'Worktree' }).click()
  const changed = page
    .getByTestId('right-panel')
    .getByRole('button', { name: '查看 demo.txt 的 diff' })
  await expect(changed).toBeVisible({ timeout: 15_000 })
  await changed.click()

  const dialog = page.getByRole('dialog', { name: 'demo.txt diff' })
  await expect(dialog).toBeVisible()
  await expect(dialog).toContainText('新文件')
  await expect(dialog.locator('.ade-diff-row.add')).toHaveCount(2)
  await expect(dialog).toContainText('hello')
  await expect(dialog).toContainText('diff')

  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
})
