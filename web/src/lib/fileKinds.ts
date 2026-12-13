/** 文件类型小工具：预览入口按扩展名判断。 */

export function isHtmlPath(path: string | null | undefined): boolean {
  return typeof path === 'string' && /\.html?$/i.test(path)
}

/**
 * 文件类型徽章文字：优先常见语言短名，没有映射就取扩展名前 3 位。
 * 用于文件查看器与产出卡片上的小方块，纯展示，不做语法判断。
 */
export function fileBadge(path: string | null | undefined): string {
  if (typeof path !== 'string') return 'FILE'
  const name = path.slice(path.lastIndexOf('/') + 1)
  if (/^\.env/.test(name)) return 'ENV'
  if (/^dockerfile$/i.test(name)) return 'DOCK'
  if (/^makefile$/i.test(name)) return 'MK'
  const match = /\.([a-z0-9]+)$/i.exec(name)
  if (!match) return 'FILE'
  const ext = match[1].toLowerCase()
  const known: Record<string, string> = {
    ts: 'TS',
    tsx: 'TSX',
    js: 'JS',
    jsx: 'JSX',
    py: 'PY',
    md: 'MD',
    json: 'JSON',
    yml: 'YML',
    yaml: 'YML',
    toml: 'TOML',
    html: 'HTML',
    htm: 'HTML',
    css: 'CSS',
    scss: 'CSS',
    sh: 'SH',
    sql: 'SQL',
    go: 'GO',
    rs: 'RS',
    java: 'JAVA',
    txt: 'TXT',
  }
  return known[ext] ?? ext.toUpperCase().slice(0, 4)
}

export function shortPath(path: string, limit = 42): string {
  if (path.length <= limit) return path
  return `…${path.slice(-(limit - 1))}`
}
