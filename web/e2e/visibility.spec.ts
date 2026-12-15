import { expect, test } from '@playwright/test'

import { login, newChat, send } from './helpers'

/**
 * 页面挂起（iOS 切后台/锁屏）时：
 * - 本地连接被掐断不应变成「连接中断，请重新生成」红条；
 * - 回前台时服务端还在跑，就按这一轮起点重放同步流，最终正文自己长出来。
 */
test('切后台不报连接中断，回前台自动接上后台生成', async ({ page }) => {
  await login(page)
  await newChat(page, `visibility-${Date.now().toString(36)}`)

  await send(page, 'slowbackground')
  await expect(page.getByText('后台继续生成').first()).toBeVisible()

  // 模拟 iOS 挂起：visibilityState=hidden，前端会 abort 本地 fetch，不报错。
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => 'hidden',
    })
    document.dispatchEvent(new Event('visibilitychange'))
  })

  // 服务端仍在 sleep 的后台轮里：此时回前台，走「按轮重放同步流」分支。
  await page.waitForTimeout(800)
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => 'visible',
    })
    document.dispatchEvent(new Event('visibilitychange'))
  })

  await expect(page.getByText('E2E_BG_OK').last()).toBeVisible({ timeout: 20_000 })
  await expect(page.getByText('连接中断，请重新生成。')).toHaveCount(0)
})
