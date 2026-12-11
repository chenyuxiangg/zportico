import { useEffect, useState } from 'react'
import { QueryClientProvider } from '@tanstack/react-query'

import { api } from './api/client'
import type { AuthStatus } from './api/types'
import { LoginPage } from './features/auth/LoginPage'
import { ChatPage } from './features/chat/ChatPage'
import { queryClient } from './lib/queryClient'

export default function App() {
  const [auth, setAuth] = useState<AuthStatus | null>(null)

  useEffect(() => {
    let alive = true
    api
      .authStatus()
      .then((status) => {
        if (alive) setAuth(status)
      })
      .catch(() => {
        if (alive) setAuth({ enabled: false, authenticated: true })
      })
    return () => {
      alive = false
    }
  }, [])

  useEffect(() => {
    const onUnauthorized = () => setAuth({ enabled: true, authenticated: false })
    window.addEventListener('portico:unauthorized', onUnauthorized)
    return () => window.removeEventListener('portico:unauthorized', onUnauthorized)
  }, [])

  return (
    <QueryClientProvider client={queryClient}>
      {auth === null ? (
        <div className="flex min-h-screen items-center justify-center bg-app text-13 text-ink-3">…</div>
      ) : auth.enabled && !auth.authenticated ? (
        <LoginPage onSuccess={setAuth} />
      ) : (
        <ChatPage />
      )}
    </QueryClientProvider>
  )
}
