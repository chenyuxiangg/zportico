import { expect, test } from '@playwright/test'

import { login } from './helpers'

/**
 * 「本轮产出」卡片的后缀白名单是可配置项（`agent.deliverable_extensions`）。
 *
 * E2E 的假服务器在 `portico.yaml` 里把它设成 `.txt / .md / .html`（假模型写的是
 * `demo.txt`），所以这里能读到真实生效值；改完要复位，否则同进程里跑的其他
 * 文件类用例会受影响。
 */
test('设置 → 沙箱与 agent：产出卡片后缀可编辑并落盘', async ({ page }) => {
  await login(page)
  await page.getByRole('button', { name: '设置', exact: true }).first().click()
  await page.getByRole('button', { name: '沙箱与 agent', exact: true }).click()

  const field = page.getByLabel('产出卡片后缀')
  await expect(field).toBeVisible()
  const original = await field.inputValue()
  expect(original.split('\n').map((line) => line.trim())).toEqual(
    expect.arrayContaining(['.txt', '.md', '.html']),
  )

  const saved = async () =>
    (await (await page.request.get('/api/v1/settings/agent')).json()) as {
      deliverable_extensions: string[]
    }

  await field.fill(`${original}\n.svg`)
  await page.getByRole('button', { name: '保存 agent 配置' }).click()
  await expect(page.getByRole('status')).toContainText('已写入')
  await expect
    .poll(async () => (await saved()).deliverable_extensions)
    .toContain('.svg')

  // 通配符不是后缀：界面上直接拦下来，不发请求
  await field.fill('*.md')
  await page.getByRole('button', { name: '保存 agent 配置' }).click()
  await expect(page.getByRole('alert')).toContainText('后缀不能含通配符')

  // 复位，避免影响其它用例
  await field.fill(original)
  await page.getByRole('button', { name: '保存 agent 配置' }).click()
  await expect
    .poll(async () => (await saved()).deliverable_extensions)
    .toEqual(
      original
        .split('\n')
        .map((line) => line.trim())
        .filter(Boolean),
    )
})
