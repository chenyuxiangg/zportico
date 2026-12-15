import { describe, expect, it } from 'vitest'

import type { Attachment } from '../../api/types'
import {
  attachmentPart,
  attachmentUrl,
  buildUserContent,
  checkFile,
  COLLAPSE_AFTER,
  formatBytes,
  makePending,
  mimeOf,
  referencedAttachments,
  summarizePending,
} from './attachments'

const imageAttachment: Attachment = {
  id: 'att_1',
  session_id: 'sess_1',
  filename: 'shot.png',
  mime_type: 'image/png',
  kind: 'image',
  size: 2048,
}

const fileAttachment: Attachment = {
  id: 'att_2',
  session_id: 'sess_1',
  filename: 'doc.pdf',
  mime_type: 'application/pdf',
  kind: 'file',
  size: 1024 * 1024,
}

describe('mimeOf', () => {
  it('浏览器给了 type 就用它', () => {
    expect(mimeOf({ name: 'a.bin', type: 'application/x-thing' })).toBe('application/x-thing')
  })

  it('没有 type 时按扩展名猜', () => {
    expect(mimeOf({ name: 'shot.PNG', type: '' })).toBe('image/png')
    expect(mimeOf({ name: 'notes.md' })).toBe('text/markdown')
  })

  it('认不出来时退回二进制', () => {
    expect(mimeOf({ name: 'weird.zzz' })).toBe('application/octet-stream')
  })
})

describe('checkFile', () => {
  it('普通文件通过', () => {
    expect(checkFile({ name: 'a.txt', size: 10 })).toEqual({ ok: true })
  })

  it('空文件被挡住', () => {
    const verdict = checkFile({ name: 'a.txt', size: 0 })
    expect(verdict.ok).toBe(false)
    expect(verdict.ok === false && verdict.reason).toContain('空文件')
  })

  it('超过上限被挡住并说明上限', () => {
    const verdict = checkFile({ name: 'big.bin', size: 2048 }, 1024)
    expect(verdict.ok).toBe(false)
    expect(verdict.ok === false && verdict.reason).toContain('1.0 KB')
  })
})

describe('formatBytes', () => {
  it('小文件按 B', () => {
    expect(formatBytes(512)).toBe('512 B')
  })

  it('往上进位', () => {
    expect(formatBytes(2048)).toBe('2.0 KB')
    expect(formatBytes(3 * 1024 * 1024)).toBe('3.0 MB')
  })
})

describe('buildUserContent', () => {
  it('纯文本时只有一段 text', () => {
    expect(buildUserContent('你好')).toEqual([{ type: 'text', text: '你好' }])
  })

  it('空白正文不带 text 段（只发附件）', () => {
    const content = buildUserContent('   ', [imageAttachment])
    expect(content).toHaveLength(1)
    expect(content[0].type).toBe('image')
  })

  it('附件引用只带 id 与元数据，不带字节', () => {
    const content = buildUserContent('看图', [imageAttachment, fileAttachment])
    expect(content.map((part) => part.type)).toEqual(['text', 'image', 'file'])
    expect(content[1].vendor).toEqual({
      attachment_id: 'att_1',
      filename: 'shot.png',
      mime_type: 'image/png',
      size: 2048,
    })
    expect(JSON.stringify(content)).not.toContain('base64')
  })

  it('没有正文也没有附件时返回空数组', () => {
    expect(buildUserContent('')).toEqual([])
  })
})

describe('attachmentPart', () => {
  it('pdf 走 file 分段', () => {
    expect(attachmentPart(fileAttachment).type).toBe('file')
  })
})

describe('referencedAttachments', () => {
  it('从历史消息里认出图片与文件', () => {
    const refs = referencedAttachments([
      { type: 'text' },
      { type: 'image', vendor: { attachment_id: 'att_1', filename: 'a.png' } },
      {
        type: 'file',
        vendor: { attachment_id: 'att_2', filename: 'b.pdf', mime_type: 'application/pdf' },
      },
    ])
    expect(refs.map((ref) => ref.id)).toEqual(['att_1', 'att_2'])
    expect(refs[0].isImage).toBe(true)
    expect(refs[1].isImage).toBe(false)
  })

  it('没有 attachment_id 的段直接跳过', () => {
    expect(referencedAttachments([{ type: 'text', vendor: {} }])).toEqual([])
  })

  it('缺文件名时给个兜底文案', () => {
    expect(referencedAttachments([{ type: 'file', vendor: { attachment_id: 'x' } }])[0].filename)
      .toBe('附件')
  })
})

describe('attachmentUrl', () => {
  it('按会话拼地址并转义', () => {
    expect(attachmentUrl('sess 1', 'att/1')).toBe(
      '/api/v1/sessions/sess%201/attachments/att%2F1',
    )
  })
})

describe('makePending', () => {
  it('图片给出本地预览，非图片没有', () => {
    const image = makePending(new File([new Uint8Array([1])], 'a.png', { type: 'image/png' }), 1)
    expect(image.id).toBe('pending-1')
    const pdf = makePending(new File([new Uint8Array([1])], 'a.pdf', { type: 'application/pdf' }), 2)
    expect(pdf.previewUrl).toBeUndefined()
  })
})

describe('summarizePending', () => {
  const pending = (name: string, size: number, image = false) => ({
    id: `pending-${name}`,
    file: new File([new Uint8Array(size)], name, { type: image ? 'image/png' : 'text/plain' }),
    previewUrl: image ? `blob:${name}` : undefined,
  })

  it('少量文件时列出全部文件名', () => {
    const summary = summarizePending([pending('a.txt', 10), pending('b.txt', 20)])
    expect(summary.count).toBe(2)
    expect(summary.title).toBe('a.txt、b.txt')
    expect(summary.detail).toBe('2 个 · 30 B')
    expect(summary.totalBytes).toBe(30)
  })

  it('超过阈值时标题收成「等 N 个文件」', () => {
    const many = [pending('a.png', 1, true), pending('b.png', 1, true), pending('c.png', 1, true), pending('d.png', 1, true), pending('e.png', 1, true)]
    const summary = summarizePending(many)
    expect(COLLAPSE_AFTER).toBe(3)
    expect(summary.count).toBe(5)
    expect(summary.title).toBe('a.png、b.png、c.png 等 5 个文件')
    expect(summary.images).toBe(5)
    expect(summary.detail).toBe('5 个 · 5 B · 5 张图')
  })

  it('体积进位到 KB/MB', () => {
    const big = pending('big.bin', 3 * 1024 * 1024)
    expect(summarizePending([big]).detail).toBe('1 个 · 3.0 MB')
  })

  it('空列表不炸', () => {
    const summary = summarizePending([])
    expect(summary.count).toBe(0)
    expect(summary.title).toBe('')
  })
})
