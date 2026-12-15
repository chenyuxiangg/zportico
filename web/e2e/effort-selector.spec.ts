import { expect, test, type Page } from '@playwright/test'

import { login, newChat, send } from './helpers'

/** 打开模型菜单并选中一个型号。 */
async function pickModel(page: Page, model: string): Promise<void> {
  await page.getByRole('button', { name: '选择模型' }).click()
  const menu = page.getByRole('listbox', { name: '选择模型' })
  await menu.getByRole('option').filter({ hasText: model }).first().click()
}

/** 打开思考强度菜单，返回这一档列表里的文案。 */
async function openEffortMenu(page: Page): Promise<string[]> {
  await page.getByRole('button', { name: '思考强度' }).click()
  const menu = page.getByRole('listbox', { name: '思考强度' })
  await expect(menu).toBeVisible()
  const options = menu.getByRole('option')
  await expect(options.first()).toBeVisible()
  const labels: string[] = []
  for (const option of await options.all()) {
    // 只取档位文案（第一段），后面的「厂商默认 …」是提示。
    labels.push((await option.locator('span').first().innerText()).trim())
  }
  return labels
}

test('思考强度：只列当前型号支持的档位，选中的档位随请求发出去', async ({ page }) => {
  await login(page)
  await newChat(page)

  // M3：可关思考、但没有档位（MiniMax 官方矩阵：M3 无深度调节）。
  await pickModel(page, 'MiniMax-M3')
  const m3Labels = await openEffortMenu(page)
  expect(m3Labels).toEqual(['默认', '关闭思考'])
  await page.keyboard.press('Escape')

  // M4：强制思考，五档，没有「关闭思考」。
  await pickModel(page, 'MiniMax-M4')
  const m4Labels = await openEffortMenu(page)
  expect(m4Labels).toEqual(['默认', '低', '中', '高', '很高', '最高'])

  // 选一档：按钮上的文案跟着变。
  await page
    .getByRole('listbox', { name: '思考强度' })
    .getByRole('option')
    .filter({ hasText: /^高$/ })
    .click()
  await expect(page.getByRole('button', { name: '思考强度' })).toContainText('高')

  // 发一条消息：档位要真的进到请求体里（网关会按型号校验后翻译给厂商）。
  const requestPromise = page.waitForRequest(
    (request) => request.url().includes('/api/v1/chat/stream') && request.method() === 'POST',
  )
  await send(page, '你好')
  const request = await requestPromise
  const body = request.postDataJSON() as { params?: { reasoning_effort?: string } }
  expect(body.params?.reasoning_effort).toBe('high')
})

test('思考强度：没选档位时不带参数，让厂商用默认档', async ({ page }) => {
  await login(page)
  await newChat(page)
  await pickModel(page, 'MiniMax-M4')

  const requestPromise = page.waitForRequest(
    (request) => request.url().includes('/api/v1/chat/stream') && request.method() === 'POST',
  )
  await send(page, '你好')
  const request = await requestPromise
  const body = request.postDataJSON() as { params?: Record<string, unknown> }
  expect(body.params?.reasoning_effort).toBeUndefined()
})
