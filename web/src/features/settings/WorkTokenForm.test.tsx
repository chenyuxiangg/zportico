/**
 * 表单体在 node 环境下的渲染冒烟测试。
 *
 * e2e 需要浏览器，CI 里不一定有；这里用 `renderToStaticMarkup` 至少保证
 * 六段式表单能在给定表单/选项下完整渲染，且关键文案与可点选项按预期出现。
 */
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import type { WorkTokenOptions } from '../../api/types'
import { WorkTokenFormBody } from './WorkTokenForm'
import { emptyForm, type WorkTokenForm } from './workTokenDraft'

const OPTIONS: WorkTokenOptions = {
  grantable_roots: ['/home/me/projects'],
  grantable_secrets: ['github_pat_*', 'tavily_api_key'],
  allowed_repo_hosts: ['github.com'],
  high_risk_tools: ['bash'],
  mode: 'bound',
  tools: ['read', 'write', 'edit', 'glob', 'grep', 'bash', 'git_commit', 'git_push'],
  credentials: [
    {
      name: 'github_pat_acme',
      pattern: 'github_pat_*',
      platform: 'github',
      kind: 'pat',
      configured: true,
      registered: true,
      label: '',
      last_verified_at: null,
      last_verify_ok: null,
      last_verify_detail: '',
    },
    {
      name: 'tavily_api_key',
      pattern: 'tavily_api_key',
      platform: 'generic',
      kind: 'api_key',
      configured: false,
      registered: false,
      label: '',
      last_verified_at: null,
      last_verify_ok: null,
      last_verify_detail: '',
    },
  ],
  roots: [{ path: '/home/me/projects', writable: true, label: 'projects' }],
}

const render = (form: WorkTokenForm, options: WorkTokenOptions | null = OPTIONS): string =>
  renderToStaticMarkup(
    <WorkTokenFormBody
      form={form}
      options={options}
      onChange={() => undefined}
      onRequestCredential={() => undefined}
    />,
  )

describe('WorkTokenFormBody', () => {
  it('渲染六段式表单，不再出现 grants JSON 输入框', () => {
    const html = render({ ...emptyForm(), name: '本地开发' })
    for (const title of ['① 基本信息', '② 代码托管与凭证', '③ 允许的工具', '④ 可访问目录', '⑤ 仓库与分支', '⑥ 网络']) {
      expect(html).toContain(title)
    }
    // JSON 只藏在「高级」里的只读镜像；没有可编辑的 textarea。
    expect(html).not.toContain('<textarea')
  })

  it('凭证按已配置状态标记，且只在白名单内列出', () => {
    const html = render(emptyForm())
    expect(html).toContain('github_pat_acme')
    expect(html).toContain('tavily_api_key')
    expect(html).toContain('未填值')
  })

  it('高风险工具组带警示，ask_user 标为常开', () => {
    const html = render(emptyForm())
    expect(html).toContain('高风险')
    expect(html).toContain('ask_user')
    expect(html).toContain('始终可用')
  })

  it('网络选白名单时才出现 host 输入', () => {
    expect(render({ ...emptyForm(), networkMode: 'none' })).not.toContain('host 白名单')
    expect(render({ ...emptyForm(), networkMode: 'allowlist' })).toContain('host 白名单')
    expect(render({ ...emptyForm(), networkMode: 'any' })).toContain('放弃出网收口')
  })

  it('允许推送但没选凭证时行内警告', () => {
    const html = render({
      ...emptyForm(),
      repos: [
        { remote: 'github.com/acme/x', actions: ['read', 'push'], branches: [], credentialSecret: '' },
      ],
    })
    expect(html).toContain('允许推送但没选凭证')
  })

  it('options 为空也能渲染（后端没起来时的兜底）', () => {
    const html = render(emptyForm(), null)
    expect(html).toContain('① 基本信息')
    // 没有部署信息时不崩，而是把「让运维配白名单」讲清楚。
    expect(html).toContain('authz.grantable_secrets')
    expect(html).toContain('⑤ 仓库与分支')
  })
})
