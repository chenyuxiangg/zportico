import type { KeyboardEvent } from 'react'

import { Button } from '../../components/Button'
import { SendIcon, StopIcon } from '../../components/icons'

interface ComposerProps {
  value: string
  onChange: (value: string) => void
  onSend: () => void
  onStop: () => void
  streaming: boolean
  disabled?: boolean
}

/** 底部输入框：Enter 发送，Shift+Enter 换行。 */
export function Composer({ value, onChange, onSend, onStop, streaming, disabled }: ComposerProps) {
  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== 'Enter') return
    if (event.shiftKey) return
    if (event.nativeEvent.isComposing) return // 输入法组字中
    event.preventDefault()
    onSend()
  }

  return (
    <div className="border-t border-slate-200 bg-white px-5 py-3">
      <div className="mx-auto flex w-full max-w-3xl items-end gap-2">
        <label className="sr-only" htmlFor="composer">
          消息内容
        </label>
        <textarea
          id="composer"
          rows={3}
          value={value}
          disabled={disabled}
          placeholder="输入消息，Enter 发送，Shift+Enter 换行"
          onChange={(event) => onChange(event.target.value)}
          onKeyDown={handleKeyDown}
          className="max-h-48 flex-1 resize-y rounded-xl border border-slate-300 px-3 py-2 text-sm leading-relaxed text-slate-800 placeholder:text-slate-400 focus:border-portico-400 focus:outline-none disabled:bg-slate-50"
        />
        {streaming ? (
          <Button variant="secondary" onClick={onStop} aria-label="停止生成">
            <StopIcon />
            停止
          </Button>
        ) : (
          <Button variant="primary" onClick={onSend} disabled={disabled || !value.trim()}>
            <SendIcon />
            发送
          </Button>
        )}
      </div>
    </div>
  )
}
