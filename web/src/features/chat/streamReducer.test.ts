import { describe, expect, it } from 'vitest'

import { applyEvent, initialStreamState, streamReducer, type StreamState } from './streamReducer'

describe('streamReducer', () => {
  it('累积正文增量', () => {
    let state = streamReducer(initialStreamState, { type: 'start' })
    state = streamReducer(state, { type: 'delta', text: '你' })
    state = streamReducer(state, { type: 'delta', text: '好' })
    expect(state.text).toBe('你好')
    expect(state.status).toBe('streaming')
  })

  it('累积推理增量，且与正文分开', () => {
    let state = streamReducer(initialStreamState, { type: 'start' })
    state = streamReducer(state, { type: 'delta', reasoning: '先想想' })
    state = streamReducer(state, { type: 'delta', text: '答案' })
    expect(state.reasoning).toBe('先想想')
    expect(state.text).toBe('答案')
  })

  it('开始新一轮会清掉上一轮的内容', () => {
    let state = streamReducer(initialStreamState, { type: 'start' })
    state = streamReducer(state, { type: 'delta', text: '上一轮' })
    state = streamReducer(state, { type: 'start' })
    expect(state.text).toBe('')
    expect(state.status).toBe('streaming')
  })

  it('记录 usage', () => {
    const state = streamReducer(initialStreamState, {
      type: 'event',
      event: {
        type: 'usage',
        data: {
          input_tokens: 1820,
          output_tokens: 412,
          reasoning_tokens: 30,
          cached_tokens: 1100,
          cost_usd: 0.0312,
        },
      },
    })
    expect(state.usage).toEqual({
      input_tokens: 1820,
      output_tokens: 412,
      reasoning_tokens: 30,
      cached_tokens: 1100,
      cost_usd: 0.0312,
    })
  })

  it('错误事件把状态置为 error', () => {
    const state = streamReducer(initialStreamState, {
      type: 'event',
      event: { type: 'error', data: { code: 'upstream_error', message: '炸了', retryable: true } },
    })
    expect(state.status).toBe('error')
    expect(state.error).toEqual({ code: 'upstream_error', message: '炸了', retryable: true })
  })

  it('done 收尾', () => {
    const state = streamReducer(initialStreamState, {
      type: 'event',
      event: { type: 'done', data: { finish_reason: 'stop', message_id: 'm1' } },
    })
    expect(state.status).toBe('done')
    expect(state.finishReason).toBe('stop')
    expect(state.messageId).toBe('m1')
  })

  it('abort 标记为已停止', () => {
    let state = streamReducer(initialStreamState, { type: 'start' })
    state = streamReducer(state, { type: 'delta', text: '半句' })
    state = streamReducer(state, { type: 'abort' })
    expect(state.status).toBe('stopped')
    expect(state.stopped).toBe(true)
    expect(state.text).toBe('半句')
  })

  it('没有在生成时 abort 不改变状态', () => {
    const state = streamReducer(initialStreamState, { type: 'abort' })
    expect(state).toBe(initialStreamState)
  })

  it('session.started 记录会话与模型', () => {
    const state = streamReducer(initialStreamState, {
      type: 'event',
      event: {
        type: 'session.started',
        data: {
          session_id: 's1',
          message_id: 'm1',
          alias: 'smart',
          provider: 'fake',
          model: 'fake-model',
        },
      },
    })
    expect(state.sessionId).toBe('s1')
    expect(state.messageId).toBe('m1')
    expect(state.alias).toBe('smart')
    expect(state.model).toBe('fake-model')
  })

  it('工具调用与引用会被记录下来', () => {
    let state = streamReducer(initialStreamState, {
      type: 'event',
      event: { type: 'tool_call.delta', data: { call_id: 'c1', name: 'search', arguments: '{"q":' } },
    })
    state = streamReducer(state, {
      type: 'event',
      event: {
        type: 'tool_call.done',
        data: { call_id: 'c1', name: 'search', arguments: { q: 'x' }, requires_approval: true },
      },
    })
    state = streamReducer(state, {
      type: 'event',
      event: { type: 'tool_result', data: { call_id: 'c1', output: { hits: 2 }, status: 'ok' } },
    })
    state = streamReducer(state, {
      type: 'event',
      event: { type: 'citation', data: { doc_id: 'd1', title: '设计文档', score: 0.9 } },
    })

    expect(state.tools).toHaveLength(1)
    expect(state.tools[0].name).toBe('search')
    expect(state.tools[0].arguments).toBe('{"q":"x"}')
    expect(state.tools[0].requires_approval).toBe(true)
    expect(state.tools[0].status).toBe('ok')
    expect(state.citations).toHaveLength(1)
    expect(state.citations[0].doc_id).toBe('d1')
  })

  it('挂起的工具调用进入待确认状态', () => {
    const state = streamReducer(initialStreamState, {
      type: 'event',
      event: {
        type: 'tool.approval_required',
        data: {
          call_id: 'c1',
          name: 'read_text_file',
          arguments: { path: 'a.md' },
          status: 'pending',
          reason: '等待人工确认',
        },
      },
    })
    expect(state.tools).toHaveLength(1)
    expect(state.tools[0].awaitingApproval).toBe(true)
    expect(state.tools[0].requires_approval).toBe(true)
    expect(state.tools[0].reason).toBe('等待人工确认')
    expect(state.tools[0].arguments).toBe('{"path":"a.md"}')
    // 挂起时这一轮已经停了：状态回到 done，不再一直显示「生成中」
    expect(state.status).toBe('done')
  })

  it('提问挂起时进入等你回答状态（不是待确认）', () => {
    const state = streamReducer(initialStreamState, {
      type: 'event',
      event: {
        type: 'tool.human_input_required',
        data: {
          call_id: 'q1',
          name: 'ask_user',
          arguments: { question: '用哪个方案？' },
          status: 'pending',
          reason: '等用户回答',
          meta: { input_id: 'hi_q1', question: '用哪个方案？', options: ['A', 'B'] },
        },
      },
    })
    expect(state.tools).toHaveLength(1)
    expect(state.tools[0].awaitingAnswer).toBe(true)
    // 提问不等许可：不能挂上审批标记，否则界面会同时给出「允许/拒绝」按钮。
    expect(state.tools[0].awaitingApproval).toBeUndefined()
    expect(state.tools[0].requires_approval).toBe(false)
    expect(state.tools[0].question).toBe('用哪个方案？')
    expect(state.tools[0].options).toEqual(['A', 'B'])
    expect(state.tools[0].inputId).toBe('hi_q1')
    expect(state.status).toBe('done')
  })

  it('结果回来后清掉待确认标记', () => {
    let state = streamReducer(initialStreamState, {
      type: 'event',
      event: {
        type: 'tool.approval_required',
        data: {
          call_id: 'c1',
          name: 'read_text_file',
          arguments: { path: 'a.md' },
          status: 'pending',
          reason: '等待人工确认',
        },
      },
    })
    state = streamReducer(state, {
      type: 'event',
      event: {
        type: 'tool_result',
        data: { call_id: 'c1', name: 'read_text_file', output: '内容', status: 'ok' },
      },
    })
    expect(state.tools[0].awaitingApproval).toBe(false)
    expect(state.tools[0].status).toBe('ok')
    expect(state.tools[0].output).toBe('内容')
  })

  it('用户做了决定就把按钮收起来', () => {
    let state = streamReducer(initialStreamState, {
      type: 'event',
      event: {
        type: 'tool.approval_required',
        data: {
          call_id: 'c1',
          name: 'read_text_file',
          arguments: {},
          status: 'pending',
          reason: '',
        },
      },
    })
    state = streamReducer(state, { type: 'toolDecided', callId: 'c1', decision: 'deny' })
    expect(state.tools[0].awaitingApproval).toBe(false)
    expect(state.tools[0].status).toBe('已拒绝')
  })

  it('连接断了给出可重试的失败', () => {
    const state = streamReducer(initialStreamState, {
      type: 'fail',
      code: 'stream_interrupted',
      message: '连接中断，请重新生成。',
      retryable: true,
    })
    expect(state.status).toBe('error')
    expect(state.error?.retryable).toBe(true)
  })

  it('applyEvent 与 reducer 的事件分支一致', () => {
    const state = applyEvent(initialStreamState, {
      type: 'text.delta',
      data: { index: 0, text: '你好' },
    })
    expect(state.text).toBe('你好')
  })

  it('text.done 用服务端最终形态替换已流出的退化正文', () => {
    const streamed = applyEvent(initialStreamState, {
      type: 'text.delta',
      data: { index: 0, text: '现在调用。执行。好。' },
    })
    const folded = applyEvent(streamed, {
      type: 'text.done',
      data: { index: 0, text: '（模型在复述动作，这段正文已折叠）' },
    })
    expect(folded.text).toBe('（模型在复述动作，这段正文已折叠）')
  })

  it('assistant.stream 展开无损 compact records', () => {
    const state = applyEvent(initialStreamState, {
      type: 'assistant.stream',
      data: {
        request_id: 'req_1',
        start_seq: 3,
        records: [
          { type: 'text-chunks', time0: 1, index: 0, dt: [2], texts: ['你', '好'] },
          { type: 'reasoning-chunks', time0: 4, index: 0, dt: [], texts: ['想'] },
          {
            type: 'tool-call-chunks',
            time0: 5,
            index: 1,
            dt: [1],
            id: 'c1',
            name: 'bash',
            args: ['{"comm', 'and":"ls"}'],
          },
        ],
      },
    })
    expect(state.text).toBe('你好')
    expect(state.reasoning).toBe('想')
    expect(state.tools[0]).toMatchObject({ call_id: 'c1', name: 'bash', arguments: '{"command":"ls"}' })
  })
})

