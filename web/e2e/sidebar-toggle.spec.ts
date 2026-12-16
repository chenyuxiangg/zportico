import { expect, test } from '@playwright/test'

import { login, newChat } from './helpers'

/**
 * 左右两侧侧栏都能收起与展开，且状态进 localStorage：刷新后保持收起。
 * 收起后正文吃满，顶栏按钮的 aria-label / aria-expanded 跟着换向。
 */
test('两侧侧栏可收起与展开，刷新后保持', async ({ page }) => {
  await login(page)
  await newChat(page)

  const sidebar = page.getByTestId('session-sidebar')
  const rightPanel = page.getByTestId('right-panel')
  await expect(sidebar).toBeVisible()
  await expect(rightPanel).toBeVisible()

  // 左栏：收起后不在 DOM 里，按钮换成「展开会话列表」
  const collapseLeft = page.getByRole('button', { name: '收起会话列表' })
  await expect(collapseLeft).toHaveAttribute('aria-expanded', 'true')
  await collapseLeft.click()
  await expect(sidebar).toHaveCount(0)
  const expandLeft = page.getByRole('button', { name: '展开会话列表' })
  await expect(expandLeft).toHaveAttribute('aria-expanded', 'false')
  await expandLeft.click()
  await expect(sidebar).toBeVisible()

  // 右栏：收起后不在 DOM 里，按钮换成「展开文件栏」
  const collapseRight = page.getByRole('button', { name: '收起文件栏' })
  await expect(collapseRight).toHaveAttribute('aria-expanded', 'true')
  await collapseRight.click()
  await expect(rightPanel).toHaveCount(0)
  const expandRight = page.getByRole('button', { name: '展开文件栏' })
  await expect(expandRight).toHaveAttribute('aria-expanded', 'false')

  // 收起状态进 localStorage：刷新后右栏仍是收起，再点一次能回来
  await page.reload()
  await expect(page.locator('#composer')).toBeEnabled()
  await expect(page.getByTestId('right-panel')).toHaveCount(0)
  await page.getByRole('button', { name: '展开文件栏' }).click()
  await expect(page.getByTestId('right-panel')).toBeVisible()

  // 两侧都收起时正文仍可用，且不出现横向滚动
  await page.getByRole('button', { name: '收起会话列表' }).click()
  await page.getByRole('button', { name: '收起文件栏' }).click()
  await expect(sidebar).toHaveCount(0)
  await expect(rightPanel).toHaveCount(0)
  await expect(page.locator('#composer')).toBeEnabled()
  const width = await page.evaluate(() => ({
    scroll: document.documentElement.scrollWidth,
    client: document.documentElement.clientWidth,
  }))
  expect(width.scroll).toBeLessThanOrEqual(width.client)

  // 复原，别把收起状态留给同批次后面的用例（同一浏览器上下文复用 storage）
  await page.getByRole('button', { name: '展开会话列表' }).click()
  await page.getByRole('button', { name: '展开文件栏' }).click()
  await expect(page.getByTestId('session-sidebar')).toBeVisible()
  await expect(page.getByTestId('right-panel')).toBeVisible()
})
