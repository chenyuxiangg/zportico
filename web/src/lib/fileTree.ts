/** 变更文件按目录分层：Worktree 变更列表与文件树预览共用。 */

export interface PathGroup<T> {
  /** 目录相对路径；根目录为空串。 */
  dir: string
  /** 层级：根目录 0，`src/lib` 为 2。 */
  depth: number
  /** 目录内文件名（不含目录）。 */
  files: T[]
}

/** 去掉首尾斜杠与 `./` 前缀，统一成 `/` 分隔。 */
export function normalizePath(path: string): string {
  return path
    .replace(/\\/g, '/')
    .replace(/^(\.\/)+/, '')
    .replace(/^\/+/, '')
    .replace(/\/+$/, '')
}

export function baseName(path: string): string {
  const normalized = normalizePath(path)
  const index = normalized.lastIndexOf('/')
  return index === -1 ? normalized : normalized.slice(index + 1)
}

export function dirName(path: string): string {
  const normalized = normalizePath(path)
  const index = normalized.lastIndexOf('/')
  return index === -1 ? '' : normalized.slice(0, index)
}

/**
 * 按目录分组：父目录先于子目录（`src` → `src/lib`），根目录永远最前；
 * 组内按文件名（大小写不敏感）排序，同名的按完整路径兜底，保证顺序稳定。
 */
export function groupByDirectory<T extends { path: string }>(files: T[]): PathGroup<T>[] {
  const buckets = new Map<string, T[]>()
  for (const file of files) {
    const dir = dirName(file.path)
    const bucket = buckets.get(dir)
    if (bucket) bucket.push(file)
    else buckets.set(dir, [file])
  }
  return [...buckets.entries()]
    .map(([dir, items]) => ({
      dir,
      depth: dir === '' ? 0 : dir.split('/').length,
      files: items.slice().sort(compareFiles),
    }))
    .sort((a, b) => (a.dir === '' ? -1 : b.dir === '' ? 1 : a.dir.localeCompare(b.dir, 'en')))
}

function compareFiles(a: { path: string }, b: { path: string }): number {
  const nameA = baseName(a.path).toLowerCase()
  const nameB = baseName(b.path).toLowerCase()
  if (nameA !== nameB) return nameA < nameB ? -1 : 1
  return a.path < b.path ? -1 : a.path > b.path ? 1 : 0
}
