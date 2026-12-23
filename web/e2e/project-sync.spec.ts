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
  await page.getByRole('button', { name: `项目 ${name} 的操作` }).click()
  await page.getByRole('menuitem', { name: '同步项目代码' }).click()
  const notice = page.getByRole('status').filter({ hasText: '项目已同步到' })
  await expect(notice).toBeVisible()
  await expect(notice).toContainText('新建会话使用新基线')
  // 渐显动画挂在 .ade-notice 上（web/src/styles/index.css）：确认走的是新提示条
  await expect(notice).toHaveClass(/ade-notice/)
  // 提示条是一次性的：渐显 → 保持 → 渐隐 → 自动消失（见 NoticeBar/noticeTiming.ts）。
  // 以前它会一直挂在页面顶部，只能被下一次操作顶掉。
  await expect(notice).toBeHidden({ timeout: 20_000 })
})

test('项目 Agent 配置：在项目名旁编辑 AGENTS.md 并立即保存', async ({ page }) => {
  await login(page)
  const name = `agents-proj-${Date.now().toString(36)}`
  const info = (await (await page.request.get('/api/v1/e2e/info')).json()) as {
    workspace: string
    repo_url: string
  }
  const created = await page.request.post('/api/v1/projects', {
    data: { name, workspace: info.workspace.replace('project-sync', name), repo_url: info.repo_url },
  })
  expect(created.ok()).toBeTruthy()
  const project = (await created.json()) as { id: string }
  await page.reload()

  await page.getByRole('button', { name: `项目 ${name} 的操作` }).click()
  await page.getByRole('menuitem', { name: 'Agent 配置（AGENTS.md）' }).click()
  const dialog = page.getByRole('dialog', { name: `${name} 的 Agent 配置` })
  await expect(dialog).toBeVisible()
  const editor = dialog.getByRole('textbox')
  await expect(editor).toBeEnabled()
  await editor.fill('# E2E 项目约定\n发布前跑 pytest\n')
  await dialog.getByRole('button', { name: '保存' }).click()
  await expect(dialog.getByText('已保存，下一轮对话立即生效。')).toBeVisible()

  const saved = (await (
    await page.request.get(`/api/v1/projects/${project.id}/instructions`)
  ).json()) as { text: string; exists: boolean }
  expect(saved.exists).toBe(true)
  expect(saved.text).toContain('E2E 项目约定')
  await dialog.getByRole('button', { name: '关闭' }).click()
})
