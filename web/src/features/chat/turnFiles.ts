import type { Message, TurnFilesItem } from '../../api/types'

/**
 * 一轮里「产生过的文件」：来自成功的 write/edit 结果、present 交付，
 * 以及 bash 结果里的工作区变更快照。
 *
 * 与 DSH 的 turn-deliverables 同路数：只认工具结果元数据，不从模型正文里猜路径；
 * 同一轮同一路径只保留一条（write 后再 edit 合并）。
 *
 * bash 也要算：脚本生成产物（`python3 scripts/x.py --out docs/a.html`、
 * 重定向、heredoc）根本不经 write/edit，漏掉就等于「这一轮什么都没产出」。
 * 代价是 bash 给不出增删行数与 diff，这两项留 null，卡片点 Diff 时再向服务端取。
 */
export interface TurnFile {
  path: string
  name: string
  added: number | null
  removed: number | null
  /** write/edit 的工具结果里带的统一 diff；present 与 bash 都没有。 */
  diff: string | null
  /** 最后一次产生该文件的工具。 */
  source: 'write' | 'edit' | 'present' | 'bash'
  /** 该文件是否被 present 显式交付过。 */
  presented: boolean
}

interface CallInfo {
  name: string
  arguments: Record<string, unknown>
  turnId: string
}

const SUCCESS_STATUSES = new Set(['ok', 'completed'])

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function parseArguments(raw: unknown): Record<string, unknown> {
  if (isRecord(raw)) return raw
  if (typeof raw !== 'string') return {}
  try {
    const parsed = JSON.parse(raw) as unknown
    return isRecord(parsed) ? parsed : {}
  } catch {
    return {}
  }
}

export function basename(path: string): string {
  return path.split(/[\\/]/).pop() || path
}

function vendorOf(meta: Record<string, unknown>): Record<string, unknown> {
  return isRecord(meta.vendor) ? meta.vendor : {}
}

function vendorMetaOf(meta: Record<string, unknown>): Record<string, unknown> {
  const metaPart = vendorOf(meta).meta
  return isRecord(metaPart) ? metaPart : {}
}

function resultPath(call: CallInfo, meta: Record<string, unknown>): string | null {
  const vendorMeta = vendorMetaOf(meta)
  const present = isRecord(vendorMeta.present) ? vendorMeta.present : null
  if (present && typeof present.path === 'string' && present.path.trim()) {
    return present.path.trim()
  }
  if (call.name !== 'write' && call.name !== 'edit') return null
  if (typeof vendorMeta.path === 'string' && vendorMeta.path.trim()) {
    return vendorMeta.path.trim()
  }
  const argumentPath = call.arguments.path
  return typeof argumentPath === 'string' && argumentPath.trim() ? argumentPath.trim() : null
}

/** 路径列表字段 → 去空白后的相对路径（非字符串条目一律丢掉）。 */
function pathList(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  const paths: string[] = []
  for (const item of value) {
    if (typeof item === 'string' && item.trim()) paths.push(item.trim())
  }
  return paths
}

/**
 * 敏感路径不进产出卡片：与内核 `is_sensitive_path`（`src/portico/kernel/fs.py`）同一套规则。
 *
 * 快照会看到 bash 顺手写出的 `.env`、`*.pem` 之类；这类文件服务端的读取与下载都会
 * 拒绝，列出来只会是一张点开就报错的卡片。
 */
const SENSITIVE_NAME = /(\.env|\.pem|\.key|\.p12|id_rsa|id_ed25519|\.kdbx)/

function isSensitivePath(path: string): boolean {
  return path
    .split(/[\\/]/)
    .some(
      (part) =>
        part === '.git' || part === 'node_modules' || part === '.ssh' || SENSITIVE_NAME.test(part),
    )
}

/**
 * bash 这一轮改了哪些文件：结果 meta 里的 `changed_files` / `created_files`。
 *
 * 后端在命令前后各拍一次工作区快照再做 diff（`plugins/tools_code`），所以这里是
 * 「真的落盘了什么」，不是从命令行猜的。`deleted_files` 不算产出：删掉的文件既不能
 * 预览也不能下载，混进卡片只会看着像坏链接。
 */
