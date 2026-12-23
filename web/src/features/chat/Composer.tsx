import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type DragEvent,
  type KeyboardEvent,
} from 'react'

import { ArrowUp, ChevronDown, ChevronUp, Paperclip, X } from 'lucide-react'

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
  /** 上下文占用（0–1），有窗口信息时显示 DSH 式环。 */
  contextRatio?: number | null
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
  auto: { full: '审批 全放行', short: '放行' },
  partition: { full: '审批 白名单', short: '名单' },
  always: { full: '审批 全问', short: '全问' },
}

/** 文本区随内容长高，但到 10 行左右就内部滚动：输入框不能吃掉整个消息区。 */
const TEXTAREA_MAX_HEIGHT = 160

/**
 * 底部输入框（v3）：一整张 composer card。
 *
 * 文本区、附件、工具条都在同一张卡里：左侧是附件/模型/思考强度，右侧是
 * 上下文、审批与发送（流式时换成停止）。发送键规则仍由 composerKeys 决定：
 * Enter 发送，Ctrl/Cmd+Enter 换行；发送按钮只是给触摸设备与鼠标用户的入口。
 */
export function Composer({
  value,
  onChange,
  onSend,
  onStop,
  streaming,
  disabled,
  modelControl,
  contextRatio,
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
  const textareaRef = useRef<HTMLTextAreaElement | null>(null)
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

  // rows=1 + 自动增高：先归零再量 scrollHeight，删字/发送后能缩回去。
  useLayoutEffect(() => {
    const el = textareaRef.current
    if (!el) return
    const resize = () => {
      el.style.height = 'auto'
      el.style.height = `${Math.min(el.scrollHeight, TEXTAREA_MAX_HEIGHT)}px`
    }
    resize()
    // 旋转屏幕/拉宽窗口会改变折行，行高要重算。
    window.addEventListener('resize', resize)
    return () => window.removeEventListener('resize', resize)
  }, [value])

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
  // 只有附件也能发（与 ChatPage.handleSend 的语义一致）。
  const canSend = value.trim().length > 0 || attachments.length > 0

  return (
    <div className="shrink-0 bg-surface px-3 pb-3 pt-2 md:px-4">
      <div className="mx-auto w-full max-w-3xl">
        <div
          onDragEnter={handleDragEnter}
          onDragOver={handleDragOver}
          onDragLeave={handleDragLeave}
          onDrop={handleDrop}
          data-testid="composer-card"
          className={`ade-composer flex flex-col rounded-[18px] border bg-surface shadow-[0_1px_2px_rgba(0,0,0,0.04),0_8px_24px_rgba(0,0,0,0.06)] transition-[border-color,box-shadow] ${
            dragging ? 'border-accent ring-2 ring-accent/15' : 'border-line-strong'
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
            <div className="flex items-center gap-1.5 px-3 pt-3">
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
                <span className="min-w-0 flex-1 truncate text-12 text-ink-2" title={summary.title}>
                  {summary.title}
                </span>
                <span className="shrink-0 text-12 text-ink-3 tnum">{summary.detail}</span>
              </button>
              <button
                type="button"
                onClick={onClearAttachments}
                aria-label={`清空 ${attachments.length} 个附件`}
                title="清空附件"
                className="flex min-h-9 shrink-0 items-center rounded-[var(--radius-control)] px-2 text-12 text-ink-3 hover:bg-surface-2 hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent md:min-h-7"
              >
                清空
              </button>
            </div>
          ) : null}
          {showList && attachments.length > 0 ? (
            <ul
              className={`flex flex-wrap gap-1.5 px-3 ${
                summary ? 'pt-1.5' : 'pt-3'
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
                  <span className="min-w-0 flex-1 truncate text-12 text-ink-2" title={item.file.name}>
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
            ref={textareaRef}
            id="composer"
            rows={1}
            value={value}
            disabled={disabled}
            placeholder="给 ZPortico 发消息…"
            onChange={(event) => onChange(event.target.value)}
            onKeyDown={handleKeyDown}
            onPaste={(event) => {
              // 截图直接 Ctrl/Cmd+V：只处理文件，纯文本粘贴照旧走默认行为。
              const files = Array.from(event.clipboardData?.files ?? [])
              if (files.length === 0 || !onPickFiles) return
              event.preventDefault()
              onPickFiles(files)
            }}
            className="block max-h-40 w-full resize-none overflow-y-auto border-0 bg-transparent px-4 pb-1 pt-3 text-[16px] leading-relaxed text-ink placeholder:text-ink-3 focus:outline-none disabled:text-ink-3 md:text-14"
          />
          <div
            data-testid="composer-toolbar"
            className="flex flex-nowrap items-center gap-1 px-2 pb-2 pt-1 md:gap-2 md:px-3"
          >
            {canAttach ? (
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                disabled={disabled}
                aria-label="添加附件"
                title="添加附件（也可以拖进来或粘贴图片）"
                className="flex h-11 w-11 shrink-0 items-center justify-center rounded-full text-ink-3 transition-colors hover:bg-surface-2 hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50 md:h-9 md:w-9"
              >
                <Paperclip className="h-[18px] w-[18px]" strokeWidth={1.6} aria-hidden="true" />
              </button>
            ) : null}
            {modelControl}
            {/* 右侧组：ml-auto 把它推到底；整条工具条不换行，空间不够时只缩模型名。 */}
            <div className="ml-auto flex min-w-0 shrink-0 items-center justify-end gap-1.5 md:gap-2">
              {contextRatio !== null && contextRatio !== undefined ? (
                <span
                  className="hidden items-center gap-1.5 text-12 text-ink-3 md:flex"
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
              ) : null}
              {approvalMode && onChangeApprovalMode ? (
                <select
                  value={approvalMode}
                  onChange={(event) =>
                    onChangeApprovalMode(
                      event.target.value as 'manual' | 'auto' | 'partition' | 'always',
                    )
                  }
                  aria-label="工具审批模式"
                  title={`工具审批模式（当前：${APPROVAL_LABEL[approvalMode].full}；manual 逐次问 / auto 全放行——所有工具都不问，含 bash / job_start / git_commit / ship / partition 白名单 / always 全问）`}
                  className="h-10 min-w-0 max-w-[8.5rem] shrink-0 truncate rounded-full border border-line bg-surface-2 px-2 text-12 text-ink-2 hover:bg-surface focus:outline-none focus-visible:ring-2 focus-visible:ring-accent max-[359px]:px-1.5 md:h-8"
                >
                  {(Object.keys(APPROVAL_LABEL) as (keyof typeof APPROVAL_LABEL)[]).map((mode) => (
                    <option key={mode} value={mode}>
                      {compact ? APPROVAL_LABEL[mode].short : APPROVAL_LABEL[mode].full}
                    </option>
                  ))}
                </select>
              ) : null}
              {uploading > 0 && !streaming ? (
                <span role="status" className="shrink-0 whitespace-nowrap px-1 text-12 text-ink-3">
                  上传中 {uploading}
                </span>
              ) : null}
              {streaming ? (
                <button
                  type="button"
                  onClick={onStop}
                  aria-label="停止"
                  title="停止生成"
                  className="flex h-10 min-h-0 w-10 shrink-0 items-center justify-center rounded-full border border-line-strong bg-surface-2 text-ink-2 transition-colors hover:bg-surface hover:text-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent md:h-9 md:w-9"
                >
                  <StopIcon className="h-3.5 w-3.5" />
                </button>
              ) : (
                <button
                  type="button"
                  onClick={onSend}
                  disabled={disabled || !canSend}
                  aria-label="发送"
                  title="发送（Enter）"
                  className="flex h-10 min-h-0 w-10 shrink-0 items-center justify-center rounded-full bg-accent text-white transition-opacity hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-surface disabled:cursor-not-allowed disabled:bg-line-strong disabled:text-ink-3 disabled:opacity-100 md:h-9 md:w-9"
                >
                  <ArrowUp className="h-[18px] w-[18px]" strokeWidth={2} aria-hidden="true" />
                </button>
              )}
            </div>
          </div>
        </div>
        {/* 桌面给一条极轻的键位提示；手机上隐藏，避免与键盘/安全区抢空间。 */}
        <p className="hidden px-2 pt-1.5 text-11 text-ink-3 md:block">
          Enter 发送 · Ctrl/⌘+Enter 换行
        </p>
      </div>
    </div>
  )

}
