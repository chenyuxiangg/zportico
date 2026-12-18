import { expect, test } from '@playwright/test'

import { login } from './helpers'

const SKILL_MD = `---
name: e2e-uploaded
description: 界面传来的技能
---

按这个技能做事。
`

/** 每个用例先清掉上一次跑剩下的痕迹：E2E 服务的数据目录在多次运行间是复用的。 */
async function cleanup(request: import('@playwright/test').APIRequestContext): Promise<void> {
  await request.delete('/api/v1/skills/e2e-uploaded')
  await request.delete('/api/v1/settings/mcp/e2e-mcp')
}

test('设置 → 技能：上传 SKILL.md 后出现在列表里，删除后消失', async ({ page }) => {
  await login(page)
  await cleanup(page.request)
  await page.getByRole('button', { name: '设置' }).first().click()
  await page.getByRole('button', { name: '技能', exact: true }).click()

  // 走真实的上传接口（裸流 + X-Portico-Filename），不经过 multipart
  await page
    .locator('[data-testid=skill-upload-input]')
    .setInputFiles({ name: 'SKILL.md', mimeType: 'text/markdown', buffer: Buffer.from(SKILL_MD) })

  await expect(page.getByRole('status')).toContainText('已安装 e2e-uploaded')
  await expect(page.getByText('e2e-uploaded').first()).toBeVisible()

  // 落盘校验：接口回读，来源是 user（= 上传目录）
  const listing = (await (await page.request.get('/api/v1/skills')).json()) as {
    items: { name: string; source: string; removable: boolean }[]
  }
  const uploaded = listing.items.find((item) => item.name === 'e2e-uploaded')
  expect(uploaded?.source).toBe('user')
  expect(uploaded?.removable).toBe(true)

  // 只有上传的技能才有删除按钮；按可访问名点它，列表里就没了
  await page.getByRole('button', { name: '删除技能 e2e-uploaded' }).click()
  await expect(page.getByRole('status')).toContainText('已删除')
  await expect
    .poll(async () => {
      const again = (await (await page.request.get('/api/v1/skills')).json()) as {
        items: { name: string }[]
      }
      return again.items.some((item) => item.name === 'e2e-uploaded')
    })
    .toBe(false)
})

test('设置 → 技能：覆盖同名技能需要勾选覆盖', async ({ page }) => {
  await login(page)
  await cleanup(page.request)
  await page.getByRole('button', { name: '设置' }).first().click()
  await page.getByRole('button', { name: '技能', exact: true }).click()

  const input = page.locator('[data-testid=skill-upload-input]')
  await input.setInputFiles({ name: 'SKILL.md', mimeType: 'text/markdown', buffer: Buffer.from(SKILL_MD) })
  await expect(page.getByRole('status')).toContainText('已安装 e2e-uploaded')

  // 同名再传一次：默认拒绝，并提示勾选「覆盖同名」
  await input.setInputFiles({ name: 'SKILL.md', mimeType: 'text/markdown', buffer: Buffer.from(SKILL_MD) })
  await expect(page.getByRole('alert')).toContainText('已存在同名技能')

  await page.getByRole('checkbox', { name: '覆盖同名' }).check()
  await input.setInputFiles({ name: 'SKILL.md', mimeType: 'text/markdown', buffer: Buffer.from(SKILL_MD) })
  await expect(page.getByRole('status')).toContainText('覆盖了 e2e-uploaded')

  await page.getByRole('button', { name: '删除技能 e2e-uploaded' }).click()
  await expect(page.getByRole('status')).toContainText('已删除')
})

test('设置 → MCP：新增 stdio server、落盘、删除', async ({ page }) => {
  await login(page)
  await cleanup(page.request)
  await page.getByRole('button', { name: '设置' }).first().click()
  await page.getByRole('button', { name: 'MCP', exact: true }).click()

  await expect(page.getByText('mcp_servers.json').first()).toBeVisible()
  await page.getByRole('button', { name: '新增 server' }).click()

  await page.getByLabel('server 名（工具前缀，小写/-/_）').fill('e2e-mcp')
  await page.getByLabel('启动命令（stdio，只支持 command）').fill('npx')
  await page.getByLabel('参数（每行一个）').fill('-y\n@modelcontextprotocol/server-everything')
  await page.getByLabel('环境变量（KEY=value，每行一个；已保存的值显示为 ***）').fill('TOKEN=abc')
  await page.getByRole('button', { name: '保存并重载 mcp.runtime' }).click()
  await expect(page.getByRole('status')).toContainText('e2e-mcp 已保存')

  // 落库校验：接口回读拿到刚写的 command/args，密钥只回显占位符
  const state = (await (await page.request.get('/api/v1/settings/mcp')).json()) as {
    items: { name: string; command: string; args: string[]; env: Record<string, string> }[]
  }
  const server = state.items.find((item) => item.name === 'e2e-mcp')
  expect(server?.command).toBe('npx')
  expect(server?.args).toEqual(['-y', '@modelcontextprotocol/server-everything'])
  expect(server?.env).toEqual({ TOKEN: '***' })

  await page.getByRole('button', { name: '删除 MCP server e2e-mcp' }).click()
  await expect(page.getByRole('status')).toContainText('e2e-mcp 已删除')
  await expect
    .poll(async () => {
      const again = (await (await page.request.get('/api/v1/settings/mcp')).json()) as {
        items: { name: string }[]
      }
      return again.items.some((item) => item.name === 'e2e-mcp')
    })
    .toBe(false)
})
