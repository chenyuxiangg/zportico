import { expect, test, type Page } from '@playwright/test'

import { login, newChat, send } from './helpers'

async function buildTurns(page: Page, count: number, title?: string): Promise<void> {
  await login(page)
  await newChat(page, title)
  for (let i = 1; i <= count; i += 1) {
    // 上一轮还在流式时按 Enter 会被 isStreaming 守卫吞掉；先等停止按钮消失。
    await expect(page.getByRole('button', { name: /停止/ })).toHaveCount(0)
    await send(page, `message ${i}`)
    // 等这一轮真正结束（停止按钮消失）且只留下一条落库消息，再发下一条。
    await expect(page.getByRole('button', { name: /停止/ })).toHaveCount(0)
    await expect(page.getByText('E2E_OK')).toHaveCount(i)
  }
}

/** 顶栏当前轮序号（从 aria-label 解析，避免依赖几何推算）。 */
async function currentTurnIndex(page: Page): Promise<number> {
  const label = await page.getByRole('button', { name: /当前第 \d+ 轮/ }).getAttribute('aria-label')
  const matched = /当前第 (\d+) 轮/.exec(label ?? '')
  return matched ? Number(matched[1]) : 0
}

/** 某一轮距滚动容器顶部的距离（负值表示已滚过）。 */
async function distanceToTop(page: Page, turnId: string): Promise<number> {
  return page.evaluate((id) => {
    const scroller = document.querySelector<HTMLElement>('[data-chat-scroll]')
    const target = document.querySelector<HTMLElement>(`[data-turn-id="${id}"]`)
    if (!scroller || !target) return Number.NaN
    return target.getBoundingClientRect().top - scroller.getBoundingClientRect().top
  }, turnId)
}

async function distanceToBottom(page: Page): Promise<number> {
  return page.evaluate(() => {
    const el = document.querySelector<HTMLElement>('[data-chat-scroll]')
    if (!el) return Number.NaN
    return el.scrollHeight - el.scrollTop - el.clientHeight
  })
}

/**
 * 某一轮被「带到阅读线」：顶对齐到 ~96px 阅读线，**或者**已经贴底。
 *
 * 会话内容不够长时，最后几轮下方没有足够内容把它顶上来（滚动到顶也会被
 * 浏览器夹在最大 scrollTop），此时贴底才是正确结果，不该按固定像素判定。
 */
async function expectTurnAligned(page: Page, turnId: string, tolerance = 140): Promise<void> {
  await expect
    .poll(async () => {
      const top = await distanceToTop(page, turnId)
      const bottom = await distanceToBottom(page)
      if (top < tolerance || bottom <= 80) return 'ok'
      return `top=${Math.round(top)} bottom=${Math.round(bottom)}`
    })
    .toBe('ok')
}

async function turnIds(page: Page): Promise<string[]> {
  return page.evaluate(() =>
    Array.from(document.querySelectorAll<HTMLElement>('[data-chat-scroll] [data-turn-id]')).map(
      (node) => node.dataset.turnId ?? '',
    ),
  )
}

test('从轮次列表跳到第 3 轮', async ({ page }) => {
  await buildTurns(page, 14)
  // 最后一轮的助手消息落库前后会有一瞬：轮次总数已经把「流式中的 live 轮」
  // 算进去了，而它的锚点要等消息落库才出现在 DOM 里。轮询等锚点补齐。
  await expect.poll(async () => (await turnIds(page)).length).toBe(14)
  const ids = await turnIds(page)

  await page.getByRole('button', { name: /当前第 \d+ 轮/ }).click()
  await page.getByRole('menuitem', { name: /^第 3 轮/ }).click()

  await expectTurnAligned(page, ids[2], 120)
  await expect(page.getByRole('button', { name: /当前第 3 轮/ })).toBeVisible()
  // 轮次列表搜索：14 轮时出现搜索框
  await page.getByRole('button', { name: /当前第 \d+ 轮/ }).click()
  const search = page.getByRole('textbox', { name: '搜索轮次' })
  await expect(search).toBeVisible()
  await search.fill('message 11')
  await expect(page.getByRole('menuitem', { name: /^第 11 轮/ })).toBeVisible()
  await expect(page.getByRole('menuitem', { name: /^第 3 轮/ })).toHaveCount(0)
  await page.getByRole('menuitem', { name: /^第 11 轮/ }).click()
  await expect(page.getByRole('button', { name: /当前第 11 轮/ })).toBeVisible()
})

test('跳转后位置稳定，发新消息才回到底部', async ({ page }) => {
  await buildTurns(page, 6)
  const ids = await turnIds(page)

  await page.getByRole('button', { name: /当前第 \d+ 轮/ }).click()
  await page.getByRole('menuitem', { name: /^第 2 轮/ }).click()
  await expectTurnAligned(page, ids[1], 120)

  // 停在历史里：不需要「回到最新」以外的任何自动滚动
  await page.waitForTimeout(1200)
  await expectTurnAligned(page, ids[1])
  await expect(page.getByRole('button', { name: '回到最新' })).toBeVisible()

  // 自己发新消息是明确的「我要看最新」意图：恢复跟随
  await send(page, 'message 7')
  await expect(page.getByText('E2E_OK').last()).toBeVisible()
  await expect.poll(async () => distanceToBottom(page)).toBeLessThanOrEqual(80)
  await expect(page.getByRole('button', { name: '回到最新' })).toHaveCount(0)
})

