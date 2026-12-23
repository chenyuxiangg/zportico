import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

test('工具审批可见，批准后继续收到最终回复', async ({ page }) => {
  await login(page)
  await newChat(page)
  await send(page, 'please approval')
  // 等待审批时：标题带角标，顶栏有待办入口（页面主动提示，而不是只靠内联卡片）
  await expect(page).toHaveTitle(/^\(1\) 待确认/)
  await expect(page.getByRole('button', { name: '待处理 1 项' })).toBeVisible()
  const allow = page.getByRole('button', { name: '允许一次' })
  await expect(allow).toBeVisible()
  await allow.click()
  // 流式块与落库消息会短暂各存在一份，取最后一条避免严格模式撞车
  await expect(page.getByText('E2E_OK').last()).toBeVisible()
  // 工具执行过程在对话里留一行可展开摘要（审计第 4 项）
  await expect(page.getByText(/本轮 1 个工具/).first()).toBeVisible()
  await expect(page.getByText('待确认')).toHaveCount(0)
})
