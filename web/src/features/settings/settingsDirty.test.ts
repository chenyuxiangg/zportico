import { describe, expect, it } from 'vitest'

import type { AgentSettingsResponse } from '../../api/types'
import type { VendorDraft } from './settingsDraft'
import {
  agentDraftDirty,
  isDirty,
  providerDraftDirty,
  vendorsDirty,
  type AgentDraft,
} from './settingsDirty'

function vendor(overrides: Partial<VendorDraft> = {}): VendorDraft {
  return {
    provider: 'zhipu',
    name: '智谱 GLM',
    base_url: 'https://open.bigmodel.cn/api/paas/v4',
    models_url: '',
    key: '${secret:ZHIPU_API_KEY}',
    extra_models: 'glm-4, glm-4-air',
    note: '',
    ...overrides,
  }
}

function savedAgent(overrides: Partial<AgentSettingsResponse> = {}): AgentSettingsResponse {
  return {
    allowed_roots: ['/work', '/tmp'],
    default_workspace: '/work',
    worktrees_root: '/work/.worktrees',
    git_mirror: '',
    max_turn_input_tokens: 1024,
    max_turn_cost: 0.5,
    max_turn_rounds: 0,
    detached_max_turn_input_tokens: 0,
    detached_max_turn_cost: 0,
    dangling_nudge_limit: 2,
    dangling_auto_continue_rounds: 3,
    auto_resume: 'ask',
    auto_resume_max_age_s: 3600,
    auto_resume_unsettled: 'ask',
    auto_resume_settle_ms: 60000,
    auto_resume_concurrency: 2,
    auto_resume_selection_limit: 10,
    command_timeout_s: 600,
    max_output_chars: 40000,
    allow_bash_sandbox: true,
    bash_sandbox: 'auto',
    sandbox_network: true,
    zgraph_tool_bin: '',
    skills_dirs: ['/work/.skills'],
    graph_paths: ['examples/graphs'],
    approval_mode: 'manual',
    auto_approve: ['read_text_file', 'mcp__jira__*'],
    allow_project_relax: false,
    subagent_model: '',
    deliverable_extensions: ['.html', '.md'],
    ...overrides,
  }
}

/** 与 SettingsPage 初始化 agentDraft 的规则保持一致。 */
function draftFromSaved(saved: AgentSettingsResponse): AgentDraft {
  return {
    rootsText: saved.allowed_roots.join('\n'),
    defaultWorkspace: saved.default_workspace,
    worktreesRoot: saved.worktrees_root,
    gitMirror: saved.git_mirror ?? '',
    maxTurnTokens: String(saved.max_turn_input_tokens ?? 0),
    maxTurnCost: String(saved.max_turn_cost ?? 0),
    maxTurnRounds: String(saved.max_turn_rounds ?? 0),
    detachedTurnTokens: String(saved.detached_max_turn_input_tokens ?? 0),
    detachedTurnCost: String(saved.detached_max_turn_cost ?? 0),
    allowBash: saved.allow_bash_sandbox,
    bashSandbox: saved.bash_sandbox ?? 'auto',
    sandboxNetwork: saved.sandbox_network ?? true,
    skillsText: saved.skills_dirs.join('\n'),
    graphPathsText: saved.graph_paths.join('\n'),
    approvalMode: saved.approval_mode ?? 'manual',
    autoResume: saved.auto_resume ?? 'ask',
    autoResumeUnsettled: saved.auto_resume_unsettled ?? 'ask',
    autoResumeSettleMs: String(saved.auto_resume_settle_ms ?? 60000),
    autoResumeConcurrency: String(saved.auto_resume_concurrency ?? 2),
    autoResumeSelectionLimit: String(saved.auto_resume_selection_limit ?? 10),
    autoApproveText: saved.auto_approve.join('\n'),
    allowProjectRelax: saved.allow_project_relax ?? false,
    subagentModel: saved.subagent_model ?? '',
    extensionsText: (saved.deliverable_extensions ?? []).join('\n'),
  }
}

describe('vendorsDirty', () => {
  it('没有改动时不脏', () => {
    const saved = savedAgent()
    expect(vendorsDirty([vendor()], [vendor()])).toBe(false)
    expect(agentDraftDirty(draftFromSaved(saved), saved)).toBe(false)
    expect(
      isDirty({
        vendorsDirty: vendorsDirty([vendor()], [vendor()]),
        agentDirty: agentDraftDirty(draftFromSaved(saved), saved),
        providerDirty: providerDraftDirty(vendor(), vendor()),
      }),
    ).toBe(false)
  })

  it('改显示名（标题）算脏', () => {
    expect(vendorsDirty([vendor({ name: '智谱新名字' })], [vendor()])).toBe(true)
    expect(providerDraftDirty(vendor({ name: '智谱新名字' }), vendor())).toBe(true)
  })

  it('厂商顺序变化不算脏', () => {
    const zhipu = vendor({ provider: 'zhipu', name: '智谱' })
    const kimi = vendor({ provider: 'kimi', name: 'Kimi', key: '' })
    expect(vendorsDirty([kimi, zhipu], [zhipu, kimi])).toBe(false)
  })

  it('空行、字段空白与模型顺序不算脏', () => {
    const blank = vendor({ provider: '  ', name: '' })
    const reordered = vendor({
      name: ' 智谱 GLM ',
      extra_models: 'glm-4-air,glm-4',
    })
    expect(vendorsDirty([reordered, blank], [vendor()])).toBe(false)
  })

  it('删掉一个厂商算脏', () => {
    expect(vendorsDirty([], [vendor()])).toBe(true)
  })

  it('草稿还没加载（null）不算脏', () => {
    expect(vendorsDirty(null, [vendor()])).toBe(false)
    expect(vendorsDirty(undefined, [vendor()])).toBe(false)
  })
})

