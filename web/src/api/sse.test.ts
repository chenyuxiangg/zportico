import { describe, expect, it } from 'vitest'

import { SSEParser, decodeFrame } from './sse'

describe('SSEParser', () => {
  it('解析单帧', () => {
    const parser = new SSEParser()
    const frames = parser.push('id: 1\nevent: text.delta\ndata: {"index":0,"text":"你好"}\n\n')
    expect(frames).toHaveLength(1)
    expect(frames[0].id).toBe('1')
    expect(frames[0].event).toBe('text.delta')
    expect(frames[0].data).toBe('{"index":0,"text":"你好"}')
  })

  it('一次解析多帧', () => {
    const parser = new SSEParser()
    const frames = parser.push(
      'id: 1\nevent: text.delta\ndata: {"index":0,"text":"你"}\n\n' +
        'id: 2\nevent: text.delta\ndata: {"index":0,"text":"好"}\n\n',
    )
    expect(frames).toHaveLength(2)
    expect(frames[0].id).toBe('1')
    expect(frames[1].id).toBe('2')
    expect(frames[1].data).toBe('{"index":0,"text":"好"}')
  })

  it('帧跨分块边界也能拼回来', () => {
    const parser = new SSEParser()
    expect(parser.push('id: 1\nevent: text.de')).toHaveLength(0)
    expect(parser.push('lta\ndata: {"index":0,"text":"你"')).toHaveLength(0)
    const frames = parser.push('}\n\n')
    expect(frames).toHaveLength(1)
    expect(frames[0].event).toBe('text.delta')
    expect(frames[0].data).toBe('{"index":0,"text":"你"}')
  })

  it('忽略注释行（心跳）', () => {
    const parser = new SSEParser()
    const frames = parser.push(
      ': ping\n\nid: 3\nevent: done\ndata: {"finish_reason":"stop"}\n\n',
    )
    expect(frames).toHaveLength(1)
    expect(frames[0].id).toBe('3')
    expect(frames[0].event).toBe('done')
  })

  it('多行 data 用换行拼接', () => {
    const parser = new SSEParser()
    const frames = parser.push('event: text.delta\ndata: 第一行\ndata: 第二行\n\n')
    expect(frames).toHaveLength(1)
    expect(frames[0].data).toBe('第一行\n第二行')
  })

  it('记住 id 供断线续传使用', () => {
    const parser = new SSEParser()
    // 只有 id 没有 data：不派发帧，但 id 记下来了
    expect(parser.push('id: 7\n\n')).toHaveLength(0)
    const frames = parser.push('event: done\ndata: {}\n\n')
    expect(frames).toHaveLength(1)
    expect(frames[0].id).toBe('7')
  })

  it('flush 收尾时派发没闭合的帧', () => {
    const parser = new SSEParser()
    parser.push('event: done\ndata: {"finish_reason":"stop"}')
    const frames = parser.flush()
    expect(frames).toHaveLength(1)
    expect(frames[0].event).toBe('done')
    expect(frames[0].data).toBe('{"finish_reason":"stop"}')
  })

  it('兼容 CRLF 行尾', () => {
    const parser = new SSEParser()
    const frames = parser.push('id: 1\r\nevent: done\r\ndata: {}\r\n\r\n')
    expect(frames).toHaveLength(1)
    expect(frames[0].event).toBe('done')
  })
})

describe('decodeFrame', () => {
  it('解码成带类型的事件', () => {
    const event = decodeFrame({
      id: '5',
      event: 'text.delta',
      data: '{"index":0,"text":"你好"}',
    })
    expect(event).toEqual({ type: 'text.delta', data: { index: 0, text: '你好' } })
  })

  it('data 不是合法 JSON 时返回 null', () => {
    expect(decodeFrame({ event: 'text.delta', data: 'not json' })).toBeNull()
  })

  it('未知事件归到 unknown', () => {
    const event = decodeFrame({ event: 'memory.updated', data: '{"ids":["m1"],"action":"add"}' })
    expect(event?.type).toBe('memory.updated')
  })
})

describe('decodeFrame tool.start', () => {
  it('把工具开始事件解码为 running', () => {
    const event = decodeFrame({
      event: 'tool.start',
      data: '{"call_id":"c1","name":"bash","arguments":{"command":"sleep 20"},"status":"running"}',
    })
    expect(event?.type).toBe('tool.start')
    expect(event && 'data' in event ? event.data : null).toMatchObject({ call_id: 'c1', status: 'running' })
  })
})