it('tool.start 把工具标记为 running，结果后收敛', () => {
  let state = streamReducer(initialStreamState, { type: 'start' })
  state = applyEvent(state, {
    type: 'tool.start',
    data: { call_id: 'c1', name: 'bash', arguments: { command: 'ls' }, status: 'running' },
  })
  expect(state.tools[0]).toMatchObject({ status: 'running', name: 'bash' })
  state = applyEvent(state, {
    type: 'tool_result',
    data: { call_id: 'c1', name: 'bash', output: 'ok', status: 'ok' },
  })
  expect(state.tools[0].status).toBe('ok')
})

it('tool_result 带结构化错误：界面按 code 判别失败原因（判据 11）', () => {
  let state = streamReducer(initialStreamState, { type: 'start' })
  state = applyEvent(state, {
    type: 'tool_result',
    data: {
      call_id: 'c1',
      name: 'bash',
      output: '工具 bash 执行失败：炸了',
      status: 'error',
      error: { name: 'bash', code: 'TOOL_FAILED', reason: '炸了' },
    },
  })
  expect(state.tools[0].status).toBe('error')
  expect(state.tools[0].error).toEqual({ name: 'bash', code: 'TOOL_FAILED', reason: '炸了' })
})

it('mergeHead：前半段的正文、推理、工具卡按顺序接在实时状态前面', () => {
  const tail: StreamState = {
    ...initialStreamState,
    status: 'streaming',
    text: '后半段正文',
    reasoning: '后半段推理',
    tools: [{ call_id: 'c2', name: 'read', arguments: '{}', requires_approval: false }],
  }
  const head: StreamState = {
    ...initialStreamState,
    text: '前半段正文',
    reasoning: '前半段推理',
    tools: [
      { call_id: 'c1', name: 'bash', arguments: '{"command":"ls"}', requires_approval: false },
    ],
  }
  const merged = streamReducer(tail, { type: 'mergeHead', head })
  expect(merged.text).toBe('前半段正文后半段正文')
  expect(merged.reasoning).toBe('前半段推理后半段推理')
  expect(merged.tools.map((tool) => tool.call_id)).toEqual(['c1', 'c2'])
  expect(merged.status).toBe('streaming')
})

