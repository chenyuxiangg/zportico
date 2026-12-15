/**
 * 附件（对齐 DSH 的 attachment）：纯函数部分。
 *
 * 界面只需要知道三件事：这个文件能不能传、传给谁看、发出去时怎么表示。
 * 都放这里，好在 vitest 里直接测，不用挂载组件。
 */

import type { Attachment, ChatRequestContent } from '../../api/types'

/** 默认单文件上限（字节）：网关那边也是 32 MiB，这里先拦一次省一次往返。 */
export const DEFAULT_MAX_BYTES = 32 * 1024 * 1024

/** 图片扩展名 → MIME：有些系统（老版 Windows、拖拽）给的 `file.type` 是空串。 */
const EXT_MIME: Record<string, string> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  gif: 'image/gif',
  webp: 'image/webp',
  bmp: 'image/bmp',
  svg: 'image/svg+xml',
  pdf: 'application/pdf',
  txt: 'text/plain',
  md: 'text/markdown',
  json: 'application/json',
  csv: 'text/csv',
  yml: 'text/yaml',
  yaml: 'text/yaml',
  py: 'text/x-python',
  ts: 'text/typescript',
  tsx: 'text/typescript',
  js: 'text/javascript',
  html: 'text/html',
  css: 'text/css',
  zip: 'application/zip',
}

/** 猜一个文件的 MIME：浏览器给了就用，没给按扩展名兜底。 */
export function mimeOf(file: { name: string; type?: string }): string {
  if (file.type) return file.type
  const ext = file.name.split('.').pop()?.toLowerCase() ?? ''
  return EXT_MIME[ext] ?? 'application/octet-stream'
}

/** 这个文件能不能直接上传（只挡 0 字节与超大）。 */
export function checkFile(
  file: { name: string; size: number },
  maxBytes = DEFAULT_MAX_BYTES,
): { ok: true } | { ok: false; reason: string } {
  if (file.size <= 0) return { ok: false, reason: `${file.name} 是空文件` }
  if (file.size > maxBytes) {
    return { ok: false, reason: `${file.name} 超过 ${formatBytes(maxBytes)}` }
  }
  return { ok: true }
}

/** 字节数 → 人读的大小（1 位小数，和网关的文案一致）。 */
export function formatBytes(size: number): string {
  if (size < 1024) return `${size} B`
  const units = ['KB', 'MB', 'GB']
  let value = size / 1024
  let index = 0
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024
    index += 1
  }
  return `${value.toFixed(1)} ${units[index]}`
}

/** 还没上传的选择结果（选文件后先本地预览，发送时才传）。 */
export interface PendingAttachment {
  /** 本地临时 id（只在界面上用；发送后由网关的 attachment id 取代）。 */
  id: string
  file: File
  /** 图片的本地预览地址；非图片为空。 */
  previewUrl?: string
}

/** 给新选的文件造一条待发记录。 */
export function makePending(file: File, seq: number): PendingAttachment {
  const isImage = mimeOf(file).startsWith('image/')
  return {
    id: `pending-${seq}`,
    file,
    previewUrl:
      isImage && typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function'
        ? URL.createObjectURL(file)
        : undefined,
  }
}

/**
 * 待发列表的折叠阈值：超过这么多个就收成一行摘要。
 *
 * Composer 是 `shrink-0` 的，附件胶囊一多会排成好几行把人顶高，把上面的消息区
 * （以及输入框自己）挤出可视区。折叠 + 列表内滚动两件一起做，才既看得见又不糊。
 */
export const COLLAPSE_AFTER = 3

/** 折起来的那一行要显示的东西。 */
export interface PendingSummary {
  count: number
  totalBytes: number
  /** 一行摘要：文件名（最多 3 个）或「N 个文件」。 */
  title: string
  /** 右侧数量与体积：`12 个 · 24.3 MB`。 */
  detail: string
  /** 其中图片数（预览缩略图用）。 */
  images: number
}

/** 待发列表 → 摘要（折叠态渲染，也给展开态的表头用）。 */
export function summarizePending(items: PendingAttachment[]): PendingSummary {
  const totalBytes = items.reduce((sum, item) => sum + item.file.size, 0)
  const images = items.filter((item) => Boolean(item.previewUrl)).length
  const names = items.slice(0, COLLAPSE_AFTER).map((item) => item.file.name)
  const title =
    items.length > COLLAPSE_AFTER
      ? `${names.join('、')} 等 ${items.length} 个文件`
      : names.join('、')
  const detail =
    images > 0
      ? `${items.length} 个 · ${formatBytes(totalBytes)} · ${images} 张图`
      : `${items.length} 个 · ${formatBytes(totalBytes)}`
  return { count: items.length, totalBytes, title, detail, images }
}

/** 已上传的附件 → 请求里的引用分段（只带 id 与文件名，字节不进 JSON）。 */
export function attachmentPart(attachment: Attachment): ChatRequestContent {
  return {
    type: attachment.kind === 'image' ? 'image' : 'file',
    vendor: {
      attachment_id: attachment.id,
      filename: attachment.filename,
      mime_type: attachment.mime_type,
      size: attachment.size,
    },
  }
}

/** 把正文与附件拼成一条用户消息的 content。空白正文且无附件时返回空数组。 */
export function buildUserContent(
  text: string,
  attachments: Attachment[] = [],
): ChatRequestContent[] {
  const content: ChatRequestContent[] = []
  const trimmed = text.trim()
  if (trimmed) content.push({ type: 'text', text })
  for (const attachment of attachments) content.push(attachmentPart(attachment))
  return content
}

/** 这条消息里引用的附件（历史消息渲染用；引用只带 id 与文件名）。 */
export function referencedAttachments(parts: { type: string; vendor?: Record<string, unknown> }[]): {
  id: string
  filename: string
  mimeType: string
  isImage: boolean
}[] {
  const out = []
  for (const part of parts) {
    const id = part.vendor?.attachment_id
    if (typeof id !== 'string' || !id) continue
    const filename = typeof part.vendor?.filename === 'string' ? part.vendor.filename : '附件'
    const mimeType =
      typeof part.vendor?.mime_type === 'string' ? part.vendor.mime_type : ''
    out.push({
      id,
      filename,
      mimeType,
      isImage: part.type === 'image' || mimeType.startsWith('image/'),
    })
  }
  return out
}

/** 附件地址（历史消息里只有 id，需要按会话拼）。 */
export function attachmentUrl(sessionId: string | null | undefined, id: string): string {
  const sid = encodeURIComponent(sessionId ?? '')
  return `/api/v1/sessions/${sid}/attachments/${encodeURIComponent(id)}`
}
