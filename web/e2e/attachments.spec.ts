import { expect, test } from '@playwright/test'

import { login, newChat } from './helpers'

/** 1x1 PNG：够走完「上传 → 引用 → data URL → 气泡缩略图」整条链路。 */
const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AAAwAB/AH3w1nJAAAAAElFTkSuQmCC',
  'base64',
)

test('附件：选图 → 上传 → 发出去 → 气泡里能看到缩略图，刷新后还在', async ({ page }) => {
  await login(page)
  const session = await newChat(page, `attach-${Date.now().toString(36)}`)

  await page.locator('[data-testid="composer-file-input"]').setInputFiles({
    name: 'shot.png',
    mimeType: 'image/png',
    buffer: PNG,
  })
  // 待发列表里出现文件名（还没上传）
  await expect(page.getByText('shot.png')).toBeVisible()

  const composer = page.locator('#composer')
  await composer.fill('看看这张图')
  await composer.press('Enter')

  await expect(page.getByText('E2E_OK').last()).toBeVisible({ timeout: 25_000 })

  // 用户气泡里的缩略图指向网关的附件地址
  const thumb = page.locator('img[alt="shot.png"]').first()
  await expect(thumb).toBeVisible()
  await expect(thumb).toHaveAttribute('src', new RegExp(`/sessions/${session.id}/attachments/`))

  // 服务端确实落了一条附件（元数据 + 大小）
  const listing = await (await page.request.get(`/api/v1/sessions/${session.id}/attachments`)).json()
  expect(listing.items).toHaveLength(1)
  expect(listing.items[0]).toMatchObject({ filename: 'shot.png', kind: 'image', size: PNG.length })

  // 刷新后仍从历史里的引用渲染出来
  await page.reload()
  await expect(page.locator('img[alt="shot.png"]').first()).toBeVisible()
})

test('附件：拖进来 / 移除，正文为空时发送按钮不动作', async ({ page }) => {
  await login(page)
  await newChat(page, `attach-del-${Date.now().toString(36)}`)

  await page.locator('[data-testid="composer-file-input"]').setInputFiles({
    name: 'notes.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('hello attachment'),
  })
  await expect(page.getByText('notes.txt')).toBeVisible()

  // 移除后再发空消息：什么都不该发生（没有消息也没有报错）
  await page.getByRole('button', { name: '移除 notes.txt' }).click()
  await expect(page.getByText('notes.txt')).toHaveCount(0)
  await page.locator('#composer').press('Enter')
  await expect(page.getByText('E2E_OK')).toHaveCount(0)
})

test('附件：一次选很多文件时折成一行，输入框仍可用', async ({ page }) => {
  await login(page)
  await newChat(page, `attach-many-${Date.now().toString(36)}`)

  const many = Array.from({ length: 8 }, (_, index) => ({
    name: `shot-${index}.png`,
    mimeType: 'image/png',
    buffer: PNG,
  }))
  await page.locator('[data-testid="composer-file-input"]').setInputFiles(many)

  // 折成一行摘要：不再把 8 个胶囊逐个铺开
  await expect(page.getByText('等 8 个文件')).toBeVisible()
  await expect(page.locator('ul[aria-label="待发送的附件"]')).toHaveCount(0)

  // 输入框还在可视区内，并且能继续打字（核心诉求）
  const composer = page.locator('#composer')
  await expect(composer).toBeVisible()
  await composer.click()
  await composer.type('还能输入')
  await expect(composer).toHaveValue('还能输入')
  const box = await composer.boundingBox()
  const viewport = page.viewportSize()
  expect(box).not.toBeNull()
  expect(viewport).not.toBeNull()
  if (box && viewport) {
    expect(box.y).toBeGreaterThanOrEqual(0)
    expect(box.y + box.height).toBeLessThanOrEqual(viewport.height)
  }

  // 展开：列表出现且自身限高滚动，仍然不把输入框顶出可视区
  await page.getByRole('button', { name: /展开附件|等 8 个文件/ }).first().click()
  const list = page.locator('ul[aria-label="待发送的附件"]')
  await expect(list).toBeVisible()
  const listBox = await list.boundingBox()
  expect(listBox).not.toBeNull()
  if (listBox) expect(listBox.height).toBeLessThanOrEqual(96) // max-h-[5.5rem] = 88px
  const expandedBox = await composer.boundingBox()
  if (expandedBox && viewport) {
    expect(expandedBox.y + expandedBox.height).toBeLessThanOrEqual(viewport.height)
  }

  // 清空后回到无附件状态
  await page.getByRole('button', { name: '清空 8 个附件' }).click()
  await expect(page.getByText('等 8 个文件')).toHaveCount(0)
  await expect(composer).toHaveValue('还能输入')
})

for (const viewport of [
  { name: 'iPhone 15', width: 393, height: 852 },
  { name: '320px', width: 320, height: 568 },
]) {
  test(`附件：${viewport.name} 一次选 8 个文件也不横向溢出、输入框可见`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height })
    await login(page)
    await newChat(page, `attach-${viewport.width}-${Date.now().toString(36)}`)

    await page.locator('[data-testid="composer-file-input"]').setInputFiles(
      Array.from({ length: 8 }, (_, index) => ({
        name: `很长的文件名-${index}-用来试探折行表现.png`,
        mimeType: 'image/png',
        buffer: PNG,
      })),
    )

    // 摘要行截断而不是把容器顶宽（截断有 title 还原路径）
    const summaryRow = page.getByText('等 8 个文件')
    await expect(summaryRow).toBeVisible()
    await expect(summaryRow).toHaveAttribute('title', /等 8 个文件/)

    const widths = await page.evaluate(() => {
      const root = document.documentElement
      const chat = document.querySelector('[data-chat-scroll]')
      const list = document.querySelector('ul[aria-label="待发送的附件"]')
      return {
        root: { scroll: root.scrollWidth, client: root.clientWidth },
        chat: chat ? { scroll: chat.scrollWidth, client: chat.clientWidth } : null,
        list: list ? { scroll: list.scrollWidth, client: list.clientWidth } : null,
      }
    })
    expect(widths.root.scroll).toBeLessThanOrEqual(widths.root.client)
    if (widths.chat) expect(widths.chat.scroll).toBeLessThanOrEqual(widths.chat.client)

    const composer = page.locator('#composer')
    await expect(composer).toBeVisible()
    const box = await composer.boundingBox()
    expect(box).not.toBeNull()
    if (box) expect(box.y + box.height).toBeLessThanOrEqual(viewport.height)
  })
}
