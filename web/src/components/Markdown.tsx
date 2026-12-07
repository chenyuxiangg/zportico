import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

interface MarkdownProps {
  children: string
}

/**
 * 模型输出按 Markdown 渲染。
 *
 * skipHtml 禁止原始 HTML：模型输出不会被当作 HTML 执行。
 */
export function Markdown({ children }: MarkdownProps) {
  if (!children) return null
  return (
    <div className="markdown">
      <ReactMarkdown skipHtml remarkPlugins={[remarkGfm]}>{children}</ReactMarkdown>
    </div>
  )
}
