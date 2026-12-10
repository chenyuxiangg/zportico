import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'

import App from './App'
import { initTheme } from './lib/theme'
import './styles/index.css'

const container = document.getElementById('root')
if (!container) {
  throw new Error('页面缺少 #root 挂载点')
}

// 主题在渲染前落盘到 <html data-theme>，避免首帧闪白/闪黑
initTheme()

createRoot(container).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
