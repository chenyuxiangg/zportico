import { Button } from '../../components/Button'

interface ErrorBarProps {
  code: string
  message: string
  retryable: boolean
  onRetry?: () => void
}

/** 消息里的错误条；可重试时给一个"重试"按钮。 */
export function ErrorBar({ code, message, retryable, onRetry }: ErrorBarProps) {
  return (
    <div
      role="alert"
      className="mt-2 flex flex-wrap items-center gap-3 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700"
    >
      <span className="font-medium">出错了</span>
      <span className="text-red-600">{message || code}</span>
      {retryable && onRetry ? (
        <Button variant="danger" className="ml-auto" onClick={onRetry}>
          重试
        </Button>
      ) : null}
    </div>
  )
}
