import { expect, test } from '@playwright/test'

import { login, newChat } from './helpers'

/** 取元素当前渲染宽度（取整，避免亚像素抖动）。 */
async function widthOf(page: import('@playwright/test').Page, testId: string): Promise<number> {
  const box = await page.getByTestId(testId).boundingBox()
  return Math.round(box?.width ?? 0)
}

async function drag(
  page: import('@playwright/test').Page,
  handleName: string,
  deltaX: number,
): Promise<void> {
  const handle = page.getByRole('separator', { name: handleName })
  const box = await handle.boundingBox()
  expect(box).not.toBeNull()
  const x = (box?.x ?? 0) + (box?.width ?? 0) / 2
  const y = (box?.y ?? 0) + (box?.height ?? 0) / 2
  await page.mouse.move(x, y)
  await page.mouse.down()
  await page.mouse.move(x + deltaX, y, { steps: 8 })
  await page.mouse.up()
}

test('左右侧栏可拖拽调宽，刷新后恢复，双击复位', async ({ page }) => {
  await login(page)
  await newChat(page)

  const sidebarBefore = await widthOf(page, 'session-sidebar')
  await drag(page, '调整会话栏宽度', 80)
  const sidebarAfter = await widthOf(page, 'session-sidebar')
  expect(sidebarAfter).toBeGreaterThan(sidebarBefore + 50)

  const panelBefore = await widthOf(page, 'right-panel')
  await drag(page, '调整文件栏宽度', -60)
  const panelAfter = await widthOf(page, 'right-panel')
  expect(panelAfter).toBeGreaterThan(panelBefore + 30)

  // 刷新后宽度从 localStorage 恢复
  await page.reload()
  expect(await widthOf(page, 'session-sidebar')).toBe(sidebarAfter)
  expect(await widthOf(page, 'right-panel')).toBe(panelAfter)

  // 双击拖拽条回到默认宽度
  await page.getByRole('separator', { name: '调整会话栏宽度' }).dblclick()
  await expect.poll(() => widthOf(page, 'session-sidebar')).toBe(236)
})
