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
