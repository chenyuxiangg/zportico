import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

/**
 * 跨会话串台（回归）：A 会话正在生成时切到 B，A 的实时正文不能出现在 B 里。
 *
 * 旧实现只有一份全局流状态：A 的 delta 往这份状态里追加，而消息列表是拿
 * 「当前会话的消息 + 这份状态」渲染的，于是切到 B 后 A 的正文直接长在 B 上。
 * 现在流状态按会话分桶，B 只读自己那一桶（空），A 切回去还在。
 */
test('A 生成中切到 B，A 的正文不会渲染在 B 里', async ({ page }) => {
  await login(page)
  // 用 slowbackground 这个假模型 prompt：先出一段字，再等 2 秒出下一段，
  // 正好给出「第一段已经在流、还没结束」的窗口用来切会话。
  const a = await newChat(page, `cross-a-${Date.now().toString(36)}`)
  const b = await newChat(page, `cross-b-${Date.now().toString(36)}`)

  // 回到 A 发一条会慢慢生成的消息
  await page.goto(`/?session=${a.id}`)
  await expect(page.locator('#composer')).toBeEnabled()
  await send(page, 'slowbackground')
  await expect(page.getByText('后台继续生成').first()).toBeVisible()

  // A 还在生成时就切到 B
  await page.getByRole('button', { name: `cross-b-`, exact: false }).first().click()
  await expect(page).toHaveURL(new RegExp(`session=${b.id}`))
  await expect(page.locator('#composer')).toBeEnabled()

  // B 里既没有 A 的正文，也没有「正在生成」的指示
  await expect(page.getByText('后台继续生成')).toHaveCount(0)
  await expect(page.getByText('E2E_BG_OK')).toHaveCount(0)
  await expect(page.getByText('开始一段对话')).toBeVisible()

  // 等 A 那一轮在服务端跑完，B 仍然干净
  await page.waitForTimeout(4_000)
  await expect(page.getByText('E2E_BG_OK')).toHaveCount(0)

  // 切回 A：那一轮的正文在 A 自己那里（落库或同步流重放都算），而且只有一份
  // （流式块与落库消息不能同时显示同一段正文）
  await page.getByRole('button', { name: `cross-a-`, exact: false }).first().click()
  await expect(page).toHaveURL(new RegExp(`session=${a.id}`))
  await expect(page.getByText('E2E_BG_OK').last()).toBeVisible({ timeout: 20_000 })
  await expect(page.getByText('E2E_BG_OK')).toHaveCount(1)
})
