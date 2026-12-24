import { Button } from '../../components/Button'

interface ErrorBarProps {
  code: string
  message: string
  retryable: boolean
  onRetry?: () => void
}

/** 消息里的错误条；可重试时给一个"重试"按钮。 */
export function ErrorBar({ code, message, retryable, onRetry }: ErrorBarProps) {
  // 页面太旧：重试没有意义（同一份旧请求会被再拒一次），只给「刷新页面」。
  const outdated = code === 'client_outdated'
  return (
    <div
      role="alert"
      data-testid="error-bar"
      className="mt-2 flex flex-wrap items-center gap-3 rounded-lg border border-line bg-surface-2 px-3 py-2 text-sm text-bad"
    >
      <span className="font-medium">{outdated ? '页面版本过旧' : '出错了'}</span>
      <span className="text-bad">{message || code}</span>
      {outdated ? (
        <Button variant="primary" className="ml-auto" onClick={() => window.location.reload()}>
          刷新页面
        </Button>
      ) : retryable && onRetry ? (
        <Button variant="danger" className="ml-auto" onClick={onRetry}>
          重试
        </Button>
      ) : null}
    </div>
  )
}
