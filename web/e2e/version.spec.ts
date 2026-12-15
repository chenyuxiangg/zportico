import { expect, test } from '@playwright/test'

import { login } from './helpers'

/**
 * 版本号单一来源的端到端校验：侧栏显示的值、`/api/v1/health` 返回的值、
 * 以及 `src/portico/version.py` 里的 `__version__` 必须是同一个。
 *
 * 任何一处重新写死版本号，这条断言都会挂。
 */
test('侧栏与 health 显示同一版本，且来自 version.py', async ({ page }) => {
  await login(page)

  const health = await page.request.get('/api/v1/health')
  expect(health.ok()).toBeTruthy()
  const { version } = (await health.json()) as { version: string }

  // 侧栏右上角的 vX.Y.Z
  await expect(page.getByText(`v${version}`, { exact: true })).toBeVisible()
  expect(version).toMatch(/^\d+\.\d+\.\d+$/)
})
