import { describe, expect, it } from 'vitest'

import type { WorkTokenOptions } from '../../api/types'
import {
  ALWAYS_ALLOWED_TOOLS,
  FALLBACK_TOOL_GROUPS,
  defaultToolsAllow,
  emptyForm,
  credentialAllowed,
  formToGrants,
  grantsToForm,
  groupTools,
  fromLocalInput,
  isUntouchedDefault,
  normalizeRemote,
  remoteHost,
  hasBlockingIssue,
  secretAllowed,
  splitTokens,
  summarizeForm,
  syncDefaultTools,
  toLocalInput,
  validateForm,
  type WorkTokenForm,
} from './workTokenDraft'

const OPTIONS: WorkTokenOptions = {
  grantable_roots: ['/home/me/projects'],
  grantable_secrets: ['github_pat_acme', 'tavily_api_key'],
  allowed_repo_hosts: ['github.com'],
  high_risk_tools: ['bash', 'job_start'],
  mode: 'bound',
  tools: ['read', 'write', 'edit', 'glob', 'grep', 'bash', 'git_commit', 'git_push', 'web_search'],
  credentials: [
    {
      name: 'github_pat_acme',
      pattern: 'github_pat_acme',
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

const form = (patch: Partial<WorkTokenForm> = {}): WorkTokenForm => ({
  ...emptyForm(),
  name: '本地开发',
  ...patch,
})

describe('grantsToForm', () => {
  it('读回完整 grants', () => {
    const out = grantsToForm({
      version: 1,
      tools: { allow: ['read', 'write'], deny: ['git_push'] },
      fs: [{ root: '$workspace', mode: 'rw' }],
      repos: [
        {
          remote: 'github.com/acme/widgets',
          actions: ['read', 'push'],
          branches: ['feat/*'],
          credential_secret: 'github_pat_acme',
        },
      ],
      network: { mode: 'allowlist', hosts: ['api.github.com'] },
      secrets: ['tavily_api_key'],
      skills: ['ade-ui'],
      limits: { max_bash_seconds: 60 },
    })
    expect(out.toolsAllow).toEqual(['read', 'write'])
    expect(out.toolsDeny).toEqual(['git_push'])
    expect(out.fs).toEqual([{ root: '$workspace', mode: 'rw' }])
    expect(out.repos).toEqual([
      {
        remote: 'github.com/acme/widgets',
        actions: ['read', 'push'],
        branches: ['feat/*'],
        credentialSecret: 'github_pat_acme',
      },
    ])
    expect(out.networkMode).toBe('allowlist')
    expect(out.networkHosts).toEqual(['api.github.com'])
    expect(out.secrets).toEqual(['tavily_api_key'])
    expect(out.skills).toEqual(['ade-ui'])
    // 本界面不编辑的字段要原样保留，别在保存时丢掉。
    expect(out.extra).toEqual({ limits: { max_bash_seconds: 60 } })
  })

  it('坏数据降级成空值而不抛错', () => {
    const out = grantsToForm({
      tools: 'oops',
      fs: [null, { root: 42 }],
      repos: [{ actions: ['delete'], remote: 1 }],
      network: { mode: 'surprise' },
      secrets: [1, 'ok'],
    } as unknown as Record<string, unknown>)
    expect(out.toolsAllow).toEqual([])
    // 坏行留成空行，让用户自己删，而不是悄悄少一行对不上账。
    expect(out.fs).toEqual([
      { root: '', mode: 'ro' },
      { root: '', mode: 'ro' },
    ])
    expect(out.repos).toEqual([
      { remote: '', actions: ['read'], branches: [], credentialSecret: '' },
    ])
    expect(out.networkMode).toBe('none')
    expect(out.secrets).toEqual(['ok'])
  })

  it('空 grants 读成空白表单（默认值只给新令牌用）', () => {
    const out = grantsToForm(null)
    expect(out.toolsAllow).toEqual([])
    expect(out.fs).toEqual([])
    expect(out.repos).toEqual([])
    expect(out.extra).toEqual({})
    // 新令牌工具默认全开（ask_user 常开、不写进 allow）。
    expect(emptyForm().toolsAllow).toEqual(defaultToolsAllow(null))
    expect(emptyForm().toolsAllow).toContain('read')
    expect(emptyForm().toolsAllow).toContain('bash')
    expect(emptyForm().toolsAllow).not.toContain('ask_user')
    // 新令牌才有 $workspace 的预填。
    expect(emptyForm().fs).toEqual([{ root: '$workspace', mode: 'ro' }])
  })
})

describe('defaultToolsAllow', () => {
  it('没有 options 时用兜底分组并集，排除常开工具且去重', () => {
    const tools = defaultToolsAllow(null)
    expect(tools).toEqual([
      'read',
      'write',
      'edit',
      'glob',
      'grep',
      'bash',
      'job_start',
      'job_list',
      'job_output',
      'job_kill',
      'git_commit',
      'git_sync',
      'git_push',
      'git_merge',
      'git_push_main',
      'git_tag',
      'web_search',
      'web_fetch',
    ])
    expect(new Set(tools).size).toBe(tools.length)
    for (const always of ALWAYS_ALLOWED_TOOLS) expect(tools).not.toContain(always)
    expect(tools).toContain('bash')
  })

  it('options 给了工具表就以它为准，未知工具也算，常开工具排除', () => {
    const tools = defaultToolsAllow({
      ...OPTIONS,
      tools: ['read', 'mcp__gh__pr', 'read', 'ask_user', 'bash'],
    })
    expect(tools).toEqual(['read', 'mcp__gh__pr', 'bash'])
  })

  it('options.tools 为空时退回兜底并集', () => {
    expect(defaultToolsAllow({ ...OPTIONS, tools: [] })).toEqual(defaultToolsAllow(null))
    expect(defaultToolsAllow({ ...OPTIONS, tools: [] })).toEqual(
      FALLBACK_TOOL_GROUPS.flatMap((group) => group.tools),
    )
  })
})

describe('旧令牌的 grants 不被默认值放大', () => {
  it('空 allow 仍是空，已保存的列表也不补全', () => {
    expect(grantsToForm({ version: 1, tools: { allow: [] } }).toolsAllow).toEqual([])
    expect(grantsToForm({ version: 1, tools: { allow: ['read'] } }).toolsAllow).toEqual(['read'])
    expect(grantsToForm(null).toolsAllow).toEqual([])
  })
})

describe('isUntouchedDefault / syncDefaultTools', () => {
  it('集合相同即视为未动过，顺序与重复不影响', () => {
    expect(isUntouchedDefault(['a', 'b'], ['b', 'a'])).toBe(true)
    expect(isUntouchedDefault(['a', 'b'], ['a', 'b', 'b'])).toBe(true)
    expect(isUntouchedDefault(['a'], ['a', 'b'])).toBe(false)
    expect(isUntouchedDefault(['a', 'c'], ['a', 'b'])).toBe(false)
    expect(isUntouchedDefault([], [])).toBe(true)
  })

  it('未动过时整体切到新默认（补进新工具、去掉部署没有的）', () => {
    expect(syncDefaultTools(['read', 'glob'], ['read', 'glob'], ['read', 'glob', 'bash'])).toEqual([
      'read',
      'glob',
      'bash',
    ])
    expect(syncDefaultTools(['read', 'bash'], ['read', 'bash'], ['read'])).toEqual(['read'])
  })

  it('手动改过就原样保留，不被 options 覆盖', () => {
    const manual = ['read']
    expect(syncDefaultTools(manual, ['read', 'glob', 'bash'], ['read', 'glob', 'bash'])).toBe(
      manual,
    )
    // 全部取消（空列表）也算改过，options 晚到不能把它重新打开。
    expect(syncDefaultTools([], ['read', 'glob', 'bash'], ['read', 'glob', 'bash'])).toEqual([])
  })
})

describe('formToGrants', () => {
  it('只写有内容的行，空的仓库/目录被丢掉', () => {
    const grants = formToGrants(
      form({
        fs: [
          { root: '$workspace', mode: 'rw' },
          { root: '   ', mode: 'ro' },
        ],
        repos: [
          { remote: ' ', actions: ['read'], branches: [], credentialSecret: '' },
          { remote: 'github.com/acme/x', actions: ['read'], branches: [], credentialSecret: '' },
        ],
        toolsAllow: ['read', 'read', ' grep '],
        networkMode: 'none',
        networkHosts: ['api.github.com'],
      }),
    )
    expect(grants.fs).toEqual([{ root: '$workspace', mode: 'rw' }])
    expect(grants.repos).toEqual([{ remote: 'github.com/acme/x', actions: ['read'], branches: [] }])
    expect(grants.tools).toEqual({ allow: ['read', 'grep'], deny: [] })
    // 不是 allowlist 时不写 host，免得读者以为网络是开的。
    expect(grants.network).toEqual({ mode: 'none', hosts: [] })
  })

  it('凭证只在选了之后才写字段', () => {
    const grants = formToGrants(
      form({
        repos: [
          {
            remote: 'github.com/acme/x',
            actions: ['read', 'push'],
            branches: ['feat/*'],
            credentialSecret: 'github_pat_acme',
          },
        ],
      }),
    )
    expect((grants.repos as Record<string, unknown>[])[0]).toEqual({
      remote: 'github.com/acme/x',
      actions: ['read', 'push'],
      branches: ['feat/*'],
      credential_secret: 'github_pat_acme',
    })
  })

  it('往返一轮不丢信息', () => {
    const first = formToGrants(
      form({
        toolsAllow: ['read', 'bash'],
        fs: [{ root: '$workspace', mode: 'rw' }],
        repos: [
          {
            remote: 'github.com/acme/widgets',
            actions: ['read', 'push'],
            branches: ['feat/*'],
            credentialSecret: 'github_pat_acme',
          },
        ],
        networkMode: 'allowlist',
        networkHosts: ['api.github.com'],
        secrets: ['tavily_api_key'],
        skills: ['ade-ui'],
        extra: { limits: { max_jobs: 3 } },
      }),
    )
    const second = formToGrants(grantsToForm(first))
    expect(second).toEqual(first)
  })
})

describe('validateForm', () => {
  it('目录越界、host 越界、凭证不在白名单都是错误', () => {
    const issues = validateForm(
      form({
        fs: [{ root: '/etc', mode: 'ro' }],
        repos: [
          {
            remote: 'gitlab.com/acme/x',
            actions: ['read'],
            branches: [],
            credentialSecret: 'nope',
          },
        ],
      }),
      OPTIONS,
    )
    const texts = issues.map((issue) => issue.text).join('\n')
    expect(texts).toContain('/etc')
    expect(texts).toContain('gitlab.com')
    expect(texts).toContain('nope')
    expect(hasBlockingIssue(issues)).toBe(true)
  })

  it('高风险工具与推送缺凭证只是警告', () => {
    const issues = validateForm(
      form({
        toolsAllow: ['read', 'bash'],
        repos: [
          { remote: 'github.com/acme/x', actions: ['push'], branches: [], credentialSecret: '' },
        ],
      }),
      OPTIONS,
    )
    expect(hasBlockingIssue(issues)).toBe(false)
    expect(issues.some((issue) => issue.text.includes('bash'))).toBe(true)
    expect(issues.some((issue) => issue.text.includes('推送'))).toBe(true)
  })

  it('$workspace / $project 与 allowed_roots 内路径都算合法', () => {
    const issues = validateForm(
      form({
        fs: [
          { root: '$workspace', mode: 'rw' },
          { root: '$project', mode: 'ro' },
          { root: '/home/me/projects/acme', mode: 'ro' },
        ],
      }),
      OPTIONS,
    )
    expect(hasBlockingIssue(issues)).toBe(false)
  })

  it('名称为空是错误', () => {
    expect(hasBlockingIssue(validateForm(form({ name: '  ' }), OPTIONS))).toBe(true)
  })

  it('界面登记过的凭证即使不在白名单也可引用', () => {
    const registeredOnly: WorkTokenOptions = {
      ...OPTIONS,
      grantable_secrets: ['tavily_api_key'],
    }
    const issues = validateForm(
      form({
        repos: [
          {
            remote: 'github.com/acme/x',
            actions: ['push'],
            branches: [],
            credentialSecret: 'github_pat_acme',
          },
        ],
        secrets: ['github_pat_acme'],
      }),
      registeredOnly,
    )
    expect(issues.some((issue) => issue.text.includes('github_pat_acme'))).toBe(false)
  })

  it('部署显式只读的目录不能申请 rw', () => {
    const withReadonly: WorkTokenOptions = {
      ...OPTIONS,
      roots: [{ path: '/home/me/projects', writable: false, readonly: true, label: 'projects' }],
    }
    const issues = validateForm(
      form({ fs: [{ root: '/home/me/projects', mode: 'rw' }] }),
      withReadonly,
    )
    expect(issues.some((issue) => issue.text.includes('只读'))).toBe(true)
    expect(hasBlockingIssue(issues)).toBe(true)
  })
})

describe('credentialAllowed', () => {
  it('登记过或命中白名单都算允许，否则拒绝', () => {
    expect(credentialAllowed('github_pat_acme', OPTIONS)).toBe(true)
    expect(credentialAllowed('tavily_api_key', OPTIONS)).toBe(true)
    expect(credentialAllowed('ghp_other', OPTIONS)).toBe(false)
    expect(credentialAllowed('', OPTIONS)).toBe(true)
  })
})

describe('summarizeForm', () => {
  it('与列表胶囊同口径：凭证含仓库用的那一把', () => {
    const summary = summarizeForm(
      form({
        toolsAllow: ['read', 'bash'],
        fs: [{ root: '$workspace', mode: 'ro' }],
        repos: [
          {
            remote: 'github.com/acme/x',
            actions: ['read'],
            branches: [],
            credentialSecret: 'github_pat_acme',
          },
        ],
        secrets: ['github_pat_acme', 'tavily_api_key'],
        networkMode: 'allowlist',
        networkHosts: ['api.github.com'],
        skills: ['ade-ui'],
      }),
    )
    expect(summary).toEqual({
      tools: 2,
      fs: 1,
      repos: 1,
      network: 'allowlist',
      secrets: 2,
      skills: 1,
    })
  })
})

describe('小工具', () => {
  it('splitTokens 去重并按逗号/空白切分', () => {
    expect(splitTokens('a, b，a\nc')).toEqual(['a', 'b', 'c'])
  })

  it('时间转换往返稳定', () => {
    const local = toLocalInput('2027-03-01T10:00:00.000Z')
    expect(local).not.toBe('')
    expect(fromLocalInput(local)?.slice(0, 10)).toBe(new Date(local).toISOString().slice(0, 10))
    expect(fromLocalInput('')).toBeNull()
    expect(toLocalInput(null)).toBe('')
    expect(toLocalInput('not-a-date')).toBe('')
  })
})

describe('groupTools', () => {
  it('只列工具表里真的有的工具，未知工具落到「其他」', () => {
    const groups = groupTools(['read', 'grep', 'bash', 'mcp__gh__pr', 'ask_user'], OPTIONS)
    expect(groups.map((group) => group.id)).toEqual(['files', 'shell', 'other'])
    expect(groups[0].tools).toEqual(['read', 'grep'])
    // 高风险组按部署配置标出来。
    expect(groups[1].risky).toBe(true)
    // `ask_user` 常开，不该出现在可点选清单里。
    expect(groups.flatMap((group) => group.tools)).not.toContain('ask_user')
    expect(groups[2].tools).toEqual(['mcp__gh__pr'])
  })

  it('服务端没给清单时返回内置兜底分组', () => {
    const groups = groupTools([], OPTIONS)
    expect(groups.map((group) => group.id)).toEqual(['files', 'shell', 'git', 'web'])
  })

  it('发布三件套归到 Git 组，不再落进「其他」', () => {
    const groups = groupTools(
      ['git_commit', 'git_merge', 'git_push_main', 'git_tag', 'ship'],
      OPTIONS,
    )
    const git = groups.find((group) => group.id === 'git')
    expect(git?.tools).toEqual(['git_commit', 'git_merge', 'git_push_main', 'git_tag'])
    const other = groups.find((group) => group.id === 'other')
    expect(other?.tools).toEqual(['ship'])
  })
})

describe('secretAllowed', () => {
  it('精确名与通配前缀都按同一套语义', () => {
    expect(secretAllowed('github_pat_ci', ['github_pat_*'])).toBe(true)
    expect(secretAllowed('github_ssh_ci', ['github_pat_*'])).toBe(false)
    expect(secretAllowed('tavily_api_key', ['tavily_api_key'])).toBe(true)
    expect(secretAllowed(' tavily_api_key ', ['tavily_api_key'])).toBe(true)
    expect(secretAllowed('', ['*'])).toBe(false)
  })

  it('通配里的正则元字符按字面匹配', () => {
    expect(secretAllowed('a.c', ['a.c'])).toBe(true)
    expect(secretAllowed('abc', ['a.c'])).toBe(false)
  })

  it('白名单外的凭证在表单校验里报错', () => {
    const issues = validateForm(
      form({ secrets: ['tavily_api_key', 'gitlab_pat_other'] }),
      OPTIONS,
    )
    expect(issues.filter((issue) => issue.level === 'error')).toHaveLength(1)
    expect(issues[0].text).toContain('gitlab_pat_other')
  })
})

describe('normalizeRemote', () => {
  it('SSH / HTTPS / 裸写法收敛到同一串', () => {
    for (const raw of [
      'git@github.com:acme/widgets.git',
      'ssh://git@github.com/acme/widgets.git',
      'https://github.com/acme/widgets.git',
      'https://github.com/acme/widgets',
      'github.com/acme/widgets',
    ]) {
      expect(normalizeRemote(raw)).toBe('github.com/acme/widgets')
    }
  })

  it('保留 glob 并取得到 host', () => {
    expect(normalizeRemote('github.com/acme/*')).toBe('github.com/acme/*')
    expect(remoteHost('git@github.com:acme/widgets.git')).toBe('github.com')
    expect(remoteHost('')).toBe('')
  })

  it('host 不在白名单时校验报错（SSH 写法也算）', () => {
    const issues = validateForm(
      form({
        repos: [
          {
            remote: 'git@gitlab.com:acme/widgets.git',
            actions: ['read'],
            branches: [],
            credentialSecret: '',
          },
        ],
      }),
      OPTIONS,
    )
    const errors = issues.filter((issue) => issue.level === 'error')
    expect(errors).toHaveLength(1)
    expect(errors[0].text).toContain('gitlab.com')
  })
})