function bashPaths(meta: Record<string, unknown>): string[] {
  const vendorMeta = vendorMetaOf(meta)
  return [...pathList(vendorMeta.changed_files), ...pathList(vendorMeta.created_files)].filter(
    (path) => !isSensitivePath(path),
  )
}

/**
 * 按 turn_id 汇总每轮产生的文件，保持首次出现顺序。
 *
 * 只统计成功的函数调用结果（`vendor.status` 为 ok/completed 或缺省但带 path）；
 * 失败、被拒绝、参数透传和只读工具都不算。bash 的改动按同一份 `turn:path` 去重，
 * 所以「bash 生成、后面又被 edit 改」的文件仍然只有一条，并且带上 diff。
 */
export function collectTurnFiles(messages: Message[]): Map<string, TurnFile[]> {
  const calls = new Map<string, CallInfo>()
  for (const message of messages) {
    if (message.item_type !== 'function_call' || !message.turn_id) continue
    const meta = message.meta ?? {}
    const callId = String(meta.call_id ?? message.id)
    calls.set(callId, {
      name: String(meta.name ?? ''),
      arguments: parseArguments(meta.arguments),
      turnId: String(message.turn_id),
    })
  }

  const byTurn = new Map<string, TurnFile[]>()
  const indexed = new Map<string, TurnFile>()
  const remember = (
    turnId: string,
    path: string,
    source: TurnFile['source'],
    detail: {
      added?: number | null
      removed?: number | null
      diff?: string | null
      presented?: boolean
    },
  ) => {
    const key = `${turnId}:${path}`
    const presented = detail.presented === true
    const added = typeof detail.added === 'number' ? detail.added : null
    const removed = typeof detail.removed === 'number' ? detail.removed : null
    const diff = typeof detail.diff === 'string' ? detail.diff : null

    const existing = indexed.get(key)
    if (existing) {
      existing.presented = existing.presented || presented
      // 写工具比 bash 说得更细：presented > 写工具 > bash。
      if (presented) existing.source = 'present'
      else if (source !== 'bash') existing.source = source
      if (added !== null) existing.added = added
      if (removed !== null) existing.removed = removed
      if (diff !== null) existing.diff = diff
      return
    }

    const file: TurnFile = {
      path,
      name: basename(path),
      added,
      removed,
      diff,
      source,
      presented,
    }
    indexed.set(key, file)
    const list = byTurn.get(turnId) ?? []
    list.push(file)
    byTurn.set(turnId, list)
  }

  for (const message of messages) {
    if (message.item_type !== 'function_call_output') continue
    const meta = message.meta ?? {}
    const call = calls.get(String(meta.call_id ?? ''))
    if (!call) continue
    const vendor = vendorOf(meta)
    const status = typeof vendor.status === 'string' ? vendor.status : ''
    if (status && !SUCCESS_STATUSES.has(status)) continue
    const turnId = String(message.turn_id ?? call.turnId)

    const path = resultPath(call, meta)
    if (path) {
      const vendorMeta = vendorMetaOf(meta)
      const presented = isRecord(vendorMeta.present)
      remember(turnId, path, presented ? 'present' : call.name === 'edit' ? 'edit' : 'write', {
        added: typeof vendorMeta.added === 'number' ? vendorMeta.added : null,
        removed: typeof vendorMeta.removed === 'number' ? vendorMeta.removed : null,
        diff: typeof vendorMeta.diff === 'string' ? vendorMeta.diff : null,
        presented,
      })
      continue
    }

    // bash 没有统一 diff 与行数：只登记路径，点开 Diff 时现取（见 TurnDeliverables）。
    if (call.name === 'bash') {
      for (const bashPath of bashPaths(meta)) remember(turnId, bashPath, 'bash', {})
    }
  }
  return byTurn
}

/**
 * 「本轮产出」卡片默认收的后缀。
 *
 * 与内核 `DEFAULT_DELIVERABLE_EXTENSIONS`（`src/portico/kernel/config.py`）保持一致：
 * 只在服务端配置还没取回时用作兜底，真正的白名单以 `/settings/agent` 为准。
 */
