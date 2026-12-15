import { useEffect, useRef, useState, type DragEvent, type KeyboardEvent } from 'react'

import { ChevronDown, ChevronUp, Paperclip, SlidersHorizontal, X } from 'lucide-react'

import { StopIcon } from '../../components/icons'
import {
  COLLAPSE_AFTER,
  formatBytes,
  summarizePending,
  type PendingAttachment,
} from './attachments'
import { isSendKey } from './composerKeys'

interface ComposerProps {
  value: string
  onChange: (value: string) => void
  onSend: () => void
  onStop: () => void
  streaming: boolean
  disabled?: boolean
  /** 底部工具条左侧的模型选择器（DSH 的模型 seat）。 */
  modelControl?: React.ReactNode
  /** 工具开关（工具数 + 当前是否启用）。 */
  toolsCount?: number
  toolsOn?: boolean
  onToggleTools?: () => void
  /** 上下文占用（0–1），有窗口信息时显示 DSH 式环。 */
  contextRatio?: number | null
  /** 请求级覆盖入口。 */
  overrideActive?: boolean
  onToggleOverride?: () => void
  /** 工具审批模式（manual/auto/partition/always）；不传则不显示控制。 */
  approvalMode?: 'manual' | 'auto' | 'partition' | 'always'
  onChangeApprovalMode?: (mode: 'manual' | 'auto' | 'partition' | 'always') => void
  /** 手机端：工具条塞不下时用短标签（「审批 逐次」→「逐次」）。 */
  compact?: boolean
  /** 待发送的附件（选好、还没上传到网关）。 */
  attachments?: PendingAttachment[]
  /** 选中/拖入/粘贴到一批文件。 */
  onPickFiles?: (files: File[]) => void
  onRemoveAttachment?: (id: string) => void
  /** 一次清空全部待发附件。 */
  onClearAttachments?: () => void
  /** 上传中的数量：发送按钮据此提示。 */
  uploading?: number
}

/** 审批模式文案：手机端去掉「审批」前缀，避免工具条顶出可视区。 */
const APPROVAL_LABEL: Record<'manual' | 'auto' | 'partition' | 'always', { full: string; short: string }> = {
  manual: { full: '审批 逐次', short: '逐次' },
  auto: { full: '审批 全放行', short: '全放行' },
  partition: { full: '审批 白名单', short: '白名单' },
  always: { full: '审批 全问', short: '全问' },
}

/**
 * 底部输入框（v2）：输入区 + 工具条。
 * 工具条放模型、工具开关、请求覆盖；Enter 发送，不设发送按钮。
 */
