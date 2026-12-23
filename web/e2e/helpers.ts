import { expect, type Page } from '@playwright/test'

export async function login(page: Page): Promise<void> {
  await page.goto('/')
  const password = page.getByLabel('密码')
  if (await password.count()) {
    await password.fill('e2e-password')
    await page.getByRole('button', { name: '登录' }).click()
  }
  const newSession = page.getByRole('button', { name: '新建会话' })
  const expand = page.getByRole('button', { name: '展开会话列表' })
  await expect(newSession.or(expand)).toBeVisible()
  if (!(await newSession.isVisible())) await expand.click()
  await expect(newSession).toBeVisible()
}

/** 建会话并打开它；返回会话 id（收件箱/接口断言时要用）。 */
export async function newChat(page: Page, title?: string): Promise<{ id: string }> {
  // 通过真实 API 建会话，避免侧栏查询/点击时序竞争；仍走同一个鉴权上下文
  const response = await page.request.post('/api/v1/sessions', {
    data: title ? { title } : {},
  })
  expect(response.ok()).toBeTruthy()
  const session = (await response.json()) as { id: string }
  await page.goto(`/?session=${session.id}`)
  await expect(page.locator('#composer')).toBeEnabled()
  await expect(page.getByText(title || '未命名会话').first()).toBeVisible()
  return { id: session.id }
}

export async function send(page: Page, text: string): Promise<void> {
  const composer = page.locator('#composer')
  await composer.fill(text)
  await composer.press('Enter')
}

/**
 * 等这一轮真的收尾（服务端 running=false）。
 *
 * 连续发消息的用例不能只看「E2E_OK 可见」：上一轮的回复还在屏幕上时，
 * 下一条会进收件箱排队，循环结束时队列可能还没排空（历史与用量都会少几轮）。
 */
export async function waitIdle(page: Page, sessionId: string): Promise<void> {
  await expect
    .poll(
      async () => {
        const response = await page.request.get(`/api/v1/sessions/${sessionId}/status`)
        if (!response.ok()) return 'http-error'
        const status = (await response.json()) as { running?: boolean }
        return status.running === true ? 'running' : 'idle'
      },
      { timeout: 20_000 },
    )
    .toBe('idle')
}
