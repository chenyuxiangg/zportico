import { expect, test } from '@playwright/test'

import { login, send } from './helpers'

/** 元素完整落在视口里（含 1px 取整容差）。 */
async function assertInsideViewport(
  page: import('@playwright/test').Page,
  selector: string,
  viewport: { width: number; height: number },
) {
  const box = await page.locator(selector).first().boundingBox()
  expect(box).not.toBeNull()
  if (!box) return
  expect(box.x).toBeGreaterThanOrEqual(-1)
  expect(box.x + box.width).toBeLessThanOrEqual(viewport.width + 1)
  expect(box.y).toBeGreaterThanOrEqual(-1)
  expect(box.y + box.height).toBeLessThanOrEqual(viewport.height + 1)
}

/**
 * 长提问（1200+ 字符、300 字符无空格串、多行、长选项）在手机视口下：
 * 不横向溢出，抽屉 + 输入条完整可见，问题可展开/收起，回答按钮可点。
 */
for (const viewport of [
  { name: 'iPhone 13 mini', width: 375, height: 560 },
  // 320 是最窄的现实宽度：长选项与无空格长串最容易在这里横向溢位
  { name: '320px', width: 320, height: 568 },
]) {
  test(`${viewport.name}：长提问可折叠、不撑出视口，回答按钮可点`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height })
    await login(page)
    const created = await page.request.post('/api/v1/sessions', { data: {} })
    expect(created.ok()).toBeTruthy()
    const session = (await created.json()) as { id: string }
    await page.goto(`/?session=${session.id}`)
    await expect(page.locator('#composer')).toBeEnabled()
    await send(page, 'longquestion')

    const dock = page.getByTestId('mobile-pending-dock')
    await expect(dock).toBeVisible()

    // 页面不许横向滚动（长 URL / 无空格 token 必须折行）
    const scrollWidth = await page.evaluate(() => document.documentElement.scrollWidth)
    expect(scrollWidth).toBeLessThanOrEqual(viewport.width)

    // 抽屉与输入条都要完整落在视口内：不能被长问题顶出屏幕
    await assertInsideViewport(page, '[data-testid="mobile-pending-dock"]', viewport)
    await assertInsideViewport(page, '#composer', viewport)

    // 问题默认折叠，出现「展开」；展开后变「收起」，再点回去
    const expand = dock.getByTestId('question-toggle')
    await expect(expand).toBeVisible()
    await expect(expand).toHaveAttribute('aria-expanded', 'false')
    await expand.click()
    const collapse = dock.getByTestId('question-toggle')
    await expect(collapse).toBeVisible()
    await expect(collapse).toHaveAttribute('aria-expanded', 'true')

    // 展开后问题区内部滚动，但页面整体仍不横向溢出
    const expandedWidth = await page.evaluate(() => document.documentElement.scrollWidth)
    expect(expandedWidth).toBeLessThanOrEqual(viewport.width)
    await collapse.click()
    await expect(collapse).toHaveAttribute('aria-expanded', 'false')

    // 长选项按可用宽度折行，没被最长选项撑宽、也没截断到横向溢出
    const options = dock.getByTestId('question-option')
    await expect(options).toHaveCount(2)
    const optionOverflow = await options.evaluateAll((els) =>
      els.map((el) => ({
        scroll: el.scrollWidth,
        client: el.clientWidth,
        right: el.getBoundingClientRect().right,
      })),
    )
    for (const option of optionOverflow) {
      expect(option.scroll).toBeLessThanOrEqual(option.client + 1)
      expect(option.right).toBeLessThanOrEqual(viewport.width + 1)
    }

    // 自由回答可填、可提交，提交后抽屉消失
    const input = page.getByLabel('回答问题')
    await expect(input).toBeVisible()
    await input.fill('按方案一处理')
    const answer = dock.getByRole('button', { name: '回答', exact: true })
    await expect(answer).toBeVisible()
    await expect(answer).toBeEnabled()
    await answer.click()
    await expect(dock).toHaveCount(0)
  })
}
