import { expect, test } from '@playwright/test'

import { login, newChat, send, waitIdle } from './helpers'

test('长会话刷新定位底部，轨迹包含多轮', async ({ page }) => {
  await login(page)
  const { id } = await newChat(page)
  for (let i = 1; i <= 14; i += 1) {
    await send(page, `message ${i}`)
    await expect(page.getByText('E2E_OK').last()).toBeVisible()
    await waitIdle(page, id)
  }
  const scroll = page.locator('[data-chat-scroll]')
  await expect
    .poll(async () =>
      scroll.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight),
    )
    .toBeLessThanOrEqual(80)
  await page.reload()
  await expect
    .poll(async () =>
      page
        .locator('[data-chat-scroll]')
        .evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight),
    )
    .toBeLessThanOrEqual(80)
  await page.getByRole('button', { name: '轨迹', exact: true }).click()
  await expect(page.getByText(/^Turn \d+/).last()).toBeVisible()
})

test('回合结束后轨迹立即刷新，不丢轮次', async ({ page }) => {
  await login(page)
  await newChat(page)
  await send(page, 'message 1')
  await expect(page.getByText('E2E_OK').last()).toBeVisible()

  // 生成中切到轨迹页：turn.end 之后轨迹必须重新拉取，
  // 而不是因为缓存 staleTime 停留在旧的 1 轮。
  await send(page, 'message 2')
  await page.getByRole('button', { name: '轨迹', exact: true }).click()
  await expect(page.getByText(/^Turn 2 ·/)).toBeVisible()

  // 轨迹页是只读账本：不挂输入框。回对话页发消息，再切回轨迹页同样要刷新。
  await expect(page.locator('#composer')).toHaveCount(0)
  await page.getByRole('button', { name: '对话', exact: true }).click()
  await send(page, 'message 3')
  await expect(page.getByText('E2E_OK').last()).toBeVisible()
  await page.getByRole('button', { name: '轨迹', exact: true }).click()
  await expect(page.getByText(/^Turn 3 ·/)).toBeVisible()
  await expect(page.getByText(/^Turn 2 ·/)).toBeVisible()
})

test('轨迹页与用量页不显示输入框', async ({ page }) => {
  await login(page)
  await newChat(page)
  await send(page, 'message 1')
  await expect(page.getByText('E2E_OK').last()).toBeVisible()

  // 对话页有输入框
  await expect(page.locator('#composer')).toBeVisible()

  // 轨迹页：只读账本，没有可发消息的输入框
  await page.getByRole('button', { name: '轨迹', exact: true }).click()
  await expect(page.getByText(/^Turn 1 ·/)).toBeVisible()
  await expect(page.locator('#composer')).toHaveCount(0)

  // 用量页：同样没有
  await page.getByRole('button', { name: '用量', exact: true }).click()
  await expect(page.getByText('每 turn')).toBeVisible()
  await expect(page.locator('#composer')).toHaveCount(0)

  // 切回对话页，输入框回来且可用
  await page.getByRole('button', { name: '对话', exact: true }).click()
  await expect(page.locator('#composer')).toBeEnabled()
})