describe('agentDraftDirty', () => {
  it('数字字段的字符串等价写法不算脏', () => {
    const saved = savedAgent()
    const draft = {
      ...draftFromSaved(saved),
      maxTurnTokens: '01024',
      maxTurnCost: '0.50',
      autoResumeSettleMs: ' 60000 ',
    }
    expect(agentDraftDirty(draft, saved)).toBe(false)
  })

  it('数字真的变了算脏', () => {
    const saved = savedAgent()
    expect(
      agentDraftDirty({ ...draftFromSaved(saved), maxTurnTokens: '2048' }, saved),
    ).toBe(true)
    expect(
      agentDraftDirty({ ...draftFromSaved(saved), maxTurnRounds: '300' }, saved),
    ).toBe(true)
  })

  it('逐行列表的空行、顺序与首尾空白不算脏', () => {
    const saved = savedAgent()
    const draft = {
      ...draftFromSaved(saved),
      rootsText: '\n /tmp \n\n/work\n',
      autoApproveText: 'mcp__jira__* \n read_text_file \n',
    }
    expect(agentDraftDirty(draft, saved)).toBe(false)
  })

  it('枚举与布尔字段变了算脏', () => {
    const saved = savedAgent()
    expect(
      agentDraftDirty({ ...draftFromSaved(saved), sandboxNetwork: false }, saved),
    ).toBe(true)
    expect(
      agentDraftDirty({ ...draftFromSaved(saved), approvalMode: 'auto' }, saved),
    ).toBe(true)
  })

  it('子代理模型改了就脏，首尾空白不算脏', () => {
    const saved = savedAgent({ subagent_model: 'reasoning' })
    expect(agentDraftDirty(draftFromSaved(saved), saved)).toBe(false)
    expect(
      agentDraftDirty({ ...draftFromSaved(saved), subagentModel: '  reasoning ' }, saved),
    ).toBe(false)
    expect(
      agentDraftDirty({ ...draftFromSaved(saved), subagentModel: 'cheap' }, saved),
    ).toBe(true)
    expect(
      agentDraftDirty({ ...draftFromSaved(saved), subagentModel: '' }, saved),
    ).toBe(true)
  })

  it('产出卡片后缀：大小写/前导点/顺序/重复不算脏，真的增删后缀算脏', () => {
    const saved = savedAgent()
    expect(
      agentDraftDirty({ ...draftFromSaved(saved), extensionsText: 'MD\n.html\n' }, saved),
    ).toBe(false)
    expect(
      agentDraftDirty(
        { ...draftFromSaved(saved), extensionsText: '.md\n.html\n.md' },
        saved,
      ),
    ).toBe(false)
    expect(
      agentDraftDirty({ ...draftFromSaved(saved), extensionsText: '.md' }, saved),
    ).toBe(true)
    expect(
      agentDraftDirty(
        { ...draftFromSaved(saved), extensionsText: '.md\n.xlsx' },
        saved,
      ),
    ).toBe(true)
  })
})

describe('providerDraftDirty', () => {
  it('打开新增服务商编辑器即为未保存状态', () => {
    expect(providerDraftDirty(vendor({ provider: '', name: '', base_url: '' }), null)).toBe(true)
  })

  it('编辑已保存的服务商但没改时不脏', () => {
    expect(providerDraftDirty(vendor(), vendor())).toBe(false)
  })

  it('新填密钥或勾选删除密钥算脏', () => {
    expect(providerDraftDirty(vendor(), vendor(), true)).toBe(true)
  })

  it('任一部分脏时整体为脏（providerEditor 打开且未保存）', () => {
    expect(
      isDirty({ vendorsDirty: false, agentDirty: false, providerDirty: true }),
    ).toBe(true)
  })

  it('子组件草稿（Web 搜索 / MCP / 工作令牌）也计入整体脏', () => {
    const clean = { vendorsDirty: false, agentDirty: false, providerDirty: false }
    expect(isDirty({ ...clean, searchDirty: true })).toBe(true)
    expect(isDirty({ ...clean, mcpDirty: true })).toBe(true)
    expect(isDirty({ ...clean, tokensDirty: true })).toBe(true)
    expect(isDirty({ ...clean, searchDirty: false })).toBe(false)
  })
})
