import { expect, test, type Page } from '@playwright/test'

import { login, newChat, send } from './helpers'

const VIEWPORTS = [
  { name: '桌面', width: 1280, height: 800 },
  { name: '手机', width: 375, height: 560 },
]

/** 元素完整落在视口里（含 1px 取整容差）。 */
async function assertInsideViewport(page: Page, selector: string) {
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

for (const viewport of VIEWPORTS) {
  test(`输入区（${viewport.name}）：空文本发送禁用，填写后点发送能收到回复`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height })
    await login(page)
    await newChat(page, `composer-ui-${viewport.width}-${Date.now().toString(36)}`)

    await expect(page.locator('#composer')).toBeVisible()
    const sendButton = page.getByRole('button', { name: '发送' })
    await expect(sendButton).toBeVisible()
    await expect(sendButton).toBeDisabled()

    await page.locator('#composer').fill('你好')
    await expect(sendButton).toBeEnabled()
    await sendButton.click()
    await expect(page.getByText('E2E_OK').last()).toBeVisible({ timeout: 25_000 })
    // 发出去后清空，发送按钮回到禁用态
    await expect(page.locator('#composer')).toHaveValue('')
    await expect(sendButton).toBeDisabled()
  })

  test(`输入区（${viewport.name}）：多行自动增高有上限且不横向溢出`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height })
    await login(page)
    await newChat(page, `composer-grow-${viewport.width}-${Date.now().toString(36)}`)

    const composer = page.locator('#composer')
    await composer.fill('一行')
    await expect.poll(async () => (await composer.boundingBox())?.height ?? 0).toBeGreaterThan(0)
    const single = await composer.boundingBox()
    expect(single).not.toBeNull()

    await composer.fill(
      Array.from({ length: 30 }, (_, index) => `第 ${index + 1} 行内容`).join('\n'),
    )
    await expect
      .poll(async () => (await composer.boundingBox())?.height ?? 0)
      .toBeGreaterThan((single?.height ?? 0) + 20)

    const grown = await composer.boundingBox()
    expect(grown).not.toBeNull()
    // max-h-40 = 160px：远低于 300px，输入框不会吃掉消息区
    expect(grown?.height ?? 0).toBeLessThanOrEqual(300)

    const metrics = await composer.evaluate((element) => {
      const textarea = element as HTMLTextAreaElement
      return {
        scrollWidth: textarea.scrollWidth,
        clientWidth: textarea.clientWidth,
        height: textarea.getBoundingClientRect().height,
      }
    })
    expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.clientWidth + 1)
    expect(metrics.height).toBeLessThanOrEqual(161)
  })
}

test('输入区（320px）：审批下拉与 composer 都在视口内，无横向溢出', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 })
  await login(page)
  await newChat(page, `composer-320-${Date.now().toString(36)}`)

  await expect(page.locator('#composer')).toBeVisible()
  await expect(page.locator('select[aria-label="工具审批模式"]')).toBeVisible()
  await assertInsideViewport(page, '#composer')
  await assertInsideViewport(page, 'select[aria-label="工具审批模式"]')

  await expect
    .poll(() => page.evaluate(() => document.documentElement.scrollWidth))
    .toBeLessThanOrEqual(320)
})

test('输入区（手机）：思考强度、审批与发送保持同一行，不换行', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 560 })
  await login(page)
  await newChat(page, `composer-row-${Date.now().toString(36)}`)

  // 选一个带思考强度的型号：真实手机上这一项最关键，它会把工具条挤到第二行。
  await page.getByRole('button', { name: '选择模型' }).click()
  await page
    .getByRole('listbox', { name: '选择模型' })
    .getByRole('option')
    .filter({ hasText: 'MiniMax-M4' })
    .first()
    .click()
  await expect(page.getByRole('button', { name: '思考强度' })).toBeVisible()

  const measure = () =>
    page.evaluate(() => {
      const center = (element: Element) => {
        const rect = element.getBoundingClientRect()
        return (rect.top + rect.bottom) / 2
      }
      const pick = (selector: string) => {
        const element = document.querySelector(selector)
        return element ? center(element) : null
      }
      const toolbar = document.querySelector('[data-testid="composer-toolbar"]')
      return {
        model: pick('button[aria-label="选择模型"]'),
        effort: pick('button[aria-label="思考强度"]'),
        approval: pick('select[aria-label="工具审批模式"]'),
        send: pick('button[aria-label="发送"]'),
        toolbarHeight: toolbar?.getBoundingClientRect().height ?? 0,
      }
    })

  const assertSameRow = (centers: Array<number | null>) => {
    const values = centers.filter((value): value is number => value !== null)
    expect(values.length).toBeGreaterThanOrEqual(3)
    expect(Math.max(...values) - Math.min(...values)).toBeLessThanOrEqual(3)
  }

  // 375：型号、思考强度、审批、发送必须同一条水平线（旧布局会把审批+发送折到下一行）。
  const wide = await measure()
  assertSameRow([wide.model, wide.effort, wide.approval, wide.send])
  expect(wide.toolbarHeight).toBeLessThanOrEqual(60)
  const effortText = await page
    .getByRole('button', { name: '思考强度' })
    .evaluate((element) => (element as HTMLElement).innerText)
  expect(effortText.trim()).toBe('')

  // 320：思考强度改成纯图标但仍保留，所有控件仍是一行且不横向溢出。
  await page.setViewportSize({ width: 320, height: 568 })
  await expect(page.getByRole('button', { name: '思考强度' })).toBeVisible()
  const narrow = await measure()
  assertSameRow([narrow.model, narrow.effort, narrow.approval, narrow.send])
  expect(narrow.toolbarHeight).toBeLessThanOrEqual(60)
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(320)
})

test('输入区：聚焦是柔和光晕，没有高饱和硬描边', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  await login(page)
  await newChat(page, `composer-focus-${Date.now().toString(36)}`)

  const card = page.getByTestId('composer-card')
  const composer = page.locator('#composer')
  await composer.focus()

  // 柔光是过渡出来的，等 box-shadow 过渡结束再断言，别读中间帧。
  await expect
    .poll(async () => card.evaluate((element) => getComputedStyle(element).boxShadow))
    .toContain('rgb(238, 244, 255)')

  const styles = await card.evaluate((element) => {
    const style = getComputedStyle(element)
    return {
      borderColor: style.borderTopColor,
      boxShadow: style.boxShadow,
    }
  })
  // 聚焦时边框不再整圈换成纯 accent；只保留 accent-soft 的柔光。
  expect(styles.borderColor).not.toBe('rgb(56, 102, 208)')
  expect(styles.boxShadow).toContain('rgb(238, 244, 255)')
  // textarea 自身不再叠一层 2px 的硬 outline（全局 :focus-visible !important 被输入区覆盖）。
  const outlineStyle = await composer.evaluate(
    (element) => getComputedStyle(element).outlineStyle,
  )
  expect(outlineStyle).toBe('none')
})

test('输入区：流式生成时发送按钮换成停止按钮', async ({ page }) => {
  await login(page)
  await newChat(page, `composer-stop-${Date.now().toString(36)}`)

  await send(page, 'slowbackground')
  const stop = page.getByRole('button', { name: '停止' })
  await expect(stop).toBeVisible({ timeout: 15_000 })
  await expect(page.getByRole('button', { name: '发送' })).toHaveCount(0)

  await expect(page.getByText('E2E_BG_OK').last()).toBeVisible({ timeout: 20_000 })
  await expect(stop).toHaveCount(0)
  await expect(page.getByRole('button', { name: '发送' })).toBeVisible()
})
