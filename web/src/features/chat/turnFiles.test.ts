import { describe, expect, it } from 'vitest'

import type { Message } from '../../api/types'
import { collectTurnFiles } from './turnFiles'

let seq = 0

function base(overrides: Partial<Message>): Message {
  seq += 1
  return {
    id: `msg_${seq}`,
    session_id: 's1',
    parent_id: null,
    role: 'assistant',
    content: [],
    usage: null,
    status: 'completed',
    created_at: '2026-12-13T00:00:00Z',
    ...overrides,
  }
}

function call(turn: string, callId: string, name: string, args: unknown): Message {
  return base({
    item_type: 'function_call',
    turn_id: turn,
    meta: { call_id: callId, name, arguments: args },
  })
}

function output(
  turn: string,
  callId: string,
  vendor: Record<string, unknown>,
): Message {
  return base({
    item_type: 'function_call_output',
    turn_id: turn,
    meta: { call_id: callId, vendor },
  })
}

describe('collectTurnFiles', () => {
  it('汇总成功的 write/edit/present，同路径去重并保留最后一次统计', () => {
    const messages = [
      call('t1', 'c1', 'write', { path: 'a.txt', content: 'a' }),
      output('t1', 'c1', { status: 'ok', meta: { path: 'a.txt', added: 1, removed: 0, diff: '+a' } }),
      call('t1', 'c2', 'edit', { path: 'a.txt', old_string: 'a', new_string: 'b' }),
      output('t1', 'c2', { status: 'ok', meta: { path: 'a.txt', added: 1, removed: 1, diff: '-a\n+b' } }),
      call('t1', 'c3', 'present', { path: 'a.txt', title: 'A' }),
      output('t1', 'c3', { status: 'ok', meta: { present: { path: 'a.txt', title: 'A' } } }),
    ]
    const files = collectTurnFiles(messages).get('t1') ?? []
    expect(files).toHaveLength(1)
    expect(files[0]).toMatchObject({
      path: 'a.txt',
      name: 'a.txt',
      added: 1,
      removed: 1,
      diff: '-a\n+b',
      presented: true,
      source: 'present',
    })
  })

  it('忽略失败结果与只读工具', () => {
    const messages = [
      call('t1', 'c1', 'write', { path: 'bad.txt' }),
      output('t1', 'c1', { status: 'error', error: 'denied' }),
      call('t1', 'c2', 'read', { path: 'a.txt' }),
      output('t1', 'c2', { status: 'ok', meta: { path: 'a.txt' } }),
    ]
    expect(collectTurnFiles(messages).get('t1')).toBeUndefined()
  })

  it('按 turn_id 分组并保持首次出现顺序', () => {
    const messages = [
      call('t1', 'c1', 'write', { path: 'b.txt' }),
      output('t1', 'c1', { status: 'ok', meta: { path: 'b.txt' } }),
      call('t1', 'c2', 'write', { path: 'a.txt' }),
      output('t1', 'c2', { status: 'ok', meta: { path: 'a.txt' } }),
      call('t2', 'c3', 'edit', { path: 'c.txt' }),
      output('t2', 'c3', { status: 'ok', meta: { path: 'c.txt' } }),
    ]
    const byTurn = collectTurnFiles(messages)
    expect(byTurn.get('t1')?.map((file) => file.path)).toEqual(['b.txt', 'a.txt'])
    expect(byTurn.get('t2')?.map((file) => file.path)).toEqual(['c.txt'])
  })

  it('结果没带 meta.path 时回退到调用参数', () => {
    const messages = [
      call('t1', 'c1', 'write', { path: 'fallback.txt', content: 'x' }),
      output('t1', 'c1', { status: 'ok' }),
    ]
    expect((collectTurnFiles(messages).get('t1') ?? [])[0]?.path).toBe('fallback.txt')
  })

  it('没有 turn_id 的调用不参与汇总', () => {
    const messages = [
      call('t1', 'c1', 'write', { path: 'a.txt' }),
      output('t1', 'c1', { status: 'ok', meta: { path: 'a.txt' } }),
      base({ item_type: 'function_call', meta: { call_id: 'c2', name: 'write', arguments: { path: 'x' } } }),
    ]
    expect(collectTurnFiles(messages).get('t1')?.map((file) => file.path)).toEqual(['a.txt'])
  })

  it('把 bash 的 changed_files / created_files 也算进本轮产出', () => {
    const messages = [
      call('t1', 'c1', 'bash', { command: 'python3 scripts/md.py --out docs/a.html' }),
      output('t1', 'c1', {
        status: 'ok',
        meta: {
          command: 'python3 scripts/md.py --out docs/a.html',
          exit_code: 0,
          changed_files: ['docs/a.html'],
          created_files: ['scripts/md.py'],
          deleted_files: ['old.md'],
        },
      }),
    ]
    const files = collectTurnFiles(messages).get('t1') ?? []
    // 删除的文件不算产出：既不能预览也不能下载。
    expect(files.map((file) => file.path)).toEqual(['docs/a.html', 'scripts/md.py'])
    expect(files.every((file) => file.source === 'bash')).toBe(true)
    expect(files[0]).toMatchObject({ name: 'a.html', added: null, removed: null, diff: null })
  })

  it('bash 改到敏感文件时不列出来', () => {
    const messages = [
      call('t1', 'c1', 'bash', { command: 'echo x > .env && npm i' }),
      output('t1', 'c1', {
        status: 'ok',
        meta: {
          changed_files: ['.env', 'certs/server.pem', 'node_modules/a/index.js'],
          created_files: ['config.py'],
        },
      }),
    ]
    // 这些路径服务端读/下载都会拒（`is_sensitive_path`），列出来只会是坏卡片。
    expect(collectTurnFiles(messages).get('t1')?.map((file) => file.path)).toEqual(['config.py'])
  })

  it('bash 与写工具命中同一路径时只留一条，并保留 diff', () => {
    const messages = [
      call('t1', 'c1', 'bash', { command: 'npm run build' }),
      output('t1', 'c1', {
        status: 'ok',
        meta: { changed_files: [], created_files: ['dist/index.html'] },
      }),
      call('t1', 'c2', 'edit', { path: 'dist/index.html', old_string: 'a', new_string: 'b' }),
      output('t1', 'c2', {
        status: 'ok',
        meta: { path: 'dist/index.html', added: 1, removed: 1, diff: '-a\n+b' },
      }),
    ]
    const files = collectTurnFiles(messages).get('t1') ?? []
    expect(files).toHaveLength(1)
    expect(files[0]).toMatchObject({
      path: 'dist/index.html',
      source: 'edit',
      added: 1,
      diff: '-a\n+b',
    })
  })
})
