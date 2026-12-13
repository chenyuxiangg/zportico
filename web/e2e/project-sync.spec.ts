import { expect, test } from '@playwright/test'

import { login } from './helpers'

test('创建项目并同步主仓', async ({ page }) => {
  await login(page)
  // 项目名唯一：重复跑同一份测试时（--repeat-each / 本地连跑）不会命中旧项目，
  // 否则侧栏会出现两个同名项目的「同步」按钮，严格模式直接撞车。
  const name = `sync-proj-${Date.now().toString(36)}`
  const info = (await (await page.request.get('/api/v1/e2e/info')).json()) as {
    workspace: string
    repo_url: string
  }
  const created = await page.request.post('/api/v1/projects', {
    data: { name, workspace: info.workspace, repo_url: info.repo_url },
  })
  expect(created.ok()).toBeTruthy()
  await page.reload()
  const sync = page.getByRole('button', { name: `同步项目 ${name} 的代码` })
  await expect(sync).toBeVisible()
  await sync.click()
  await expect(page.getByRole('status')).toContainText('项目已同步到')
})
