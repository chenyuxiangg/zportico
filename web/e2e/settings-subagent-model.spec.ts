import { expect, test } from '@playwright/test'

import { login } from './helpers'

/**
 * 子代理默认模型（`agent.subagent_model`）是设置页可编辑项。
 *
 * E2E 的假服务器只有 `smart` 一个别名，所以这里用 `provider/model` 写法，
 * 既能验证落盘，也能验证保存后 `subagent` 工具会读到的字段。
 */
test('设置 → 沙箱与 agent：子代理模型可编辑并落盘', async ({ page }) => {
  await login(page)
  await page.getByRole('button', { name: '设置', exact: true }).first().click()
  await page.getByRole('button', { name: '沙箱与 agent', exact: true }).click()

  const field = page.getByLabel('子代理模型')
  await expect(field).toBeVisible()
  const original = await field.inputValue()

  const saved = async () =>
    (await (await page.request.get('/api/v1/settings/agent')).json()) as {
      subagent_model: string
    }

  await field.fill('fake/fake-model')
  await page.getByRole('button', { name: '保存 agent 配置' }).click()
  await expect(page.getByRole('status')).toContainText('已写入')
  await expect.poll(async () => (await saved()).subagent_model).toBe('fake/fake-model')

  // 复位，避免影响其它用例（留空 = 跟随 routing.default）。
  await field.fill(original)
  await page.getByRole('button', { name: '保存 agent 配置' }).click()
  await expect.poll(async () => (await saved()).subagent_model).toBe(original)
})
