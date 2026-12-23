import { expect, test } from '@playwright/test'

import { login } from './helpers'

/** 桌面用分区按钮，窄屏用「设置分区」下拉（两者不同时存在）。 */
async function selectSettingsTab(
  page: import('@playwright/test').Page,
  key: string,
  label: string,
) {
  const select = page.getByRole('combobox', { name: '设置分区' })
  if (await select.isVisible().catch(() => false)) {
    await select.selectOption(key)
  } else {
    await page.getByRole('button', { name: label, exact: true }).click()
  }
}

/** 设置页滚动容器的可滚距离、视口内可见区域与内容底部是否可达。 */
async function measureSettingsScroll(page: import('@playwright/test').Page) {
  return page.evaluate(() => {
    const scroller = document.querySelector<HTMLElement>('[data-settings-scroll]')
    if (!scroller) return null
    const box = scroller.getBoundingClientRect()
    const reachable = scroller.scrollHeight - scroller.clientHeight
    // 滚到底后，最后一行必须落在滚动区的可视范围内
    scroller.scrollTop = scroller.scrollHeight
    const inner = scroller.firstElementChild as HTMLElement | null
    const lastBox = inner?.lastElementChild?.getBoundingClientRect()
    return {
      client: scroller.clientHeight,
      scroll: scroller.scrollHeight,
      reachable,
      scrolled: Math.round(scroller.scrollTop),
      viewportHeight: window.innerHeight,
      bottom: Math.round(box.bottom),
      // >0 表示滚到底仍有内容被挡在下方（低一截）
      unreachable: lastBox ? Math.round(lastBox.bottom - box.bottom) : 0,
    }
  })
}

/**
 * iOS 上的设置页曾经「垂直滚不动」：右内容列缺 min-h-0，被内容撑高，
 * 内部 overflow-y-auto 的可滚距离变成 0，壳子的 overflow-hidden 再把
 * 溢出部分裁掉 —— 表现为「一部分信息显示不全」。
 */
for (const viewport of [
  { name: 'iPhone 15', width: 393, height: 852 },
  { name: '320px', width: 320, height: 568 },
  { name: '桌面 1440', width: 1440, height: 900 },
]) {
  test(`${viewport.name}：设置页可以纵向滚到内容末尾`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height })
    await login(page)
    await page.getByRole('complementary').getByRole('button', { name: '设置', exact: true }).click()

    // 内容最长的两个 tab：沙箱与 agent、Web 搜索
    for (const tab of [
      { key: 'sandbox', label: '沙箱与 agent' },
      { key: 'search', label: 'Web 搜索' },
    ]) {
      await selectSettingsTab(page, tab.key, tab.label)
      const metrics = await measureSettingsScroll(page)
      expect(metrics).not.toBeNull()
      if (!metrics) return

      // 滚动区高度不能超过视口（否则整页被撑高、内部没有可滚距离）
      expect(metrics.client).toBeLessThanOrEqual(metrics.viewportHeight)
      expect(metrics.bottom).toBeLessThanOrEqual(metrics.viewportHeight + 1)
      // 有内容超出时必须真的能滚（可滚距离 = 内容高 - 可视高）
      expect(metrics.scroll).toBeGreaterThanOrEqual(metrics.client)
      expect(metrics.scrolled).toBe(metrics.reachable)
      // 滚到底后最后一行完整可见
      expect(metrics.unreachable).toBeLessThanOrEqual(1)
    }
  })
}

test('iPhone 视口：设置页竖向滚动条不横向溢出', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 })
  await login(page)
  await page.getByRole('complementary').getByRole('button', { name: '设置', exact: true }).click()
  await selectSettingsTab(page, 'sandbox', '沙箱与 agent')
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  )
  expect(overflow).toBeLessThanOrEqual(0)
})
