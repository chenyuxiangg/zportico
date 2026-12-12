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

export async function newChat(page: Page, title?: string): Promise<void> {
  // 通过真实 API 建会话，避免侧栏查询/点击时序竞争；仍走同一个鉴权上下文
  const response = await page.request.post('/api/v1/sessions', {
    data: title ? { title } : {},
  })
  expect(response.ok()).toBeTruthy()
  const session = (await response.json()) as { id: string }
  await page.goto(`/?session=${session.id}`)
  await expect(page.locator('#composer')).toBeEnabled()
  await expect(page.getByText(title || '未命名会话').first()).toBeVisible()
}

export async function send(page: Page, text: string): Promise<void> {
  const composer = page.locator('#composer')
  await composer.fill(text)
  await composer.press('Enter')
}