test('上一轮 / 下一轮按钮按当前位置移动', async ({ page }) => {
  await buildTurns(page, 8)
  const ids = await turnIds(page)

  const start = await currentTurnIndex(page)
  expect(start).toBeGreaterThan(1)
  await page.getByRole('button', { name: '上一轮' }).click()
  await expect.poll(currentTurnIndex.bind(null, page)).toBe(start - 1)
  await expectTurnAligned(page, ids[start - 2])

  await page.getByRole('button', { name: '下一轮' }).click()
  await expect.poll(currentTurnIndex.bind(null, page)).toBe(start)

  // 第一轮时「上一轮」禁用而不是消失
  await page.getByRole('button', { name: /当前第 \d+ 轮/ }).click()
  await page.getByRole('menuitem', { name: /^第 1 轮/ }).click()
  await expect(page.getByRole('button', { name: '上一轮' })).toBeDisabled()
})

test('回到最新恢复跟随并落到底部', async ({ page }) => {
  await buildTurns(page, 10)
  await page.getByRole('button', { name: /当前第 \d+ 轮/ }).click()
  await page.getByRole('menuitem', { name: /^第 2 轮/ }).click()
  await expect(page.getByRole('button', { name: '回到最新' })).toBeVisible()
  await page.getByRole('button', { name: '回到最新' }).click()
  await expect.poll(distanceToBottom.bind(null, page)).toBeLessThanOrEqual(80)
  await expect(page.getByRole('button', { name: '回到最新' })).toHaveCount(0)
})

test('手机宽度不横向溢出，抽屉可选轮次', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 640 })
  await buildTurns(page, 8, 'turn-nav-mobile')
  const ids = await turnIds(page)

  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  )
  expect(overflow).toBeLessThanOrEqual(0)
  // 手机端只留胶囊（省宽度），上下轮按钮由抽屉里的列表承担
  await expect(page.getByRole('button', { name: '上一轮' })).toHaveCount(0)

  await page.getByRole('button', { name: /打开轮次列表/ }).click()
  const drawer = page.getByRole('menu', { name: '轮次列表' })
  await expect(drawer).toBeVisible()
  await drawer.getByRole('menuitem', { name: /^第 2 轮/ }).click()
  await expect(drawer).toHaveCount(0)
  await expectTurnAligned(page, ids[1])
})

test('键盘：Alt+↑ 上一轮、G 回最新', async ({ page }) => {
  await buildTurns(page, 6)
  await page.locator('body').click({ position: { x: 5, y: 5 } })
  const start = await currentTurnIndex(page)

  await page.keyboard.press('Alt+ArrowUp')
  await expect.poll(currentTurnIndex.bind(null, page)).toBe(start - 1)

  await page.keyboard.press('Shift+G')
  await expect.poll(currentTurnIndex.bind(null, page)).toBe(6)
  await expect.poll(distanceToBottom.bind(null, page)).toBeLessThanOrEqual(80)
})

test('桌面右缘轮次轨：hover 出摘要，点击跳转，不压正文', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await buildTurns(page, 6)
  const ids = await turnIds(page)

  const rail = page.getByRole('navigation', { name: '轮次轨' })
  await expect(rail).toBeVisible()
  // 轨道左缘不得压到正文右侧
  const geometry = await page.evaluate(() => {
    const railEl = document.querySelector<HTMLElement>('nav[aria-label="轮次轨"]')
    const bubble = document.querySelector<HTMLElement>('[data-chat-scroll] p')
    const railRect = railEl?.getBoundingClientRect()
    const bubbleRect = bubble?.getBoundingClientRect()
    return {
      railLeft: railRect?.left ?? 0,
      bubbleRight: bubbleRect?.right ?? 0,
    }
  })
  expect(geometry.railLeft).toBeGreaterThan(geometry.bubbleRight)

  const firstTick = rail.getByRole('button').first()
  await firstTick.hover()
  await expect(page.getByRole('tooltip')).toContainText('第 1 轮')
  await firstTick.click()
  await expect(page.getByRole('button', { name: /当前第 1 轮/ })).toBeVisible()
  await expectTurnAligned(page, ids[0])
})

test('刷新后回到上次读到的那一轮', async ({ page }) => {
  await buildTurns(page, 8, 'turn-anchor-restore')
  const ids = await turnIds(page)

  await page.getByRole('button', { name: /当前第 \d+ 轮/ }).click()
  await page.getByRole('menuitem', { name: /^第 3 轮/ }).click()
  await expectTurnAligned(page, ids[2], 120)
  // 等阅读锚点节流写入 localStorage
  await page.waitForTimeout(600)

  await page.reload()
  await expect(page.locator('#composer')).toBeEnabled()
  await expectTurnAligned(page, ids[2], 200)
  await expect(page.getByRole('button', { name: '回到最新' })).toBeVisible()
})
