import { expect, test } from '@playwright/test'

import { login } from './helpers'

test('工作令牌：不用 JSON 建一张带 GitHub PAT 的推送令牌', async ({ page }) => {
  await login(page)
  await page.getByRole('button', { name: '设置', exact: true }).first().click()
  await page.getByRole('button', { name: '工作令牌', exact: true }).click()

  // ① 先加一把 GitHub PAT：走弹窗，不再手写 secrets.yaml。
  await page.getByRole('button', { name: '新建令牌' }).click()
  const dialog = page.getByRole('dialog', { name: '编辑工作令牌' })
  await dialog.getByLabel('名称').fill('E2E 推送令牌')
  await dialog.getByLabel('描述').fill('form 建令牌')

  // 模板只预填表单，之后随便改。
  await dialog.getByRole('button', { name: 'GitHub 推送' }).click()

  await dialog.getByRole('button', { name: '添加凭证' }).click()
  const cred = page.getByRole('dialog', { name: '添加凭证' })
  await expect(cred).toBeVisible()
  await cred.getByLabel('凭证名').fill('github_pat_e2e')
  await cred.getByLabel('密钥值').fill('github_pat_e2e_value')
  await cred.getByRole('button', { name: '保存并引用' }).click()
  await expect(cred).toBeHidden()

  // ② 仓库行：remote + 推送 + 凭证下拉，全部点选。
  await dialog.getByRole('button', { name: '添加仓库' }).click()
  await dialog.getByLabel('仓库 remote').last().fill('github.com/acme/widgets')
  await dialog.getByRole('button', { name: '推送', exact: true }).last().click()
  const credentialSelect = dialog.getByLabel('凭证（只存名字）').last()
  await credentialSelect.selectOption('github_pat_e2e')
  await expect(dialog.getByText(/github_pat_e2e/).first()).toBeVisible()

  await dialog.getByLabel('启用').check()
  // 预览侧不应该有阻塞错误（越界/白名单外的项会红字出现在这里）。
  await expect(dialog.getByText(/通过部署上限检查|含高风险工具/)).toBeVisible()
  await expect(dialog.getByText(/不在部署白名单内/)).toHaveCount(0)

  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect(page.getByText('E2E 推送令牌')).toBeVisible()
  await expect(page.getByText(/仓库 1/).first()).toBeVisible()
})

test('工作令牌：越界目录在保存前就被标红并禁用保存', async ({ page }) => {
  await login(page)
  await page.getByRole('button', { name: '设置', exact: true }).first().click()
  await page.getByRole('button', { name: '工作令牌', exact: true }).click()
  await page.getByRole('button', { name: '新建令牌' }).click()

  const dialog = page.getByRole('dialog', { name: '编辑工作令牌' })
  await dialog.getByLabel('名称').fill('E2E 越界')
  await dialog.getByRole('button', { name: '添加目录' }).click()
  await dialog.getByLabel('目录路径').last().fill('/etc')
  // 行内提示与右侧预览都会说这件事，取第一个即可。
  await expect(dialog.getByText(/不在 allowed_roots 内/).first()).toBeVisible()
  await expect(dialog.getByRole('button', { name: '保存', exact: true })).toBeDisabled()
})

test('工作令牌：绑定会话后查看生效权限', async ({ page }) => {
  await login(page)
  await page.getByRole('button', { name: '设置', exact: true }).first().click()
  await page.getByRole('button', { name: '工作令牌', exact: true }).click()
  await page.getByRole('button', { name: '新建令牌' }).click()

  const dialog = page.getByRole('dialog', { name: '编辑工作令牌' })
  // 不点模板、不改工具勾选：走「新建令牌默认全开」的路径。
  await dialog.getByLabel('名称').fill('E2E 默认令牌')
  await dialog.getByLabel('描述').fill('默认全开')
  await dialog.getByLabel('启用').check()
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect(page.getByText('E2E 默认令牌')).toBeVisible()

  await page.getByRole('button', { name: '返回对话' }).click()
  await page.getByRole('button', { name: '新建会话' }).click()
  await page.getByRole('button', { name: '会话授权' }).click()

  const authz = page.getByRole('dialog', { name: '会话授权' })
  await authz.getByRole('checkbox', { name: /E2E 默认令牌/ }).check()
  await authz.getByRole('button', { name: '保存' }).click()
  await expect(authz.getByText('已保存，下一轮工具调用生效')).toBeVisible()
  await expect(authz.getByText(/模式：bound/)).toBeVisible()
  // 默认全开：旧默认里没有的 write 也应该在生效工具里。
  await expect(authz.getByText(/工具：.*\bread\b/)).toBeVisible()
  await expect(authz.getByText(/工具：.*\bwrite\b/)).toBeVisible()
})

/**
 * 手机：令牌卡片上的操作按钮必须真的能点到。
 *
 * 线上反馈「手机端都无法显示编辑等按钮」：五列表格在 390px 宽下把「操作」列
 * 挤到屏幕外，按钮在 DOM 里但那部分不在视口内 —— toBeVisible 抓不到这种，
 * 必须比对元素矩形与视口右边界。桌面走表格、手机走卡片，两套布局只渲染一份，
 * 所以这里顺便钉住「同一个令牌名在页面里只出现一次」。
 */
test('工作令牌：手机上操作按钮在视口内且可点击', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await login(page)
  await page.getByRole('complementary').getByRole('button', { name: '设置', exact: true }).click()
  await page.getByRole('combobox', { name: '设置分区' }).selectOption('tokens')

  await page.getByRole('button', { name: '新建令牌' }).click()
  const dialog = page.getByRole('dialog', { name: '编辑工作令牌' })
  const name = `E2E 手机令牌 ${Date.now()}`
  await dialog.getByLabel('名称').fill(name)
  await dialog.getByLabel('启用').check()
  await dialog.getByRole('button', { name: '保存', exact: true }).click()

  // 只渲染一份：表格与卡片不会同时在 DOM 里（否则 strict mode 与读屏都会撞车）
  await expect(page.getByText(name, { exact: true })).toHaveCount(1)

  // 卡片 = 包含这个令牌名的 li（而不是整个列表）
  const card = page.locator('li').filter({ hasText: name })
  await expect(card).toHaveCount(1)

  for (const label of ['编辑', '复制', '删除']) {
    const button = card.getByRole('button', { name: label, exact: true })
    await expect(button).toBeVisible()
    const box = await button.boundingBox()
    expect(box, `${label} 按钮应有可测的矩形`).not.toBeNull()
    if (!box) continue
    // 整颗按钮都要在视口内：不能露出屏幕右边，也不能被挤到负坐标
    expect(box.x, `${label} 按钮左边越界`).toBeGreaterThanOrEqual(0)
    expect(box.x + box.width, `${label} 按钮右边越界`).toBeLessThanOrEqual(390)
  }

  // 真的能点：点编辑打开的就是这张令牌
  await card.getByRole('button', { name: '编辑', exact: true }).click()
  await expect(dialog.getByLabel('名称')).toHaveValue(name)
  await dialog.getByLabel('名称').fill(`${name} 改`)
  await dialog.getByRole('button', { name: '保存', exact: true }).click()
  await expect(page.getByText(`${name} 改`, { exact: true })).toHaveCount(1)

  // 收尾：别把测试令牌留在共用的 E2E 数据目录里（删除走 window.confirm，要点确定）
  page.once('dialog', (box) => void box.accept())
  await page
    .locator('li')
    .filter({ hasText: `${name} 改` })
    .getByRole('button', { name: '删除', exact: true })
    .click()
  await expect(page.getByText(`${name} 改`, { exact: true })).toHaveCount(0)
})
