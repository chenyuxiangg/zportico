import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

test('长会话刷新定位底部，轨迹包含多轮', async ({ page }) => {
  await login(page)
  await newChat(page)
  for (let i = 1; i <= 14; i += 1) {
    await send(page, `message ${i}`)
    await expect(page.getByText('E2E_OK').last()).toBeVisible()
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
  await page.getByRole('button', { name: '轨迹' }).click()
  await expect(page.getByText(/^Turn \d+/).last()).toBeVisible()
})

test('回合结束后轨迹立即刷新，不丢轮次', async ({ page }) => {
  await login(page)
  await newChat(page)
  for (let i = 1; i <= 2; i += 1) {
    await send(page, `message ${i}`)
    await expect(page.getByText('E2E_OK').last()).toBeVisible()
  }

  await page.getByRole('button', { name: '轨迹' }).click()
  await expect(page.getByText(/^Turn 2 ·/)).toBeVisible()

  // 停在轨迹页继续提问：这一轮结束后轨迹必须重新拉取，
  // 而不是因为缓存 staleTime 显示旧的 2 轮。
  await send(page, 'message 3')
  await expect(page.getByText(/^Turn 3 ·/)).toBeVisible()
  await expect(page.getByText(/^Turn 2 ·/)).toBeVisible()
})