export function Composer({
  value,
  onChange,
  onSend,
  onStop,
  streaming,
  disabled,
  modelControl,
  toolsCount,
  toolsOn,
  onToggleTools,
  contextRatio,
  overrideActive,
  onToggleOverride,
  approvalMode,
  onChangeApprovalMode,
  compact = false,
  attachments = [],
  onPickFiles,
  onRemoveAttachment,
  onClearAttachments,
  uploading = 0,
}: ComposerProps) {
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  // 拖拽进入的计数：子元素上 move 会触发 leave，只用 boolean 会抖。
  const dragDepth = useRef(0)
  const [dragging, setDragging] = useState(false)
  // 附件多于阈值时默认折成一行：输入框不能被一长串胶囊顶出可视区。
  const [expanded, setExpanded] = useState(false)
  const collapsible = attachments.length > COLLAPSE_AFTER
  const showList = collapsible ? expanded : attachments.length > 0
  const summary = collapsible ? summarizePending(attachments) : null

  // 列表清空后复位，下次选文件仍是折叠态（不然上一次的展开会一直留着）。
  useEffect(() => {
    if (attachments.length === 0) setExpanded(false)
  }, [attachments.length])

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (!isSendKey(event.nativeEvent)) return
    event.preventDefault()
    onSend()
  }

  const pick = (list: FileList | null) => {
    if (!list || list.length === 0) return
    onPickFiles?.(Array.from(list))
  }

  const handleDragEnter = (event: DragEvent<HTMLDivElement>) => {
    if (!onPickFiles || !event.dataTransfer.types.includes('Files')) return
    event.preventDefault()
    dragDepth.current += 1
    setDragging(true)
  }

  const handleDragOver = (event: DragEvent<HTMLDivElement>) => {
    if (!onPickFiles || !event.dataTransfer.types.includes('Files')) return
    // 不 preventDefault 浏览器会把文件当成导航目标打开
    event.preventDefault()
  }

  const handleDragLeave = () => {
    dragDepth.current = Math.max(0, dragDepth.current - 1)
    if (dragDepth.current === 0) setDragging(false)
  }

  const handleDrop = (event: DragEvent<HTMLDivElement>) => {
    if (!onPickFiles) return
    event.preventDefault()
    dragDepth.current = 0
    setDragging(false)
    pick(event.dataTransfer.files)
  }

  const canAttach = Boolean(onPickFiles)

  return (
    <div className="shrink-0 bg-surface px-4 pb-3 pt-2">
      <div className="mx-auto w-full max-w-3xl">
        <div
          onDragEnter={handleDragEnter}
          onDragOver={handleDragOver}
          onDragLeave={handleDragLeave}
          onDrop={handleDrop}
          className={`rounded-[var(--radius-card)] border bg-surface shadow-card ${
            dragging ? 'border-accent' : 'border-line-strong'
          }`}
        >
          {canAttach ? (
            <input
              ref={fileInputRef}
              type="file"
              multiple
              className="hidden"
              data-testid="composer-file-input"
              onChange={(event) => {
                pick(event.target.files)
                // 清空 value：同一个文件再选一次也要触发 change
                event.target.value = ''
              }}
            />
          ) : null}
          {summary ? (
            <div className="flex items-center gap-1.5 px-2.5 pt-2.5">
              <button
                type="button"
                onClick={() => setExpanded((open) => !open)}
                aria-expanded={expanded}
                title={expanded ? '收起附件' : '展开附件'}
                className="flex min-h-9 min-w-0 flex-1 items-center gap-1.5 rounded-[var(--radius-control)] border border-line bg-surface-2 px-1.5 py-1 text-left hover:bg-surface focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent md:min-h-7"
              >
                {expanded ? (
                  <ChevronUp className="h-3.5 w-3.5 shrink-0 text-ink-3" strokeWidth={1.6} aria-hidden="true" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5 shrink-0 text-ink-3" strokeWidth={1.6} aria-hidden="true" />
                )}
                <span className="min-w-0 flex-1 truncate text-[11.5px] text-ink-2" title={summary.title}>
                  {summary.title}
                </span>
                <span className="shrink-0 text-[11px] text-ink-3 tnum">{summary.detail}</span>
              </button>
              <button
                type="button"
                onClick={onClearAttachments}
                aria-label={`清空 ${attachments.length} 个附件`}
                title="清空附件"
                className="flex min-h-9 shrink-0 items-center rounded-[var(--radius-control)] px-2 text-[11px] text-ink-3 hover:bg-surface-2 hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent md:min-h-7"
              >
                清空
              </button>
            </div>
          ) : null}
          {showList && attachments.length > 0 ? (
            <ul
              className={`flex flex-wrap gap-1.5 px-2.5 ${
                summary ? 'pt-1.5' : 'pt-2.5'
              } ${
                // 展开后自身限高滚动：永远不把输入框顶出可视区。
                summary ? 'max-h-[5.5rem] overflow-y-auto' : ''
              }`}
              aria-label="待发送的附件"
            >
              {attachments.map((item) => (
                <li
                  key={item.id}
                  className="flex max-w-[15rem] items-center gap-1.5 rounded-[var(--radius-control)] border border-line bg-surface-2 py-1 pl-1 pr-1.5"
                >
                  {item.previewUrl ? (
                    <img
                      src={item.previewUrl}
                      alt=""
                      className="h-7 w-7 shrink-0 rounded-[4px] object-cover"
                    />
                  ) : (
                    <Paperclip
                      className="ml-1 h-3.5 w-3.5 shrink-0 text-ink-3"
                      strokeWidth={1.5}
                      aria-hidden="true"
                    />
                  )}
                  <span className="min-w-0 flex-1 truncate text-[11.5px] text-ink-2" title={item.file.name}>
                    {item.file.name}
                    <span className="text-ink-3"> · {formatBytes(item.file.size)}</span>
                  </span>
                  <button
                    type="button"
                    onClick={() => onRemoveAttachment?.(item.id)}
                    aria-label={`移除 ${item.file.name}`}
                    title="移除"
                    className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-ink-3 hover:bg-surface hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                  >
                    <X className="h-3.5 w-3.5" strokeWidth={1.6} aria-hidden="true" />
                  </button>
                </li>
              ))}
            </ul>
          ) : null}
          <label className="sr-only" htmlFor="composer">
            消息内容
          </label>
          <textarea
            id="composer"
            rows={2}
            value={value}
            disabled={disabled}
            placeholder="输入需求…"
            onChange={(event) => onChange(event.target.value)}
            onKeyDown={handleKeyDown}
            onPaste={(event) => {
              // 截图直接 Ctrl/Cmd+V：只处理文件，纯文本粘贴照旧走默认行为。
              const files = Array.from(event.clipboardData?.files ?? [])
              if (files.length === 0 || !onPickFiles) return
              event.preventDefault()
              onPickFiles(files)
            }}
            className="max-h-48 w-full resize-none border-0 bg-transparent px-3 pt-2.5 text-[16px] leading-relaxed text-ink placeholder:text-ink-3 focus:outline-none disabled:text-ink-3 md:text-14"
          />
          <div className="flex items-center gap-1.5 px-2 pb-2 pt-1 md:gap-2 md:px-2.5">
            {canAttach ? (
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                disabled={disabled}
                aria-label="添加附件"
                title="添加附件（也可以拖进来或粘贴图片）"
                className="flex h-9 w-9 shrink-0 items-center justify-center rounded-[var(--radius-control)] text-ink-3 hover:bg-surface-2 hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50 md:h-8 md:w-8"
              >
                <Paperclip className="h-[17px] w-[17px]" strokeWidth={1.6} aria-hidden="true" />
              </button>
            ) : null}
            {modelControl}
            {toolsCount ? (
              <button
                type="button"
                onClick={onToggleTools}
                aria-pressed={toolsOn}
                className={`h-9 shrink-0 whitespace-nowrap rounded-[var(--radius-control)] px-2 text-[11.5px] md:h-8 ${
                  toolsOn ? 'bg-accent-soft text-accent' : 'text-ink-3 hover:bg-surface-2'
                }`}
                title={toolsOn ? '点击关闭工具' : '点击启用工具'}
              >
                工具 {toolsOn ? '开' : '关'}
                <span className="hidden md:inline"> · {toolsCount}</span>
              </button>
            ) : null}
            {onToggleOverride ? (
              <button
                type="button"
                onClick={onToggleOverride}
                aria-pressed={overrideActive}
                aria-label="请求覆盖"
                title={overrideActive ? '请求覆盖（已启用）' : '请求覆盖'}
                className={`relative flex h-9 w-9 shrink-0 items-center justify-center rounded-[var(--radius-control)] hover:bg-surface-2 md:h-8 md:w-8 ${
                  overrideActive ? 'text-accent' : 'text-ink-3'
                }`}
              >
                <SlidersHorizontal className="h-[17px] w-[17px]" strokeWidth={1.6} aria-hidden="true" />
                {overrideActive ? (
                  <span className="absolute right-1 top-1 h-1.5 w-1.5 rounded-full bg-accent" />
                ) : null}
              </button>
            ) : null}
            {contextRatio !== null && contextRatio !== undefined ? (
              <span
                className="ml-auto hidden items-center gap-1.5 text-[11px] text-ink-3 md:flex"
                title={`上下文 ${Math.round(contextRatio * 100)}%`}
              >
                <span
                  className="relative h-4 w-4 rounded-full"
                  style={{
                    background: `conic-gradient(var(--ade-accent) ${
                      Math.max(0, Math.min(1, contextRatio)) * 360
                    }deg, var(--ade-line) 0deg)`,
                  }}
                  aria-hidden="true"
                >
                  <span className="absolute inset-[2.5px] rounded-full bg-surface" />
                </span>
                <span className="tnum">{Math.round(contextRatio * 100)}%</span>
              </span>
            ) : (
              <span className="ml-auto" />
            )}
            {approvalMode && onChangeApprovalMode ? (
              <select
                value={approvalMode}
                onChange={(event) =>
                  onChangeApprovalMode(
                    event.target.value as 'manual' | 'auto' | 'partition' | 'always',
                  )
                }
                aria-label="工具审批模式"
                title={`工具审批模式（${APPROVAL_LABEL[approvalMode].full}；manual 逐次 / auto 全放行 / partition 白名单 / always 全问）`}
                className="h-9 min-w-0 max-w-[8.5rem] shrink truncate rounded-[var(--radius-control)] border border-line-strong bg-surface px-1.5 text-[11px] text-ink-2 focus:outline-none md:h-8"
              >
                {(Object.keys(APPROVAL_LABEL) as (keyof typeof APPROVAL_LABEL)[]).map((mode) => (
                  <option key={mode} value={mode}>
                    {compact ? APPROVAL_LABEL[mode].short : APPROVAL_LABEL[mode].full}
                  </option>
                ))}
              </select>
            ) : null}
            {streaming ? (
              <button
                type="button"
                onClick={onStop}
                className="flex h-11 w-11 shrink-0 items-center justify-center gap-1.5 rounded-[var(--radius-control)] border border-line-strong text-13 font-medium text-ink-2 hover:bg-surface-2 md:h-8 md:w-auto md:px-3"
              >
                <StopIcon className="h-3.5 w-3.5" />
                <span className="hidden md:inline">停止</span>
              </button>
            ) : uploading > 0 ? (
              <span role="status" className="shrink-0 px-1 text-[11px] text-ink-3">
                上传中 {uploading}
              </span>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  )

}
