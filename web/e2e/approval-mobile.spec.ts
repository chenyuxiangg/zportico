import { expect, test } from '@playwright/test'

import { login, send } from './helpers'

/** 元素完整落在 [viewport / 滚动容器] 里（含 1px 取整容差）。 */
async function assertInsideViewport(page: import('@playwright/test').Page, selector: string) {
  const box = await page.locator(selector).first().boundingBox()
  const size = page.viewportSize()
  expect(box).not.toBeNull()
  expect(size).not.toBeNull()
  if (!box || !size) return
  expect(box.x).toBeGreaterThanOrEqual(-1)
  expect(box.x + box.width).toBeLessThanOrEqual(size.width + 1)
  expect(box.y).toBeGreaterThanOrEqual(-1)
  expect(box.y + box.height).toBeLessThanOrEqual(size.height + 1)
}

test('iPhone 视口：审批按钮完整落在可视区内，横向不溢出', async ({ page }) => {
  // iPhone 13 mini 的窄宽 + 键盘弹起后的矮高（iOS 上 100dvh 不跟键盘缩，最容易翻车）
  await page.setViewportSize({ width: 375, height: 560 })
  await login(page)
  const created = await page.request.post('/api/v1/sessions', { data: {} })
  expect(created.ok()).toBeTruthy()
  const session = (await created.json()) as { id: string }
  await page.goto(`/?session=${session.id}`)
  await expect(page.locator('#composer')).toBeEnabled()
  await send(page, 'please approval')

  const allow = page.getByRole('button', { name: '允许一次' })
  await expect(allow).toBeVisible()
  await expect(page.getByTestId('mobile-pending-dock')).toBeVisible()
  // 抽屉贴在输入条上方，出现即在可视区（不等用户手动上滑）
  await assertInsideViewport(page, '#composer')
  const box = await allow.boundingBox()
  expect(box).not.toBeNull()
  if (box) {
    expect(box.x).toBeGreaterThanOrEqual(-1)
    expect(box.x + box.width).toBeLessThanOrEqual(375 + 1)
    expect(box.y).toBeGreaterThanOrEqual(-1)
    expect(box.y + box.height).toBeLessThanOrEqual(560 + 1)
  }

  // 审批模式选择器不能被挤出视口（320px 下曾右溢 21px）
  await page.setViewportSize({ width: 320, height: 568 })
  const width = await page.evaluate(() => document.documentElement.scrollWidth)
  expect(width).toBeLessThanOrEqual(320)
  await assertInsideViewport(page, 'select[aria-label="工具审批模式"]')

  await allow.click()
  await expect(page.getByText('待确认')).toHaveCount(0)
})
