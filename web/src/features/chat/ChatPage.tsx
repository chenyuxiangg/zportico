import { useCallback, useEffect, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'

import { api, defaultAlias, modelAliases } from '../../api/client'
import { Button } from '../../components/Button'
import { MenuIcon } from '../../components/icons'
import { draftKey, useUiStore } from '../../lib/uiStore'
import { Composer } from './Composer'
import { EventStream } from './EventStream'
import { MessageList } from './MessageList'
import { messageText } from './MessageBubble'
import { ModelPicker } from './ModelPicker'
import { ReloadButton } from './ReloadButton'
import { SessionSidebar } from './SessionSidebar'
import { useChatStream } from './useChatStream'

/** 对话页：左侧会话列表，中间消息流，底部输入框，顶栏模型选择器。 */
export function ChatPage() {
  const queryClient = useQueryClient()

  const activeSessionId = useUiStore((state) => state.activeSessionId)
  const setActiveSessionId = useUiStore((state) => state.setActiveSessionId)
  const sidebarOpen = useUiStore((state) => state.sidebarOpen)
  const toggleSidebar = useUiStore((state) => state.toggleSidebar)
  const selectedModel = useUiStore((state) => state.selectedModel)
  const setSelectedModel = useUiStore((state) => state.setSelectedModel)
  const draft = useUiStore((state) => state.drafts[draftKey(activeSessionId)] ?? '')
  const setDraft = useUiStore((state) => state.setDraft)

  const [restError, setRestError] = useState<string | null>(null)
  const [pendingUser, setPendingUser] = useState<string | null>(null)
  const [view, setView] = useState<'chat' | 'events'>('chat')

  const sessionsQuery = useQuery({
    queryKey: ['sessions'],
    queryFn: () => api.listSessions({ limit: 100 }),
  })
  const modelsQuery = useQuery({
    queryKey: ['models'],
    queryFn: api.models,
    staleTime: 60_000,
  })
  const catalogQuery = useQuery({
    queryKey: ['catalog'],
    queryFn: api.catalog,
    staleTime: 60_000,
  })
  const healthQuery = useQuery({
    queryKey: ['health'],
    queryFn: api.health,
    refetchInterval: 30_000,
    retry: false,
  })
  const messagesQuery = useQuery({
    queryKey: ['messages', activeSessionId],
    queryFn: () => api.listMessages(activeSessionId ?? '', { limit: 200 }),
    enabled: Boolean(activeSessionId),
  })

  const { state, send, stop, reset, isStreaming } = useChatStream({
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ['messages'] })
      void queryClient.invalidateQueries({ queryKey: ['sessions'] })
    },
  })

  const sessions = sessionsQuery.data?.items ?? []
  const messages = messagesQuery.data?.items ?? []

  // 没有选中模型时，用网关的默认别名兜底
  useEffect(() => {
    if (selectedModel || !modelsQuery.data) return
    const fallback = defaultAlias(modelsQuery.data) ?? modelAliases(modelsQuery.data)[0] ?? null
    if (fallback) setSelectedModel(fallback)
  }, [modelsQuery.data, selectedModel, setSelectedModel])

  // 服务端建了新会话就切过去
  useEffect(() => {
    const sessionId = state.sessionId
    if (sessionId && sessionId !== activeSessionId) setActiveSessionId(sessionId)
  }, [state.sessionId, activeSessionId, setActiveSessionId])

  // 历史里已经出现这条用户消息了，就把本地那份撤掉
  useEffect(() => {
    if (!pendingUser) return
    const found = messages.some(
      (message) => message.role === 'user' && messageText(message) === pendingUser,
    )
    if (found) setPendingUser(null)
  }, [messages, pendingUser])

  // 历史里已经有这条助手消息了，撤掉流式块
  useEffect(() => {
    const messageId = state.messageId
    if (!messageId) return
    if (messages.some((message) => message.id === messageId)) {
      setPendingUser(null)
      reset()
    }
  }, [messages, state.messageId, reset])

  const handleSelect = useCallback(
    (id: string) => {
      setActiveSessionId(id)
      setPendingUser(null)
      setRestError(null)
      reset()
    },
    [setActiveSessionId, reset],
  )

  const handleCreate = useCallback(async () => {
    setRestError(null)
    try {
      const session = await api.createSession(
        selectedModel ? { model: selectedModel } : {},
      )
      setActiveSessionId(session.id)
      setPendingUser(null)
      reset()
    } catch (err) {
      setRestError(err instanceof Error ? err.message : '新建会话失败')
    }
  }, [selectedModel, setActiveSessionId, reset])

  const handleDelete = useCallback(
    async (id: string) => {
      setRestError(null)
      try {
        await api.deleteSession(id)
        if (id === activeSessionId) {
          setActiveSessionId(null)
          setPendingUser(null)
          reset()
        }
        await queryClient.invalidateQueries({ queryKey: ['sessions'] })
      } catch (err) {
        setRestError(err instanceof Error ? err.message : '删除会话失败')
      }
    },
    [activeSessionId, setActiveSessionId, queryClient, reset],
  )

  const handleSend = useCallback(async () => {
    const text = draft.trim()
    if (!text || isStreaming) return
    setDraft(activeSessionId, '')
    setPendingUser(text)
    await send({ text, sessionId: activeSessionId, model: selectedModel })
  }, [draft, isStreaming, activeSessionId, selectedModel, setDraft, send])

  const handleRetry = useCallback(() => {
    const text = draft.trim() || messages.slice(-1)[0]?.content?.[0]?.text || ''
    if (!text || isStreaming) return
    setPendingUser(text)
    void send({ text, sessionId: activeSessionId, model: selectedModel })
  }, [draft, messages, isStreaming, activeSessionId, selectedModel, send])

  const healthText = healthQuery.isError
    ? '网关未就绪'
    : healthQuery.data?.status === 'ok'
      ? '网关正常'
      : '网关状态未知'

  return (
    <div className="flex h-full">
      {sidebarOpen ? (
        <SessionSidebar
          sessions={sessions}
          activeId={activeSessionId}
          loading={sessionsQuery.isLoading}
          onSelect={handleSelect}
          onCreate={handleCreate}
          onDelete={handleDelete}
        />
      ) : null}

      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex items-center gap-3 border-b border-slate-200 bg-white px-4 py-2.5">
          <Button
            variant="ghost"
            onClick={toggleSidebar}
            aria-label={sidebarOpen ? '收起会话列表' : '展开会话列表'}
            aria-expanded={sidebarOpen}
          >
            <MenuIcon />
          </Button>
          <ModelPicker
            models={modelsQuery.data}
            catalog={catalogQuery.data}
            value={selectedModel}
            onChange={setSelectedModel}
          />
          <ReloadButton />
          <div className="ml-auto flex items-center gap-2">
            <Button
              variant={view === 'chat' ? 'secondary' : 'ghost'}
              onClick={() => setView('chat')}
              aria-pressed={view === 'chat'}
            >
              对话
            </Button>
            <Button
              variant={view === 'events' ? 'secondary' : 'ghost'}
              onClick={() => setView('events')}
              aria-pressed={view === 'events'}
            >
              事件流
            </Button>
            <span className="text-xs text-slate-400">{healthText}</span>
          </div>
        </header>

        {restError ? (
          <div
            role="alert"
            className="border-b border-red-200 bg-red-50 px-4 py-2 text-sm text-red-700"
          >
            {restError}
          </div>
        ) : null}

        {view === 'chat' ? (
          <MessageList
            messages={messages}
            pendingUser={pendingUser}
            stream={state}
            onRetry={handleRetry}
          />
        ) : (
          <EventStream sessionId={activeSessionId} />
        )}

        <Composer
          value={draft}
          onChange={(value) => setDraft(activeSessionId, value)}
          onSend={handleSend}
          onStop={stop}
          streaming={isStreaming}
        />
      </div>
    </div>
  )
}