export const DEFAULT_DELIVERABLE_EXTENSIONS = [
  '.html',
  '.docx',
  '.doc',
  '.ppt',
  '.pptx',
  '.md',
  '.xlsx',
  '.xls',
  '.svg',
]

/** 后缀规范化：去空白 → 补前导点 → 小写 → 去重（与服务端同一套规则）。 */
export function normalizeExtensions(values: readonly string[]): string[] {
  const seen = new Set<string>()
  const out: string[] = []
  for (const raw of values) {
    let text = raw.trim().toLowerCase()
    if (!text) continue
    if (!text.startsWith('.')) text = `.${text}`
    if (seen.has(text)) continue
    seen.add(text)
    out.push(text)
  }
  return out
}

/**
 * 按后缀白名单过滤。
 *
 * 空列表 = 不按后缀过滤：用户把白名单清空，就是「工具真落盘的都列出来」。
 */
export function filterByExtensions(
  files: readonly TurnFile[],
  extensions: readonly string[],
): TurnFile[] {
  const allowed = normalizeExtensions(extensions)
  if (allowed.length === 0) return [...files]
  return files.filter((file) => {
    const lower = file.path.toLowerCase()
    return allowed.some((ext) => lower.endsWith(ext))
  })
}

/**
 * 服务端 `/sessions/{id}/turn-files` 的响应 → 与 `collectTurnFiles` 同形状的 map。
 *
 * 服务端给的是整会话聚合（不受消息分页影响），但没有 diff 正文与
 * `bash` 之外的行数——diff 仍然由卡片按需现取（`TurnDeliverables`）。
 */
export function fromServerTurnFiles(items: readonly TurnFilesItem[]): Map<string, TurnFile[]> {
  const byTurn = new Map<string, TurnFile[]>()
  for (const item of items) {
    if (!item.turn_id || item.files.length === 0) continue
    byTurn.set(
      item.turn_id,
      item.files.map((file) => ({
        path: file.path,
        name: file.name || basename(file.path),
        added: file.added,
        removed: file.removed,
        diff: null,
        source: file.source,
        presented: file.presented,
      })),
    )
  }
  return byTurn
}

/**
 * 合并「本地已加载这一页推出来的产出」与「服务端整会话聚合」。
 *
 * 服务端是全集，但只有本地页里的结果才带 diff 正文；所以以服务端为骨架，
 * 用本地条目补 diff 与更细的行数。服务端还不知道的轮次（正在生成的那一轮，
 * 或轮询还没刷新到）用本地的顺序追加在后。
 */
export function mergeTurnFiles(
  local: Map<string, TurnFile[]>,
  server: Map<string, TurnFile[]>,
): Map<string, TurnFile[]> {
  const merged = new Map<string, TurnFile[]>()
  for (const [turnId, serverFiles] of server) {
    const localFiles = local.get(turnId) ?? []
    const localByPath = new Map(localFiles.map((file) => [file.path, file]))
    const out: TurnFile[] = []
    for (const file of serverFiles) {
      const patch = localByPath.get(file.path)
      if (!patch) {
        out.push(file)
        continue
      }
      localByPath.delete(file.path)
      out.push(upgrade(file, patch))
    }
    // 本地有、服务端还没有（刚写进去还没被聚合到）：按本地顺序补齐。
    for (const file of localFiles) {
      if (localByPath.has(file.path)) out.push(file)
    }
    merged.set(turnId, out)
  }
  for (const [turnId, files] of local) {
    if (!merged.has(turnId)) merged.set(turnId, files)
  }
  return merged
}

/** 用本地条目补全服务端条目：diff 与行数取本地，交付标记只升不降。 */
function upgrade(base: TurnFile, patch: TurnFile): TurnFile {
  const presented = base.presented || patch.presented
  return {
    path: base.path,
    name: base.name || patch.name,
    added: patch.added ?? base.added,
    removed: patch.removed ?? base.removed,
    diff: patch.diff ?? base.diff,
    presented,
    source: presented ? 'present' : base.source === 'bash' ? patch.source : base.source,
  }
}
