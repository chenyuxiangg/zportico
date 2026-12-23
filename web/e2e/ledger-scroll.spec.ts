import { expect, test } from '@playwright/test'

import { login, send, waitIdle } from './helpers'

/**
 * 只读账本页（用量 / 轨迹）必须真的能纵向滚。
 *
 * 回归：这两个视图的根节点是 `flex-1 overflow-y-auto`，缺 `min-h-0`。
 * flex 列里子项默认 `min-height: auto`，会被内容撑高，可滚距离变成 0；
 * 外壳 `.ade-app-shell` 又有 `overflow-hidden`，溢出部分被直接裁掉——
 * 现象就是「turn 列表没有垂直滚动条，后面的轮次既看不到也滚不到」。
 * 设置页当年是同一个坑（见 settings-scroll-mobile.spec.ts）。
 */

const TURNS = 40

/** 滚动区的可滚距离、是否超出视口、滚到底后最后一块内容是否完整可见。 */
async function measureScroll(page: import('@playwright/test').Page, testId: string) {
  return page.evaluate((id) => {
    const scroller = document.querySelector<HTMLElement>(`[data-testid="${id}"]`)
    if (!scroller) return null
    const box = scroller.getBoundingClientRect()
    const reachable = scroller.scrollHeight - scroller.clientHeight
    scroller.scrollTop = scroller.scrollHeight
    const last = scroller.lastElementChild?.getBoundingClientRect()
    return {
      client: scroller.clientHeight,
      scroll: scroller.scrollHeight,
      reachable,
      scrolled: Math.round(scroller.scrollTop),
      viewportHeight: window.innerHeight,
      bottom: Math.round(box.bottom),
      // >0 表示滚到底后最后一块内容仍被挡在滚动区下方
      unreachable: last ? Math.round(last.bottom - box.bottom) : 0,
    }
  }, testId)
}

/** 用真实接口建会话并打开：手机上会话列表是抽屉，侧栏标题不在 DOM 里。 */
async function openSession(page: import('@playwright/test').Page): Promise<void> {
  await login(page)
  const created = await page.request.post('/api/v1/sessions', { data: {} })
  expect(created.ok()).toBeTruthy()
  const session = (await created.json()) as { id: string }
  await page.goto(`/?session=${session.id}`)
  await expect(page.locator('#composer')).toBeEnabled()
  for (let i = 1; i <= TURNS; i += 1) {
    await send(page, `message ${i}`)
    await expect(page.getByText('E2E_OK').last()).toBeVisible()
    await waitIdle(page, session.id)
  }
}

for (const viewport of [
  { name: 'iPhone 15', width: 393, height: 852 },
  { name: '桌面 1440', width: 1440, height: 900 },
]) {
  test(`${viewport.name}：用量页的每 turn 列表能纵向滚到末尾`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height })
    await openSession(page)

    await page.getByRole('button', { name: '用量', exact: true }).click()
    await expect(page.getByText(`Turn ${TURNS}`)).toBeVisible()
    const metrics = await measureScroll(page, 'usage-scroll')
    expect(metrics).not.toBeNull()
    if (!metrics) return

    // 滚动区不能伸出视口：伸出去的部分会被外壳裁掉，等于滚不到
    expect(metrics.bottom).toBeLessThanOrEqual(metrics.viewportHeight + 1)
    // 20 轮必然超过一屏：可滚距离必须为正，滚到底最后一行完整可见
    expect(metrics.reachable).toBeGreaterThan(0)
    expect(metrics.scrolled).toBeGreaterThan(0)
    expect(metrics.unreachable).toBeLessThanOrEqual(1)
    // 最后一轮要真的落在滚动区可视范围内（不只是 DOM 里有）
    await expect(page.getByText(`Turn ${TURNS}`)).toBeInViewport()
  })

  test(`${viewport.name}：轨迹页能纵向滚到末尾`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height })
    await openSession(page)

    await page.getByRole('button', { name: '轨迹', exact: true }).click()
    await expect(page.getByText(new RegExp(`^Turn ${TURNS} ·`))).toBeVisible()
    const metrics = await measureScroll(page, 'trajectory-scroll')
    expect(metrics).not.toBeNull()
    if (!metrics) return

    expect(metrics.bottom).toBeLessThanOrEqual(metrics.viewportHeight + 1)
    expect(metrics.reachable).toBeGreaterThan(0)
    expect(metrics.scrolled).toBeGreaterThan(0)
    expect(metrics.unreachable).toBeLessThanOrEqual(1)
  })
}
