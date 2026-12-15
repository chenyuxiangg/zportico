import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

test('输入条：没有工具开关与请求覆盖入口', async ({ page }) => {
  await login(page)
  await newChat(page)

  // 工具开关：老按钮的文案是「工具 开 / 工具 关」（后面还跟着工具数）。
  await expect(page.getByRole('button', { name: /^工具\s*(开|关)/ })).toHaveCount(0)
  // 请求覆盖：图标按钮，aria-label 是「请求覆盖」。
  await expect(page.getByRole('button', { name: '请求覆盖' })).toHaveCount(0)
  // 覆盖面板本身也不能再出现（入口删了，面板就是死代码）。
  await expect(page.getByRole('region', { name: '本会话的请求覆盖' })).toHaveCount(0)
  // 底栏剩下的控件还在：审批模式（工具审批模式的 select）。
  await expect(page.locator('select[aria-label="工具审批模式"]')).toBeVisible()
})

test('工具恒开：每轮请求都带上已注册的工具表', async ({ page }) => {
  await login(page)
  await newChat(page)

  const requestPromise = page.waitForRequest(
    (request) => request.url().includes('/api/v1/chat/stream') && request.method() === 'POST',
  )
  await send(page, '你好')
  const request = await requestPromise
  const body = request.postDataJSON() as { tools?: { name: string }[] }
  // 没有开关可关，工具表必须一直在请求里。
  expect(Array.isArray(body.tools)).toBeTruthy()
  expect(body.tools?.length ?? 0).toBeGreaterThan(0)
  expect(body.tools?.map((tool) => tool.name)).toContain('read')
})
