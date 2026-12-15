import { expect, test } from '@playwright/test'

import { login, send } from './helpers'

/** 页面与消息区都不许出现横向滚动：scrollWidth 必须等于 clientWidth。 */
async function expectNoHorizontalScroll(page: import('@playwright/test').Page) {
  const widths = await page.evaluate(() => {
    const root = document.documentElement
    const chat = document.querySelector('[data-chat-scroll]')
    const measure = (el: Element | null) =>
      el ? { scroll: el.scrollWidth, client: el.clientWidth } : null
    return { root: measure(root), chat: measure(chat) }
  })
  expect(widths.root).not.toBeNull()
  if (widths.root) expect(widths.root.scroll).toBeLessThanOrEqual(widths.root.client)
  expect(widths.chat).not.toBeNull()
  if (widths.chat) expect(widths.chat.scroll).toBeLessThanOrEqual(widths.chat.client)
}

/**
 * 长 token / 长 URL / 长代码行 / 宽表格 / 长行内代码都必须折行，
 * 不许把消息区顶出横向滚动条（iOS Safari 上最明显的排版缺陷）。
 */
for (const viewport of [
  { name: 'iPhone 15', width: 393, height: 852 },
  // 320 是最窄的现实宽度（SE 一代 / 分屏），折行最容易在这里露馅
  { name: '320px', width: 320, height: 568 },
  // 桌面也不能有横向滚动条（同一份折行规则，避免只在手机成立）
  { name: '桌面 1440', width: 1440, height: 900 },
]) {
  test(`${viewport.name}：宽内容折行，不出现水平滚动条`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height })
    await login(page)
    const created = await page.request.post('/api/v1/sessions', { data: {} })
    expect(created.ok()).toBeTruthy()
    const session = (await created.json()) as { id: string }
    await page.goto(`/?session=${session.id}`)
    await expect(page.locator('#composer')).toBeEnabled()
    await send(page, 'widecontent')
    await expect(page.getByText('E2E_WIDE_OK').last()).toBeVisible()

    await expectNoHorizontalScroll(page)

    // 长代码块自己也不横向滚动（改成折行）
    const preOverflow = await page.evaluate(() => {
      const pres = [...document.querySelectorAll('[data-chat-scroll] pre')]
      return pres.map((pre) => pre.scrollWidth - pre.clientWidth)
    })
    expect(preOverflow.length).toBeGreaterThan(0)
    for (const overflow of preOverflow) expect(overflow).toBeLessThanOrEqual(1)

    // 表格不能超出消息容器的右边缘
    const tableOverflow = await page.evaluate(() => {
      const chat = document.querySelector('[data-chat-scroll]')
      if (!chat) return null
      const right = chat.getBoundingClientRect().right
      const tables = [...chat.querySelectorAll('table')]
      return tables.map((table) => table.getBoundingClientRect().right - right)
    })
    expect(tableOverflow).not.toBeNull()
    expect((tableOverflow ?? []).length).toBeGreaterThan(0)
    for (const overflow of tableOverflow ?? []) expect(overflow).toBeLessThanOrEqual(1)
  })
}