it('mergeHead：横跨前后两段的同一个工具调用只留一张卡，以后半段为准', () => {
  const tail: StreamState = {
    ...initialStreamState,
    status: 'streaming',
    tools: [
      {
        call_id: 'c1',
        name: 'bash',
        arguments: '{"command":"ls"}',
        requires_approval: false,
        output: 'ok',
        status: 'ok',
      },
    ],
  }
  const head: StreamState = {
    ...initialStreamState,
    tools: [{ call_id: 'c1', name: 'bash', arguments: '{"command"', requires_approval: false }],
  }
  const merged = streamReducer(tail, { type: 'mergeHead', head })
  expect(merged.tools).toHaveLength(1)
  expect(merged.tools[0]).toMatchObject({ call_id: 'c1', output: 'ok', status: 'ok' })
})

it('mergeHead：身份字段只在实时状态还没有时用前半段补上', () => {
  const tail: StreamState = { ...initialStreamState, status: 'streaming', model: '新模型' }
  const head: StreamState = {
    ...initialStreamState,
    model: '旧模型',
    alias: '别名',
    messageId: 'msg_1',
  }
  const merged = streamReducer(tail, { type: 'mergeHead', head })
  expect(merged.model).toBe('新模型')
  expect(merged.alias).toBe('别名')
  expect(merged.messageId).toBe('msg_1')
})
