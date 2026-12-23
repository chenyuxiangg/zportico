import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

/** 读会话消息：用来确认「重新生成没有多出一条用户消息」。 */
async function messages(page: import('@playwright/test').Page, sessionId: string) {
  const response = await page.request.get(`/api/v1/sessions/${sessionId}/messages?limit=50`)
  expect(response.ok()).toBeTruthy()
  const body = (await response.json()) as {
    items: Array<{
      role: string
      turn_id?: string
      content: Array<{ type: string; text?: string }>
    }>
  }
  return body.items
}

test('重新生成最后一轮：用户消息不重复，旧轮被替换', async ({ page }) => {
  await login(page)
  const { id } = await newChat(page, 'regen')
  await send(page, 'hello regen')
  await expect(page.getByText('E2E_OK').last()).toBeVisible()

  const before = await messages(page, id)
  const usersBefore = before.filter((item) => item.role === 'user')
  expect(usersBefore).toHaveLength(1)
  const oldTurn = before.find((item) => item.role === 'assistant')?.turn_id

  await page.getByRole('button', { name: '重新生成' }).click()

  await expect
    .poll(async () => {
      const items = await messages(page, id)
      const assistants = items.filter((item) => item.role === 'assistant')
      return assistants.length === 1 && assistants[0].turn_id !== oldTurn ? 'new' : 'old'
    })
    .toBe('new')
  const after = await messages(page, id)
  expect(after.filter((item) => item.role === 'user')).toHaveLength(1)
  expect(after.filter((item) => item.role === 'assistant').length).toBe(1)
})

test('编辑并重发：替换最后一轮的用户文本', async ({ page }) => {
  await login(page)
  const { id } = await newChat(page, 'edit')
  await send(page, 'original prompt')
  await expect(page.getByText('E2E_OK').last()).toBeVisible()
  const oldTurn = (await messages(page, id)).find((item) => item.role === 'assistant')?.turn_id

  await page.getByRole('button', { name: '编辑并重发' }).click()
  const composer = page.locator('#composer')
  await expect(composer).toHaveValue('original prompt')
  await composer.fill('edited prompt')
  await composer.press('Enter')

  await expect
    .poll(async () => {
      const items = await messages(page, id)
      const users = items.filter((item) => item.role === 'user')
      const assistants = items.filter((item) => item.role === 'assistant')
      if (users.length !== 1 || assistants.length !== 1) return `users=${users.length}`
      if (assistants[0].turn_id === oldTurn) return 'old-turn'
      return users[0].content.find((part) => part.type === 'text')?.text ?? ''
    })
    .toBe('edited prompt')
})
